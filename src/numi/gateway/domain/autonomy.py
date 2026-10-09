"""The autonomy policy: what Numi may do with no human in the loop.

Numi's monitor (`agent.autonomy`) calls tools as a dedicated **autonomous
principal**, never as a DBA. That principal is not a directory user: it
exists only in the Gateway, only when `config/autonomy.yaml` exists, and
only for requests on the reserved `autonomous` channel that carry the
Agent's service token. Its identity (and therefore its RBAC role) comes
from that file, which no API can write.

Every tool gets an autonomy level per environment, 0 to 4:

  0  never, not even as a recommendation
  1  recommend only (the call is refused with AUTONOMY_NOT_PERMITTED)
  2  execute only with a human's approval
  3  execute without approval, within preconditions, limits and a breaker
  4  as 3 (reserved; `max_level` caps everything anyway)

Read-only tools are always level 3. A per-server override can only lower a
level, `max_level` caps every write's level, and `enabled: false` (the
kill switch) caps every write at 1. Anything not listed is level 0.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from sqlalchemy import select

from numi.common.blocking import analyze_blocking, chain_headed_by, head_is_idle
from numi.common.maintenance import is_within_maintenance_window
from numi.common.models.failures import FailureCode, NumiError
from numi.common.models.identity import AUTONOMOUS_CHANNEL, DBARole, VerifiedIdentity
from numi.common.models.tool import OperationType, ToolDefinition
from numi.common.observability import get_logger
from numi.gateway.infrastructure.db.models import AuditEventRecord

logger = get_logger(__name__)

LEVEL_NEVER = 0
LEVEL_RECOMMEND = 1
LEVEL_APPROVAL = 2
LEVEL_AUTONOMOUS = 3

_READ_LEVEL = LEVEL_AUTONOMOUS


@dataclass(frozen=True)
class KillSessionPreconditions:
    """What the Gateway's own fresh read must show before it lets the
    autonomous principal kill a session without approval."""

    min_blocked_seconds: int = 60
    head_blocker_states: frozenset[str] = frozenset(
        {"sleeping", "idle in transaction", "idle in transaction (aborted)"}
    )
    # Environments where a head whose current statement is only a timer
    # wait (pg_sleep, WAITFOR) also counts as idle.
    timer_wait_idle_environments: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AutonomyConfig:
    enabled: bool = True
    max_level: int = LEVEL_AUTONOMOUS
    principal_subject_id: str = "numi-autonomous"
    principal_display_name: str = "Numi (autonomous)"
    principal_role: DBARole = DBARole.DBA_L2
    levels: dict[str, dict[str, int]] = field(default_factory=dict)
    server_overrides: dict[str, dict[str, int]] = field(default_factory=dict)
    max_actions_per_server_per_hour: int = 3
    breaker_failure_threshold: int = 2
    breaker_open_minutes: int = 60
    kill_session: KillSessionPreconditions = field(default_factory=KillSessionPreconditions)

    @classmethod
    def load(cls, path: str | Path) -> AutonomyConfig | None:
        """None when the file doesn't exist: no autonomy config means no
        autonomous principal at all, so every autonomous call is refused."""
        path = Path(path)
        if not path.is_file():
            logger.info("autonomy_config_absent", path=str(path))
            return None
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict) -> AutonomyConfig:
        principal = raw.get("principal") or {}
        limits = raw.get("limits") or {}
        kill = (raw.get("preconditions") or {}).get("kill_session") or {}
        defaults = KillSessionPreconditions()
        return cls(
            enabled=bool(raw.get("enabled", True)),
            max_level=_level(raw.get("max_level", LEVEL_AUTONOMOUS)),
            principal_subject_id=str(principal.get("subject_id", "numi-autonomous")),
            principal_display_name=str(principal.get("display_name", "Numi (autonomous)")),
            principal_role=DBARole(str(principal.get("role", DBARole.DBA_L2.value))),
            levels={
                str(env): {str(tool): _level(v) for tool, v in (tools or {}).items()}
                for env, tools in (raw.get("levels") or {}).items()
            },
            server_overrides={
                str(server): {str(tool): _level(v) for tool, v in (tools or {}).items()}
                for server, tools in (raw.get("server_overrides") or {}).items()
            },
            max_actions_per_server_per_hour=int(limits.get("max_actions_per_server_per_hour", 3)),
            breaker_failure_threshold=int(limits.get("breaker_failure_threshold", 2)),
            breaker_open_minutes=int(limits.get("breaker_open_minutes", 60)),
            kill_session=KillSessionPreconditions(
                min_blocked_seconds=int(
                    kill.get("min_blocked_seconds", defaults.min_blocked_seconds)
                ),
                head_blocker_states=frozenset(
                    str(s).lower() for s in kill.get("head_blocker_states", defaults.head_blocker_states)
                ),
                timer_wait_idle_environments=frozenset(
                    str(e) for e in kill.get("timer_wait_counts_as_idle_in") or ()
                ),
            ),
        )

    def principal(self) -> VerifiedIdentity:
        """The autonomous principal's identity. `mfa_satisfied` is True
        because MFA is a property of a human's sign-in; this principal
        authenticates with the Agent's signed service token instead."""
        return VerifiedIdentity(
            subject_id=self.principal_subject_id,
            email=f"{self.principal_subject_id}@numi.internal",
            display_name=self.principal_display_name,
            enterprise_groups=["numi-autonomy"],
            dba_roles=[self.principal_role],
            mfa_satisfied=True,
            authenticated_at=dt.datetime.now(dt.UTC).isoformat(),
        )

    def level_for(self, tool: ToolDefinition, *, environment: str, server_id: str) -> int:
        if tool.operation_type == OperationType.READ:
            # Neither the kill switch nor `max_level` stops Numi from
            # looking: detection must keep working while actions are off.
            return _READ_LEVEL
        level = self.levels.get(environment, {}).get(tool.tool_id, LEVEL_NEVER)
        override = self.server_overrides.get(server_id, {}).get(tool.tool_id)
        if override is not None:
            level = min(level, override)
        if not self.enabled:
            level = min(level, LEVEL_RECOMMEND)
        return min(level, self.max_level)


def _level(value) -> int:
    level = int(value)
    if not 0 <= level <= 4:
        raise ValueError(f"autonomy level must be 0-4, got {level}")
    return level


def is_autonomous(channel: str) -> bool:
    return channel == AUTONOMOUS_CHANNEL


# ---------------------------------------------------------------------------
# The gate: the Gateway's decision for one autonomous write
# ---------------------------------------------------------------------------

# Audit event types this module writes and reads. State lives in the
# append-only audit log, so limits and the breaker survive restarts and
# nothing the Agent says can reset them.
AUTONOMOUS_EXECUTION = "AUTONOMOUS_EXECUTION"
AUTONOMOUS_ACTION_OUTCOME = "AUTONOMOUS_ACTION_OUTCOME"
OUTCOME_VERIFIED = "VERIFIED"
OUTCOME_UNRESOLVED = "UNRESOLVED"
OUTCOME_FAILED = "FAILED"
FAILED_OUTCOMES = frozenset({OUTCOME_UNRESOLVED, OUTCOME_FAILED})


@dataclass(frozen=True)
class AutonomyVerdict:
    level: int
    # Human approval is required before this call may run.
    requires_approval: bool
    # Approval the RBAC policy would have required is waived: a level-3
    # action whose preconditions, limits and breaker all passed.
    waived: bool = False
    evidence: dict = field(default_factory=dict)


class AutonomyGate:
    """Decides what an autonomous write may do. Only ever tightens what RBAC
    and policy already decided (a DENY never reaches here), except for the
    one thing it exists for: at level 3, and only when every check below
    passes, it waives a REQUIRES_APPROVAL so Numi can act unattended.

    `read_tool(ctx, tool_id)` returns fresh rows of a read-only tool for
    the target, read by the Gateway itself — never evidence the Agent
    supplied."""

    def __init__(self, config: AutonomyConfig, session, read_tool):
        self._config = config
        self._session = session
        self._read_tool = read_tool

    async def evaluate(
        self,
        *,
        tool: ToolDefinition,
        ctx,
        target,
        requires_dual_approval: bool,
        arguments: dict | None = None,
    ):
        level = self._config.level_for(
            tool, environment=ctx.environment.value, server_id=ctx.server.id
        )
        if tool.operation_type == OperationType.READ:
            return AutonomyVerdict(level=level, requires_approval=False)
        if level <= LEVEL_RECOMMEND:
            reason = (
                f"autonomy level {level}"
                if self._config.enabled
                else "autonomous actions are switched off"
            )
            raise NumiError(
                FailureCode.AUTONOMY_NOT_PERMITTED,
                f"Numi may only recommend '{tool.tool_id}' in {ctx.environment.value} "
                f"({reason}); a DBA has to run it.",
            )
        if level == LEVEL_APPROVAL or requires_dual_approval:
            return AutonomyVerdict(level=level, requires_approval=True)

        check = _PRECONDITIONS.get(tool.tool_id)
        if check is None:
            # Level 3 without defined preconditions is never unattended.
            return AutonomyVerdict(level=level, requires_approval=True)

        server_id = ctx.server.id
        now = dt.datetime.now(dt.UTC)
        failures = await self.recent_outcomes(
            server_id, since=now - dt.timedelta(minutes=self._config.breaker_open_minutes)
        )
        failed = [o for o in failures if o in FAILED_OUTCOMES]
        if len(failed) >= self._config.breaker_failure_threshold:
            raise NumiError(
                FailureCode.AUTONOMY_NOT_PERMITTED,
                f"Numi's circuit breaker for {server_id} is open: {len(failed)} of its recent "
                f"autonomous actions failed or didn't fix the problem, so it won't act there on "
                f"its own for up to {self._config.breaker_open_minutes} minutes.",
            )
        actions = await self.recent_executions(server_id, since=now - dt.timedelta(hours=1))
        if actions >= self._config.max_actions_per_server_per_hour:
            raise NumiError(
                FailureCode.AUTONOMY_NOT_PERMITTED,
                f"Numi has already acted on its own {actions} times on {server_id} in the last "
                f"hour (the limit is {self._config.max_actions_per_server_per_hour}).",
            )
        evidence = await check(self, ctx, target, arguments or {})
        return AutonomyVerdict(
            level=level, requires_approval=False, waived=True, evidence=evidence
        )

    async def recent_executions(self, server_id: str, *, since: dt.datetime) -> int:
        return len(await self._events(AUTONOMOUS_EXECUTION, server_id, since))

    async def recent_outcomes(self, server_id: str, *, since: dt.datetime) -> list[str]:
        return [e.execution_result for e in await self._events(AUTONOMOUS_ACTION_OUTCOME, server_id, since)]

    async def _events(self, event_type: str, server_id: str, since: dt.datetime):
        return await autonomy_events(self._session, event_type, since=since, server_id=server_id)

    async def _kill_session_preconditions(self, ctx, target, arguments) -> dict:
        rules = self._config.kill_session

        def refuse(why: str) -> NumiError:
            return NumiError(
                FailureCode.AUTONOMY_NOT_PERMITTED,
                f"Numi won't end session {target.session_id} on its own: {why}.",
            )

        try:
            rows = await self._read_tool(ctx, "database.get_blocking_sessions")
        except Exception as exc:  # noqa: BLE001 — no fresh evidence, no action
            # A distinct code: nothing was decided about the session, the
            # evidence just couldn't be read, so the caller may try again.
            raise NumiError(
                FailureCode.DEPENDENCY_UNAVAILABLE,
                f"Numi won't end session {target.session_id} on its own right now: its own "
                f"re-check of blocking failed ({type(exc).__name__}).",
            ) from exc
        chain = chain_headed_by(analyze_blocking(rows), str(target.session_id))
        if chain is None:
            raise refuse("it is not the head of a blocking chain right now")
        if not chain.head_is_real_session:
            raise refuse("the head of that chain is not a user session")
        timer_ok = ctx.environment.value in rules.timer_wait_idle_environments
        if not head_is_idle(chain, rules.head_blocker_states, timer_wait_is_idle=timer_ok):
            if chain.head_is_timer_wait:
                allowed = ", ".join(sorted(rules.timer_wait_idle_environments)) or "no environment"
                raise refuse(
                    f"it is only waiting on a timer ({chain.head_wait}), which counts as idle "
                    f"only in {allowed}"
                )
            raise refuse(
                f"it is '{chain.head_state or 'unknown'}', not idle — it may be doing real work"
            )
        if chain.max_blocked_seconds < rules.min_blocked_seconds:
            raise refuse(
                f"it has blocked others for {chain.max_blocked_seconds}s, under the "
                f"{rules.min_blocked_seconds}s minimum"
            )
        return {
            "head_session_id": chain.head_session_id,
            "head_state": chain.head_state,
            "head_wait": chain.head_wait,
            "head_open_transactions": chain.head_open_transactions,
            "blocked_session_ids": list(chain.blocked_session_ids[:20]),
            "max_blocked_seconds": chain.max_blocked_seconds,
        }


    async def _maintenance_preconditions(self, ctx, target, arguments) -> dict:
        """Planned maintenance runs unattended only inside the server's
        maintenance window, and only while the Gateway's own fresh read
        still lists that table (or index) as needing it."""
        what = maintenance_item(target, arguments)

        def refuse(why: str) -> NumiError:
            return NumiError(
                FailureCode.AUTONOMY_NOT_PERMITTED,
                f"Numi won't run this maintenance on {what} on its own: {why}.",
            )

        if not is_within_maintenance_window(ctx.maintenance_window):
            raise refuse("it is outside the server's maintenance window")
        match = await fresh_maintenance_listing(self._read_tool, ctx, target, arguments)
        if match is None:
            raise refuse("a fresh check no longer lists it as needing maintenance")
        return {"candidate": match, "in_window": True}


def maintenance_item(target, arguments: dict) -> str:
    """'schema.table' or 'schema.table (index)', for refusals."""
    schema = (target.schema_name or arguments.get("schema_name") or "").lower()
    table = (target.object_name or arguments.get("table") or "").lower()
    index = (arguments.get("index_name") or "").lower()
    return f"{schema}.{table}" + (f" ({index})" if index else "")


async def fresh_maintenance_listing(read_tool, ctx, target, arguments: dict) -> dict | None:
    """The Gateway's own fresh `get_maintenance_candidates` row for this
    statistics update (stale statistics) or index rebuild (fragmented
    index), or None when it no longer needs it. Shared by the autonomy
    gate and maintenance schedules: maintenance never runs on the Agent's
    word that a table needs it."""
    schema = (target.schema_name or arguments.get("schema_name") or "").lower()
    table = (target.object_name or arguments.get("table") or "").lower()
    index = (arguments.get("index_name") or "").lower()
    try:
        rows = await read_tool(ctx, "database.get_maintenance_candidates")
    except Exception as exc:  # noqa: BLE001 — no fresh evidence, no action
        raise NumiError(
            FailureCode.DEPENDENCY_UNAVAILABLE,
            f"Numi won't run this maintenance on {maintenance_item(target, arguments)} right now: "
            f"its own re-check failed ({type(exc).__name__}).",
        ) from exc
    wanted = "fragmented_index" if index else "stale_statistics"
    match = next(
        (
            r
            for r in rows
            if r.get("candidate") == wanted
            and str(r.get("schema_name") or "").lower() == schema
            and str(r.get("table_name") or "").lower() == table
            and (not index or str(r.get("index_name") or "").lower() == index)
        ),
        None,
    )
    return None if match is None else {k: _jsonable(v) for k, v in match.items()}


def _jsonable(value):
    return value if value is None or isinstance(value, (str, int, float, bool)) else str(value)


_PRECONDITIONS = {
    "database.kill_session": AutonomyGate._kill_session_preconditions,
    "database.update_statistics": AutonomyGate._maintenance_preconditions,
    "database.rebuild_index": AutonomyGate._maintenance_preconditions,
}


async def autonomy_events(session, event_type: str, *, since: dt.datetime, server_id: str | None = None):
    """Autonomy audit events of one type since a time, optionally for one
    server. `server_id` lives in `correlation_ids` (the audit table has no
    server column); the volume is a handful per hour, so it's filtered here
    rather than with engine-specific JSON operators."""
    stmt = select(AuditEventRecord).where(
        AuditEventRecord.event_type == event_type, AuditEventRecord.created_at >= since
    )
    rows = list((await session.execute(stmt)).scalars().all())
    if server_id is None:
        return rows
    return [r for r in rows if (r.correlation_ids or {}).get("server_id") == server_id]
