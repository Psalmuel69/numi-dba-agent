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
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from numi.agent.autonomy.probes import Snapshot
from numi.common.blocking import BlockingChain, analyze_blocking, bool_or_none, int_or_none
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
    # Storage running out, now or projected (agent.autonomy.capacity).
    CAPACITY_RISK = "CAPACITY_RISK"
    # Performance (capability gap #3).
    LONG_RUNNING_QUERY = "LONG_RUNNING_QUERY"
    CPU_PRESSURE = "CPU_PRESSURE"
    MEMORY_PRESSURE = "MEMORY_PRESSURE"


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
    long_query_seconds: int = 600
    long_query_high_seconds: int = 3600
    cpu_busy_pct: float = 90.0
    cpu_consecutive: int = 3
    memory_grants_consecutive: int = 2


@dataclass
class ServerHistory:
    """The only state detectors need across cycles, kept in memory by the
    runtime (a restart simply starts the counts again)."""

    consecutive_unreachable: int = 0
    consecutive_saturated: int = 0
    consecutive_refused: int = 0
    last_archiver_failed_count: int | None = None
    consecutive_cpu_busy: int = 0
    consecutive_grants_pending: int = 0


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
        if snapshot.health_ms is not None:
            metrics["health_check_ms"] = snapshot.health_ms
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
    chains: list[BlockingChain] = []
    if snapshot.blocking is not None and snapshot.blocking.ok:
        evaluated.add(SignalKind.BLOCKING_CHAIN)
        chains = analyze_blocking(snapshot.blocking.rows)
        metrics["blocked_sessions"] = float(sum(len(c.blocked_session_ids) for c in chains))
        long_chains = [c for c in chains if c.max_blocked_seconds >= t.blocking_min_seconds]
        if long_chains:
            signals.append(_blocking_signal(snapshot, long_chains))

    # -- performance (capability gap #3) -------------------------------------
    if snapshot.health.ok and snapshot.health.rows:
        signals.extend(_resource_signals(snapshot, snapshot.health.rows[0], history, t, evaluated, metrics))
    if snapshot.running is not None and snapshot.running.ok:
        evaluated.add(SignalKind.LONG_RUNNING_QUERY)
        in_chains = {c.head_session_id for c in chains} | {s for c in chains for s in c.blocked_session_ids}
        long_queries = _long_queries(snapshot.running.rows, server.platform, in_chains, t)
        metrics["long_running_queries"] = float(len(long_queries))
        if long_queries:
            signals.append(_long_query_signal(snapshot, long_queries, t))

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
# Performance: long-running queries, CPU and memory pressure
# --------------------------------------------------------------------------

# SQL Server requests that are long by design, not stuck work: WAITFOR,
# Service Broker receives, the health diagnostics loop, and live readers of
# Extended Events sessions and traces.
_SQLSERVER_IDLE_WAITS = (
    "WAITFOR",
    "BROKER_RECEIVE_WAITFOR",
    "SP_SERVER_DIAGNOSTICS_SLEEP",
    "XE_LIVE_TARGET_TVF",
    "TRACEWRITE",
)
_ISO_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?$")
_CLOCK_DURATION = re.compile(r"^(?:(\d+) days?, )?(\d+):(\d\d):(\d\d(?:\.\d+)?)$")


def duration_seconds(row: dict[str, Any]) -> float | None:
    """How long a running query has run: SQL Server's total_elapsed_time
    (ms), MySQL's duration_seconds (the processlist TIME), or Postgres'
    duration (an ISO 8601 interval once serialised, e.g. "PT12M3.5S";
    "0:12:03" or a number of seconds also accepted)."""
    elapsed = row.get("total_elapsed_time")
    if elapsed is not None:
        try:
            return float(elapsed) / 1000.0
        except (TypeError, ValueError):
            return None
    if row.get("duration_seconds") is not None:
        try:
            return float(row["duration_seconds"])
        except (TypeError, ValueError):
            return None
    value = row.get("duration")
    if value is None:
        return None
    if isinstance(value, int | float):
        return float(value)
    text = str(value).strip()
    iso = _ISO_DURATION.match(text)
    if iso and any(iso.groups()):
        days, hours, minutes, seconds = (float(g) if g else 0.0 for g in iso.groups())
        return days * 86400 + hours * 3600 + minutes * 60 + seconds
    clock = _CLOCK_DURATION.match(text)
    if clock:
        days, hours, minutes, seconds = (float(g) if g else 0.0 for g in clock.groups())
        return days * 86400 + hours * 3600 + minutes * 60 + seconds
    return None


def _long_queries(
    rows: list[dict[str, Any]], platform: str, in_chains: set[str], t: Thresholds
) -> list[dict[str, Any]]:
    """User queries running longer than the threshold. Excluded: sessions in
    a blocking chain (BLOCKING_CHAIN covers them), sessions waiting on a lock,
    deliberate waits (WAITFOR, pg_sleep, SLEEP()), and Postgres background
    processes and sessions that aren't executing (idle in transaction is not
    a query)."""
    found = []
    for row in rows:
        session = str(row.get("session_id"))
        if session in in_chains:
            continue
        if platform == "sqlserver":
            wait = str(row.get("wait_type") or "").upper()
            if wait.startswith("LCK_") or wait in _SQLSERVER_IDLE_WAITS:
                continue
            if str(row.get("status") or "").lower() == "background":
                continue
        elif platform in ("mysql", "mariadb"):
            # The processlist STATE: SELECT SLEEP() is 'User sleep'; lock
            # waits are 'Waiting for table metadata lock' and the like.
            state = str(row.get("state") or "").lower()
            if state == "user sleep" or state.startswith("waiting for"):
                continue
        else:
            if str(row.get("state") or "active").lower() != "active":
                continue
            backend = row.get("backend_type")
            if backend is not None and str(backend) != "client backend":
                continue
            if row.get("wait_event_type") == "Lock" or row.get("wait_event") == "PgSleep":
                continue
        seconds = duration_seconds(row)
        if seconds is None or seconds < t.long_query_seconds:
            continue
        found.append(
            {
                "session_id": session,
                "database": row.get("database_name"),
                "duration_seconds": int(seconds),
                "query_text": str(row.get("query_text") or "")[:300],
            }
        )
    return sorted(found, key=lambda q: -q["duration_seconds"])


def _long_query_signal(snapshot: Snapshot, queries: list[dict[str, Any]], t: Thresholds) -> Signal:
    server = snapshot.server
    longest = queries[0]
    where = f" in {longest['database']}" if longest.get("database") else ""
    return Signal(
        kind=SignalKind.LONG_RUNNING_QUERY,
        server_id=server.server_id,
        severity="HIGH" if longest["duration_seconds"] >= t.long_query_high_seconds else "MEDIUM",
        title=f"Long-running query on {server.server_id}",
        summary=(
            f"{len(queries)} query(ies) running longer than {t.long_query_seconds // 60} min; the longest is "
            f"session {longest['session_id']}{where}, running for {_minutes(longest['duration_seconds'])}."
        ),
        evidence={"queries": queries[:3], "count": len(queries), "threshold_seconds": t.long_query_seconds},
    )


def _resource_signals(
    snapshot: Snapshot,
    row: dict[str, Any],
    history: ServerHistory,
    t: Thresholds,
    evaluated: set[SignalKind],
    metrics: dict[str, float],
) -> list[Signal]:
    """CPU and memory pressure, where the engine reports them (SQL Server)."""
    server = snapshot.server
    out: list[Signal] = []
    sql_cpu = int_or_none(row.get("sql_cpu_percent"))
    idle = int_or_none(row.get("system_idle_percent"))
    busy = (100 - idle) if idle is not None else sql_cpu
    if busy is not None:
        evaluated.add(SignalKind.CPU_PRESSURE)
        metrics["host_cpu_percent"] = float(busy)
        if sql_cpu is not None:
            metrics["sql_cpu_percent"] = float(sql_cpu)
        history.consecutive_cpu_busy = history.consecutive_cpu_busy + 1 if busy >= t.cpu_busy_pct else 0
        if history.consecutive_cpu_busy >= t.cpu_consecutive:
            share = f" ({sql_cpu}% of it SQL Server)" if sql_cpu is not None else ""
            out.append(
                Signal(
                    kind=SignalKind.CPU_PRESSURE,
                    server_id=server.server_id,
                    severity="HIGH" if busy >= 98 else "MEDIUM",
                    title=f"CPU pressure on {server.server_id}",
                    summary=(
                        f"The host CPU is {busy}% busy{share}, for {history.consecutive_cpu_busy} "
                        "probes in a row."
                    ),
                    evidence={
                        "host_cpu_percent": busy,
                        "sql_cpu_percent": sql_cpu,
                        "consecutive_probes": history.consecutive_cpu_busy,
                    },
                )
            )
    grants = int_or_none(row.get("memory_grants_pending"))
    if grants is not None:
        evaluated.add(SignalKind.MEMORY_PRESSURE)
        metrics["memory_grants_pending"] = float(grants)
        ple = int_or_none(row.get("page_life_expectancy"))
        if ple is not None:
            metrics["page_life_expectancy"] = float(ple)
        history.consecutive_grants_pending = history.consecutive_grants_pending + 1 if grants > 0 else 0
        if history.consecutive_grants_pending >= t.memory_grants_consecutive:
            out.append(
                Signal(
                    kind=SignalKind.MEMORY_PRESSURE,
                    server_id=server.server_id,
                    severity="HIGH" if grants >= 5 else "MEDIUM",
                    title=f"Memory pressure on {server.server_id}",
                    summary=(
                        f"{grants} query(ies) are waiting for a memory grant, for "
                        f"{history.consecutive_grants_pending} probes in a row"
                        + (f"; page life expectancy is {ple}s." if ple is not None else ".")
                    ),
                    evidence={
                        "memory_grants_pending": grants,
                        "page_life_expectancy": ple,
                        "consecutive_probes": history.consecutive_grants_pending,
                    },
                )
            )
    return out


def _minutes(seconds: int) -> str:
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"


# --------------------------------------------------------------------------
# Blocking
# --------------------------------------------------------------------------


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
        if worst.head_is_timer_wait:
            head_desc += f", only waiting on a timer ({worst.head_wait})"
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
        "head_wait": chain.head_wait,
        "head_is_timer_wait": chain.head_is_timer_wait,
        "head_idle_seconds": chain.head_idle_seconds,
        "head_transaction_seconds": chain.head_transaction_seconds,
        "head_open_transactions": chain.head_open_transactions,
        "head_query": chain.head_query,
        "database_name": chain.database_name,
        "blocked_session_ids": list(chain.blocked_session_ids[:20]),
        "blocked_count": len(chain.blocked_session_ids),
        "max_blocked_seconds": chain.max_blocked_seconds,
    }


# --------------------------------------------------------------------------
# Connections
# --------------------------------------------------------------------------


def _connections(row: dict[str, Any]) -> int | None:
    for key in ("client_connections", "active_connections", "active_sessions"):
        value = int_or_none(row.get(key))
        if value is not None:
            return value
    return None


def _saturation(row: dict[str, Any]) -> tuple[int, int, float] | None:
    """(in use, usable, percent) — Postgres only, where the engine has a
    hard connection ceiling to measure against. The monitor's own probe
    connection is not counted against the server."""
    max_connections = int_or_none(row.get("max_connections"))
    used = int_or_none(row.get("client_connections"))
    if used is None:
        used = int_or_none(row.get("active_connections"))
    if not max_connections or used is None:
        return None
    reserved = int_or_none(row.get("reserved_connections")) or 0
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
    """Postgres: a replica whose replay lag is over the threshold.
    `pg_stat_replication` also lists WAL senders that are not replicas —
    a running `pg_basebackup` shows up with state 'backup' — and a replica
    in 'startup'/'catchup' is judged by its lag, not its state. Found live:
    a base backup on postgres-dev-02 was reported as two broken replicas.
    SQL Server: an availability-group database that is suspended or not
    synchronizing."""
    problems: list[dict[str, Any]] = []
    for row in snapshot.replication.rows:  # type: ignore[union-attr]
        state = str(row.get("state") or row.get("synchronization_state_desc") or "")
        if state.lower() == "backup":
            continue
        lag = int_or_none(row.get("replay_lag_bytes"))
        suspended = bool_or_none(row.get("is_suspended"))
        name = str(
            row.get("application_name") or row.get("availability_group") or row.get("database_id") or ""
        )
        if lag is not None and lag >= t.replication_lag_bytes:
            problems.append({"replica": name, "replay_lag_bytes": lag, "state": state})
        elif suspended:
            problems.append({"replica": name, "state": state, "suspended": True})
        elif row.get("synchronization_state_desc") and state.upper() == "NOT SYNCHRONIZING":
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
        failed = int_or_none(row.get("failed_count"))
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


def _duration(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 90:
        return f"{minutes} min"
    return f"{minutes // 60}h {minutes % 60:02d}m"
