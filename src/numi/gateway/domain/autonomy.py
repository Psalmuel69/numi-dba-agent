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

from numi.common.models.identity import AUTONOMOUS_CHANNEL, DBARole, VerifiedIdentity
from numi.common.models.tool import OperationType, ToolDefinition
from numi.common.observability import get_logger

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
