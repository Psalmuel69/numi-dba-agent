"""Probes: the monitor's read-only view of one server per cycle.

Every probe is an ordinary `ToolCallRequest` to the Gateway on the reserved
autonomous channel. Nothing here talks to a database directly, and nothing
here can write: the tools are read-only diagnostics, and the Gateway would
refuse anything else from this principal that its autonomy policy doesn't
allow.
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass, field
from typing import Any

from numi.common.ids import new_id
from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.tool import ToolCallRequest, ToolCallStatus
from numi.common.observability import get_logger

logger = get_logger(__name__)

HEALTH_TOOL = "database.get_health"
BLOCKING_TOOL = "database.get_blocking_sessions"
RUNNING_TOOL = "database.get_running_queries"
REPLICATION_TOOL = "database.get_replication_status"
BACKUP_TOOL = "database.get_backup_status"
STORAGE_TOOL = "database.get_storage"

# The account id sent alongside the autonomous channel. The Gateway ignores
# it for identity (the principal comes from its own config); it only makes
# the monitor's calls recognizable in logs.
MONITOR_ACCOUNT = "numi-monitor"

# Failure codes that mean "the server didn't answer", as opposed to "the
# server answered and the query failed" or "the Gateway refused". Only
# these count towards SERVER_UNREACHABLE.
UNREACHABLE_CODES = frozenset({"DATABASE_UNAVAILABLE", "EXECUTION_TIMEOUT", "TRANSPORT_ERROR"})


@dataclass(frozen=True)
class MonitoredServer:
    server_id: str
    platform: str
    environment: str
    interval_seconds: int
    # From the server registry: business impact (priority), relations
    # (correlation), the maintenance window, and an optional capacity limit.
    criticality: str = "standard"
    classification: str = "internal"
    related_servers: tuple[str, ...] = ()
    maintenance_window: dict = field(default_factory=dict, compare=False, hash=False)
    capacity_limit_gb: float | None = None
    # Databases (lower-cased) left out of per-database monitoring.
    excluded_databases: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProbeResult:
    tool_id: str
    ok: bool
    rows: list[dict[str, Any]] = field(default_factory=list)
    error_code: str = ""
    message: str = ""

    @property
    def unreachable(self) -> bool:
        return not self.ok and self.error_code in UNREACHABLE_CODES


@dataclass(frozen=True)
class Snapshot:
    server: MonitoredServer
    taken_at: dt.datetime
    health: ProbeResult
    blocking: ProbeResult | None = None
    running: ProbeResult | None = None
    replication: ProbeResult | None = None
    backups: ProbeResult | None = None
    # How long the health check took to answer, end to end (Gateway,
    # Execution service, the database): the dashboard's response-time line.
    health_ms: float | None = None

    @property
    def reachable(self) -> bool:
        return not self.health.unreachable


class Prober:
    def __init__(self, tool_client):
        self._tools = tool_client

    async def probe(self, server: MonitoredServer, *, include_slow_checks: bool) -> Snapshot:
        """One cycle's reads. When the health probe shows the server is
        down, nothing else is attempted: each would only wait out its own
        timeout against the same dead server."""
        started = time.monotonic()
        health = await self.call(server, HEALTH_TOOL)
        health_ms = round((time.monotonic() - started) * 1000, 1)
        if health.unreachable:
            return Snapshot(server=server, taken_at=_now(), health=health)
        blocking = await self.call(server, BLOCKING_TOOL)
        running = await self.call(server, RUNNING_TOOL)
        replication = backups = None
        if include_slow_checks:
            replication = await self.call(server, REPLICATION_TOOL)
            backups = await self.call(server, BACKUP_TOOL)
        return Snapshot(
            server=server,
            taken_at=_now(),
            health=health,
            blocking=blocking,
            running=running,
            replication=replication,
            backups=backups,
            health_ms=health_ms if health.ok else None,
        )

    async def call(
        self,
        server: MonitoredServer,
        tool_id: str,
        *,
        reason: str = "Numi monitor probe",
        database: str | None = None,
    ) -> ProbeResult:
        target = {"environment": server.environment, "instance": server.server_id}
        if database:
            target["database"] = database
        request = ToolCallRequest(
            tool_id=tool_id,
            arguments={},
            target=target,
            reason=reason,
            conversation_id=f"monitor:{server.server_id}",
            request_id=new_id("probe"),
            channel=AUTONOMOUS_CHANNEL,
            channel_account_id=MONITOR_ACCOUNT,
        )
        try:
            response = await self._tools.submit(request)
        except Exception as exc:  # noqa: BLE001 — a probe failure is data, never a crash
            logger.warning(
                "monitor_probe_transport_error",
                server_id=server.server_id,
                tool_id=tool_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return ProbeResult(
                tool_id=tool_id,
                ok=False,
                error_code="TRANSPORT_ERROR",
                message=f"{type(exc).__name__}: {exc}"[:300],
            )
        if response.status == ToolCallStatus.EXECUTED:
            rows = list((response.result or {}).get("rows") or [])
            return ProbeResult(tool_id=tool_id, ok=True, rows=rows)
        return ProbeResult(
            tool_id=tool_id,
            ok=False,
            error_code=str(response.failure_code or response.status.value),
            message=(response.message or "")[:300],
        )


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)
