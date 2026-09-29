"""Deterministic detectors: probe snapshot in, signals out.

No LLM, no I/O. Each detector reads one probe's rows (plus the small
per-server `ServerHistory` the runtime keeps, and a metric baseline) and
either fires a `Signal` or stays quiet. A detector whose probe didn't run
or failed is "not evaluated", which is different from "quiet": recovery
is only ever counted from probes that actually answered.

One open incident per (server, kind): the fingerprint is deliberately not
tied to a session id or replica name, so a blocking chain whose head
changes mid-incident updates the same incident instead of opening a new
one each cycle. Whatever acts on an incident re-reads the current state
first; it never trusts evidence from an older cycle.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from numi.agent.autonomy.probes import Snapshot
from numi.common.models.incident import MetricBaseline


class SignalKind(str, Enum):
    BLOCKING_CHAIN = "BLOCKING_CHAIN"
    CONNECTION_SATURATION = "CONNECTION_SATURATION"
    CONNECTION_SPIKE = "CONNECTION_SPIKE"
    SERVER_UNREACHABLE = "SERVER_UNREACHABLE"
    REPLICATION_LAG = "REPLICATION_LAG"
    BACKUP_STALE = "BACKUP_STALE"
    # The server answers, but Numi's own checks keep being refused (rate
    # limited, denied by policy, a query error): nothing is being watched.
    MONITORING_BLIND = "MONITORING_BLIND"


@dataclass(frozen=True)
class Thresholds:
    blocking_min_seconds: int = 60
    saturation_pct: float = 85.0
    saturation_consecutive: int = 2
    unreachable_consecutive: int = 2
    replication_lag_bytes: int = 256 * 1024 * 1024
    backup_max_age_hours: float = 26.0
    spike_sigma: float = 3.0
    spike_min_samples: int = 30
    spike_min_connections: int = 20
    blind_consecutive: int = 3


@dataclass
class ServerHistory:
    """The only state detectors need across cycles, kept in memory by the
    runtime (a restart simply starts the counts again)."""

    consecutive_unreachable: int = 0
    consecutive_saturated: int = 0
    consecutive_refused: int = 0
    last_archiver_failed_count: int | None = None


@dataclass(frozen=True)
class Signal:
    kind: SignalKind
    server_id: str
    severity: str
    title: str
    summary: str
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        return fingerprint_for(self.server_id, self.kind)


def fingerprint_for(server_id: str, kind: SignalKind | str) -> str:
    kind_value = kind.value if isinstance(kind, SignalKind) else kind
    return f"{server_id}:{kind_value}"


@dataclass(frozen=True)
class Detection:
    signals: list[Signal]
    # Kinds whose probe answered this cycle: a kind here that did not fire
    # counts as one quiet cycle towards that incident's recovery.
    evaluated: frozenset[SignalKind]
    # Numeric readings worth keeping as metric samples.
    metrics: dict[str, float] = field(default_factory=dict)


def detect(
    snapshot: Snapshot,
    history: ServerHistory,
    *,
    baselines: dict[str, MetricBaseline] | None = None,
    thresholds: Thresholds | None = None,
) -> Detection:
    """Run every detector over one snapshot. Mutates `history`'s counters
    (that is its whole purpose), nothing else."""
    t = thresholds or Thresholds()
    baselines = baselines or {}
    signals: list[Signal] = []
    evaluated: set[SignalKind] = set()
    metrics: dict[str, float] = {}
    server = snapshot.server

    # -- reachability -----------------------------------------------------
    if not snapshot.reachable:
        history.consecutive_unreachable += 1
        history.consecutive_refused = 0
        if history.consecutive_unreachable >= t.unreachable_consecutive:
            signals.append(_unreachable_signal(snapshot, history.consecutive_unreachable))
        # Nothing else can be judged about a server that isn't answering.
        return Detection(signals=signals, evaluated=frozenset(evaluated), metrics=metrics)

    # -- is Numi actually able to look? -----------------------------------
    if not snapshot.health.ok:
        # Reachable but refused: every other detector below is now "not
        # evaluated", so without this an ongoing problem would sit
        # unnoticed — and an open incident would never close — while Numi
        # looked healthy. Found live: a rate-limiter bug had the monitor
        # refused on every server for ten minutes with nothing to show it.
        history.consecutive_refused += 1
        if history.consecutive_refused >= t.blind_consecutive:
            signals.append(_blind_signal(snapshot, history.consecutive_refused))
        # A refused call never reached the database either, so it says
        # nothing about reachability: an open SERVER_UNREACHABLE incident
        # must not count it as a clean check.
        return Detection(signals=signals, evaluated=frozenset(evaluated), metrics=metrics)
    history.consecutive_refused = 0
    history.consecutive_unreachable = 0
    evaluated.update({SignalKind.MONITORING_BLIND, SignalKind.SERVER_UNREACHABLE})

    # -- connections --------------------------------------------------------
    if snapshot.health.ok and snapshot.health.rows:
        row = snapshot.health.rows[0]
        connections = _connections(row)
        if connections is not None:
            metrics["connections"] = float(connections)
        saturation = _saturation(row)
        if saturation is not None:
            used, capacity, pct = saturation
            metrics["connection_pct"] = pct
            evaluated.add(SignalKind.CONNECTION_SATURATION)
            if pct >= t.saturation_pct:
                history.consecutive_saturated += 1
            else:
                history.consecutive_saturated = 0
            if history.consecutive_saturated >= t.saturation_consecutive:
                signals.append(
                    Signal(
                        kind=SignalKind.CONNECTION_SATURATION,
                        server_id=server.server_id,
                        severity="HIGH" if pct >= 95 else "MEDIUM",
                        title=f"Connections nearly exhausted on {server.server_id}",
                        summary=(
                            f"{used} of {capacity} usable connections are in use ({pct:.0f}%), "
                            f"for {history.consecutive_saturated} probes in a row."
                        ),
                        evidence={
                            "client_connections": used,
                            "usable_connections": capacity,
                            "utilization_pct": round(pct, 1),
                            "consecutive_probes": history.consecutive_saturated,
                        },
                    )
                )
        if connections is not None:
            baseline = baselines.get("connections")
            if baseline is not None and baseline.count >= t.spike_min_samples:
                evaluated.add(SignalKind.CONNECTION_SPIKE)
                spike = _spike_signal(snapshot, connections, baseline, t)
                if spike is not None:
                    signals.append(spike)

    # -- blocking -----------------------------------------------------------
    if snapshot.blocking is not None and snapshot.blocking.ok:
        evaluated.add(SignalKind.BLOCKING_CHAIN)
        chains = analyze_blocking(snapshot.blocking.rows)
        metrics["blocked_sessions"] = float(sum(len(c.blocked_session_ids) for c in chains))
        long_chains = [c for c in chains if c.max_blocked_seconds >= t.blocking_min_seconds]
        if long_chains:
            signals.append(_blocking_signal(snapshot, long_chains))

    # -- replication (slow check) -------------------------------------------
    if snapshot.replication is not None and snapshot.replication.ok:
        evaluated.add(SignalKind.REPLICATION_LAG)
        lag = _replication_signal(snapshot, t)
        if lag is not None:
            signals.append(lag)

    # -- backups (slow check) -----------------------------------------------
    if snapshot.backups is not None and snapshot.backups.ok:
        evaluated.add(SignalKind.BACKUP_STALE)
        stale = _backup_signal(snapshot, history, t)
        if stale is not None:
            signals.append(stale)

    return Detection(signals=signals, evaluated=frozenset(evaluated), metrics=metrics)


# --------------------------------------------------------------------------
# Blocking
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class BlockingChain:
    """One head blocker and everything waiting behind it."""

    head_session_id: str
    blocked_session_ids: tuple[str, ...]
    max_blocked_seconds: int
    head_state: str
    head_idle_seconds: int | None
    head_transaction_seconds: int | None
    head_open_transactions: int | None
    head_has_request: bool | None
    head_query: str
    database_name: str

    @property
    def head_is_idle(self) -> bool:
        """The head is holding locks while doing no work: an abandoned or
        forgotten transaction, the one kind of blocker that is safe to end
        without cutting off real work in progress. Postgres reports it as
        'idle in transaction'; SQL Server as a 'sleeping' session with an
        open transaction and no running request."""
        state = self.head_state.lower()
        if state.startswith("idle in transaction"):
            return True
        if state == "sleeping":
            return self.head_has_request is not True and (self.head_open_transactions or 0) > 0
        return False


def analyze_blocking(rows: list[dict[str, Any]]) -> list[BlockingChain]:
    """Group (blocked, blocking) pairs into chains by head blocker — a
    blocking session that is not itself waiting on anyone."""
    edges: dict[str, set[str]] = {}
    blocked_ids: set[str] = set()
    blocked_seconds: dict[str, int] = {}
    head_rows: dict[str, dict[str, Any]] = {}
    for row in rows:
        blocked = _sid(row.get("blocked_session_id"))
        blocking = _sid(row.get("blocking_session_id"))
        if not blocked or not blocking or blocked == blocking:
            continue
        edges.setdefault(blocking, set()).add(blocked)
        blocked_ids.add(blocked)
        blocked_seconds[blocked] = max(blocked_seconds.get(blocked, 0), _blocked_seconds(row))
        head_rows.setdefault(blocking, row)

    chains: list[BlockingChain] = []
    for head in sorted(set(edges) - blocked_ids, key=_sort_key):
        tree = _descendants(head, edges)
        row = head_rows[head]
        chains.append(
            BlockingChain(
                head_session_id=head,
                blocked_session_ids=tuple(sorted(tree, key=_sort_key)),
                max_blocked_seconds=max((blocked_seconds.get(s, 0) for s in tree), default=0),
                head_state=str(row.get("blocking_state") or row.get("blocking_status") or ""),
                head_idle_seconds=_int_or_none(
                    row.get("blocking_state_seconds", row.get("blocking_idle_seconds"))
                ),
                head_transaction_seconds=_int_or_none(row.get("blocking_xact_seconds")),
                head_open_transactions=_int_or_none(row.get("blocking_open_transactions")),
                head_has_request=_bool_or_none(row.get("blocking_has_request")),
                head_query=str(row.get("blocking_query") or "")[:300],
                database_name=str(row.get("database_name") or ""),
            )
        )
    chains.sort(key=lambda c: (-len(c.blocked_session_ids), -c.max_blocked_seconds))
    return chains


def _descendants(head: str, edges: dict[str, set[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(edges.get(head, ()))
    while stack:
        node = stack.pop()
        if node in seen or node == head:
            continue
        seen.add(node)
        stack.extend(edges.get(node, ()))
    return seen


def _blocking_signal(snapshot: Snapshot, chains: list[BlockingChain]) -> Signal:
    server = snapshot.server
    worst = chains[0]
    total_blocked = sum(len(c.blocked_session_ids) for c in chains)
    longest = max(c.max_blocked_seconds for c in chains)
    severity = "MEDIUM"
    if server.environment == "production" or total_blocked >= 5 or longest >= 300:
        severity = "HIGH"
    head_desc = f"session {worst.head_session_id}"
    if worst.head_state:
        head_desc += f" ({worst.head_state}"
        if worst.head_idle_seconds is not None and worst.head_is_idle:
            head_desc += f" for {_duration(worst.head_idle_seconds)}"
        head_desc += ")"
    where = f" in {worst.database_name}" if worst.database_name else ""
    return Signal(
        kind=SignalKind.BLOCKING_CHAIN,
        server_id=server.server_id,
        severity=severity,
        title=f"Blocking chain on {server.server_id}",
        summary=(
            f"{total_blocked} session(s){where} blocked for up to {_duration(longest)}; "
            f"head blocker is {head_desc}."
        ),
        evidence={
            "chains": [_chain_evidence(c) for c in chains[:5]],
            "total_blocked_sessions": total_blocked,
            "longest_blocked_seconds": longest,
        },
    )


def _chain_evidence(chain: BlockingChain) -> dict[str, Any]:
    return {
        "head_session_id": chain.head_session_id,
        "head_state": chain.head_state,
        "head_is_idle": chain.head_is_idle,
        "head_idle_seconds": chain.head_idle_seconds,
        "head_transaction_seconds": chain.head_transaction_seconds,
        "head_open_transactions": chain.head_open_transactions,
        "head_query": chain.head_query,
        "database_name": chain.database_name,
        "blocked_session_ids": list(chain.blocked_session_ids[:20]),
        "blocked_count": len(chain.blocked_session_ids),
        "max_blocked_seconds": chain.max_blocked_seconds,
    }


def _blocked_seconds(row: dict[str, Any]) -> int:
    seconds = _int_or_none(row.get("blocked_seconds"))
    if seconds is not None:
        return seconds
    for key in ("wait_time", "wait_time_ms"):
        ms = _int_or_none(row.get(key))
        if ms is not None:
            return ms // 1000
    return 0


# --------------------------------------------------------------------------
# Connections
# --------------------------------------------------------------------------


def _connections(row: dict[str, Any]) -> int | None:
    for key in ("client_connections", "active_connections", "active_sessions"):
        value = _int_or_none(row.get(key))
        if value is not None:
            return value
    return None


def _saturation(row: dict[str, Any]) -> tuple[int, int, float] | None:
    """(in use, usable, percent) — Postgres only, where the engine has a
    hard connection ceiling to measure against. The monitor's own probe
    connection is not counted against the server."""
    max_connections = _int_or_none(row.get("max_connections"))
    used = _int_or_none(row.get("client_connections"))
    if used is None:
        used = _int_or_none(row.get("active_connections"))
    if not max_connections or used is None:
        return None
    reserved = _int_or_none(row.get("reserved_connections")) or 0
    capacity = max(max_connections - reserved, 1)
    used = max(used - 1, 0)
    return used, capacity, used * 100.0 / capacity


def _spike_signal(
    snapshot: Snapshot, connections: int, baseline: MetricBaseline, t: Thresholds
) -> Signal | None:
    if connections < t.spike_min_connections:
        return None
    ceiling = baseline.mean + t.spike_sigma * max(baseline.stddev, 1.0)
    if connections <= ceiling:
        return None
    server = snapshot.server
    return Signal(
        kind=SignalKind.CONNECTION_SPIKE,
        server_id=server.server_id,
        severity="MEDIUM",
        title=f"Unusual connection count on {server.server_id}",
        summary=(
            f"{connections} connections, against a recent average of {baseline.mean:.0f} "
            f"(± {baseline.stddev:.0f}) over {baseline.count} samples."
        ),
        evidence={
            "connections": connections,
            "baseline_mean": round(baseline.mean, 1),
            "baseline_stddev": round(baseline.stddev, 1),
            "baseline_samples": baseline.count,
        },
    )


# --------------------------------------------------------------------------
# Reachability, replication, backups
# --------------------------------------------------------------------------


def _unreachable_signal(snapshot: Snapshot, failures: int) -> Signal:
    server = snapshot.server
    return Signal(
        kind=SignalKind.SERVER_UNREACHABLE,
        server_id=server.server_id,
        severity="CRITICAL" if server.environment == "production" else "HIGH",
        title=f"{server.server_id} is not responding",
        summary=f"The last {failures} health checks failed.",
        evidence={
            "consecutive_failures": failures,
            "error_code": snapshot.health.error_code,
            "message": snapshot.health.message,
        },
    )


def _blind_signal(snapshot: Snapshot, refusals: int) -> Signal:
    server = snapshot.server
    reason = snapshot.health.message or snapshot.health.error_code
    return Signal(
        kind=SignalKind.MONITORING_BLIND,
        server_id=server.server_id,
        severity="MEDIUM",
        title=f"Numi can't check {server.server_id}",
        summary=(
            f"The server is up, but Numi's last {refusals} checks were refused "
            f"({snapshot.health.error_code}), so problems there won't be noticed: {reason}"
        ),
        evidence={
            "consecutive_refusals": refusals,
            "error_code": snapshot.health.error_code,
            "message": snapshot.health.message,
        },
    )


def _replication_signal(snapshot: Snapshot, t: Thresholds) -> Signal | None:
    problems: list[dict[str, Any]] = []
    for row in snapshot.replication.rows:  # type: ignore[union-attr]
        lag = _int_or_none(row.get("replay_lag_bytes"))
        state = str(row.get("state") or row.get("synchronization_state_desc") or "")
        suspended = _bool_or_none(row.get("is_suspended"))
        name = str(
            row.get("application_name") or row.get("availability_group") or row.get("database_id") or ""
        )
        if lag is not None and lag >= t.replication_lag_bytes:
            problems.append({"replica": name, "replay_lag_bytes": lag, "state": state})
        elif suspended:
            problems.append({"replica": name, "state": state, "suspended": True})
        elif state and state.lower() not in ("streaming", "synchronized", "synchronizing"):
            problems.append({"replica": name, "state": state})
    if not problems:
        return None
    server = snapshot.server
    return Signal(
        kind=SignalKind.REPLICATION_LAG,
        server_id=server.server_id,
        severity="HIGH" if server.environment == "production" else "MEDIUM",
        title=f"Replication problem on {server.server_id}",
        summary=f"{len(problems)} replica(s) lagging or not streaming.",
        evidence={"replicas": problems[:10]},
    )


def _backup_signal(snapshot: Snapshot, history: ServerHistory, t: Thresholds) -> Signal | None:
    server = snapshot.server
    rows = snapshot.backups.rows  # type: ignore[union-attr]
    if server.platform == "postgresql":
        # pg_stat_archiver: WAL archiving is failing if the failure counter
        # keeps climbing and the last failure is newer than the last success.
        if not rows:
            return None
        row = rows[0]
        failed = _int_or_none(row.get("failed_count"))
        previous = history.last_archiver_failed_count
        history.last_archiver_failed_count = failed
        last_failed = str(row.get("last_failed_time") or "")
        last_archived = str(row.get("last_archived_time") or "")
        if failed is None or previous is None or failed <= previous:
            return None
        if last_archived and last_failed and last_failed < last_archived:
            return None
        return Signal(
            kind=SignalKind.BACKUP_STALE,
            server_id=server.server_id,
            severity="HIGH" if server.environment == "production" else "MEDIUM",
            title=f"WAL archiving is failing on {server.server_id}",
            summary=f"WAL archive failures rose from {previous} to {failed} since the last check.",
            evidence={
                "failed_count": failed,
                "previous_failed_count": previous,
                "last_failed_time": last_failed,
                "last_archived_time": last_archived,
            },
        )
    if server.platform == "sqlserver" and server.environment == "production":
        # Only production: dev servers routinely have no backup history,
        # and an incident that is always open is noise.
        newest = max(
            (str(r.get("backup_finish_date") or "") for r in rows if str(r.get("type")) == "D"),
            default="",
        )
        age_hours = _age_hours(newest, snapshot)
        if newest and age_hours is not None and age_hours <= t.backup_max_age_hours:
            return None
        return Signal(
            kind=SignalKind.BACKUP_STALE,
            server_id=server.server_id,
            severity="HIGH",
            title=f"No recent full backup on {server.server_id}",
            summary=(
                f"The newest full backup finished {age_hours:.0f} hours ago."
                if age_hours is not None
                else "No full backup appears in the recent backup history."
            ),
            evidence={"newest_full_backup": newest or None, "max_age_hours": t.backup_max_age_hours},
        )
    return None


def _age_hours(timestamp: str, snapshot: Snapshot) -> float | None:
    if not timestamp:
        return None
    try:
        parsed = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return (snapshot.taken_at - parsed).total_seconds() / 3600


# --------------------------------------------------------------------------
# Parsing helpers — rows arrive as JSON, so numbers may be strings.
# --------------------------------------------------------------------------


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _bool_or_none(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("1", "true", "t", "yes"):
        return True
    if text in ("0", "false", "f", "no"):
        return False
    return None


def _sid(value: Any) -> str:
    """A session id, or "" for none. SQL Server reports special negative
    blocker ids (-2 orphaned DTC, -3 deferred recovery, -4/-5 latch owners);
    they are kept as chain heads so the chain is still reported, but they
    can never be a real session to act on."""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in ("", "0") else text


def _sort_key(session_id: str) -> tuple[int, str]:
    number = _int_or_none(session_id)
    return (0, f"{number:012d}") if number is not None and number >= 0 else (1, session_id)


def _duration(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 90:
        return f"{minutes} min"
    return f"{minutes // 60}h {minutes % 60:02d}m"
