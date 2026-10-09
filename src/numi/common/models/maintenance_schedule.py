"""Maintenance schedules a DBA asks for in chat (see
gateway.domain.maintenance_schedules for the rules)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ScheduleOperation = Literal["update_statistics", "rebuild_index"]
ScheduleDecisionKind = Literal["approve", "reject", "pause", "resume", "cancel"]


class MaintenanceScheduleCreate(BaseModel):
    """What the Agent sends for a DBA's request. The requester is the
    channel account; the Gateway resolves who that is, as for a tool call."""

    model_config = ConfigDict(extra="forbid")

    channel: str
    channel_account_id: str
    conversation_id: str
    server_id: str
    # Empty: every user database on the server, as found at run time.
    databases: list[str] = Field(default_factory=list, max_length=20)
    operations: list[ScheduleOperation] = Field(min_length=1, max_length=2)
    # numi.common.schedules.Cadence as a dict.
    cadence: dict[str, Any]
    change_ticket: str | None = None
    max_items: int = Field(default=5, ge=1, le=20)
    run_minutes: int = Field(default=60, ge=15, le=240)
    request_text: str = Field(default="", max_length=1000)


class ScheduleDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: str
    channel_account_id: str
    decision: ScheduleDecisionKind


class ScheduleRunClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    occurrence_start: str
