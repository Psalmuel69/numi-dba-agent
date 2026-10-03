"""The remediation catalog: which action, if any, Numi proposes for an
incident. Deterministic — the LLM's diagnosis informs the report, never the
choice of action. Whether the proposal may then run unattended, needs a
DBA's approval, or may only be recommended is the Gateway's decision
(gateway.domain.autonomy), not this module's.

Today there is exactly one automatic remediation: end an idle head blocker
(a transaction left open and doing nothing) that has held others up for at
least a minute. Every other incident kind is escalated with a
recommendation.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from numi.agent.autonomy.probes import MonitoredServer
from numi.common.blocking import int_or_none
from numi.common.models.incident import IncidentView

KILL_SESSION = "database.kill_session"
# Environments where a head that is only waiting on a timer (pg_sleep,
# WAITFOR) counts as idle. Mirrors the Gateway's shipped
# `preconditions.kill_session.timer_wait_counts_as_idle_in`; the Gateway's
# own setting decides regardless.
TIMER_WAIT_IDLE_ENVIRONMENTS = frozenset({"development"})
# Mirrors the Gateway's default precondition; the Gateway re-checks with
# its own read and its own configured minimum regardless.
MIN_BLOCKED_SECONDS = 60


@dataclass(frozen=True)
class Remediation:
    tool_id: str
    target: dict[str, Any]
    arguments: dict[str, Any]
    # One line a DBA reads on the approval card and in the thread.
    description: str
    # Stable per incident and action, so a retried submission is recognisable.
    step: str
    # The session this action ends, for verification.
    session_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Remediation:
        return cls(**{k: raw[k] for k in cls.__dataclass_fields__ if k in raw})


def propose(incident: IncidentView, server: MonitoredServer) -> Remediation | None:
    if incident.kind == "BLOCKING_CHAIN":
        return _end_idle_head_blocker(incident, server)
    return None


def why_no_remediation(incident: IncidentView) -> str:
    if incident.kind == "BLOCKING_CHAIN":
        chains = (incident.evidence or {}).get("chains") or []
        head = chains[0] if chains else {}
        state = head.get("head_state") or "unknown"
        if head.get("head_is_timer_wait"):
            return (
                f"the head blocker (session {head.get('head_session_id', '?')}) is only waiting "
                f"on a timer ({head.get('head_wait')}), but Numi only ends those on its own in "
                "development"
            )
        return (
            f"the head blocker (session {head.get('head_session_id', '?')}) is '{state}', "
            "not an idle transaction, so ending it could cut off real work"
        )
    if incident.kind == "LONG_RUNNING_QUERY":
        return (
            "a long query may be legitimate work (a report, a batch job, a migration), so Numi "
            "never ends running queries on its own; a DBA decides"
        )
    if incident.kind in ("CPU_PRESSURE", "MEMORY_PRESSURE"):
        return "relieving resource pressure means changing queries or configuration, which a DBA decides"
    return "Numi has no automatic fix for this kind of problem"


def _end_idle_head_blocker(incident: IncidentView, server: MonitoredServer) -> Remediation | None:
    for chain in (incident.evidence or {}).get("chains") or []:
        head = str(chain.get("head_session_id") or "")
        head_number = int_or_none(head)
        timer_idle = (
            bool(chain.get("head_is_timer_wait"))
            and server.environment in TIMER_WAIT_IDLE_ENVIRONMENTS
        )
        if head_number is None or head_number <= 0:
            continue
        if not (chain.get("head_is_idle") or timer_idle):
            continue
        if int(chain.get("max_blocked_seconds") or 0) < MIN_BLOCKED_SECONDS:
            continue
        database = chain.get("database_name") or ""
        if not database:
            continue
        blocked = int(chain.get("blocked_count") or len(chain.get("blocked_session_ids") or []))
        state = chain.get("head_state") or "idle"
        if timer_idle and not chain.get("head_is_idle"):
            state = f"{state}, only waiting on a timer ({chain.get('head_wait')})"
        reason = (
            f"Idle head blocker ({state}) holding up {blocked} session(s) for "
            f"{int(chain.get('max_blocked_seconds') or 0)}s — Numi incident {incident.incident_id}"
        )
        return Remediation(
            tool_id=KILL_SESSION,
            target={
                "environment": server.environment,
                "instance": server.server_id,
                "database": database,
                "session_id": head,
            },
            arguments={"session_id": head, "reason": reason[:480]},
            description=(
                f"End session {head} on {server.server_id} ({database}): it is {state} and "
                f"blocking {blocked} session(s). Its open transaction is rolled back."
            ),
            step=f"kill-{head}",
            session_id=head,
        )
    return None
