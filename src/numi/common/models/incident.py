"""Incident persistence models: the wire contract between the Agent's
monitor (`agent.autonomy`), which detects and drives incidents, and the
Gateway, which stores them. Same split as `common.models.investigation`:
the Agent has no database access of its own, so everything here travels
over `ToolClient`.
"""

from __future__ import annotations

import datetime as dt
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class IncidentState(str, Enum):
    DETECTED = "DETECTED"
    INVESTIGATING = "INVESTIGATING"
    DIAGNOSED = "DIAGNOSED"
    REMEDIATING = "REMEDIATING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    VERIFYING = "VERIFYING"
    ESCALATED = "ESCALATED"
    # Closed states. RESOLVED: Numi (or an approved action) fixed it and a
    # re-check confirmed it. RECOVERED: the condition cleared by itself
    # (or by someone outside Numi) with no action from Numi.
    RESOLVED = "RESOLVED"
    RECOVERED = "RECOVERED"


CLOSED_STATES = frozenset({IncidentState.RESOLVED, IncidentState.RECOVERED})


class IncidentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    incident_id: str
    server_id: str
    kind: str
    fingerprint: str
    severity: str
    title: str
    summary: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)
    candidate_action: dict[str, Any] | None = None
    source: str = "monitor"
    state: IncidentState = IncidentState.DETECTED
    detected_at: dt.datetime
    priority: str = "P4"
    group_id: str | None = None


class IncidentUpdateRequest(BaseModel):
    """A partial update: `None` means "leave unchanged", same convention as
    `InvestigationUpdateRequest`."""

    model_config = ConfigDict(extra="ignore")

    # Compare-and-set: apply this update only if the incident is still in
    # this state (else the Gateway answers 409 and nothing changes). The
    # monitor and the responder both move incidents along; this is what
    # stops one from overwriting the other's transition.
    expected_state: IncidentState | None = None
    state: IncidentState | None = None
    severity: str | None = None
    summary: str | None = None
    evidence: dict[str, Any] | None = None
    diagnosis: str | None = None
    candidate_action: dict[str, Any] | None = None
    investigation_id: str | None = None
    approval_id: str | None = None
    action_request_ids: list[str] | None = None
    slack_thread_ts: str | None = None
    last_seen_at: dt.datetime | None = None
    resolved_at: dt.datetime | None = None
    occurrences: int | None = None
    false_positive: bool | None = None
    priority: str | None = None
    group_id: str | None = None


class IncidentStateConflict(Exception):
    """The incident was no longer in the `expected_state` an update named."""


class IncidentEventCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)


class IncidentView(BaseModel):
    """What the Gateway returns for one incident."""

    model_config = ConfigDict(extra="ignore")

    incident_id: str
    server_id: str | None = None
    kind: str | None = None
    fingerprint: str | None = None
    title: str = ""
    severity: str = ""
    status: str = "OPEN"
    state: IncidentState | None = None
    summary: str | None = None
    evidence: dict[str, Any] | None = None
    diagnosis: str | None = None
    candidate_action: dict[str, Any] | None = None
    investigation_id: str | None = None
    approval_id: str | None = None
    action_request_ids: list[str] | None = None
    slack_thread_ts: str | None = None
    source: str | None = None
    detected_at: dt.datetime | None = None
    last_seen_at: dt.datetime | None = None
    resolved_at: dt.datetime | None = None
    occurrences: int | None = None
    false_positive: bool | None = None
    priority: str | None = None
    group_id: str | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    @property
    def is_open(self) -> bool:
        return self.state not in CLOSED_STATES


class IncidentEventView(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: dt.datetime


class MetricSample(BaseModel):
    model_config = ConfigDict(extra="ignore")

    server_id: str
    metric: str
    value: float
    ts: dt.datetime


class MetricSampleBatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    samples: list[MetricSample] = Field(default_factory=list)


class MetricTrend(BaseModel):
    """A least-squares line through one metric's samples over a window:
    `slope_per_hour` in the metric's own unit. `count` 0 (or a short span)
    means there isn't enough history to project anything yet."""

    server_id: str
    metric: str
    count: int = 0
    span_hours: float = 0.0
    latest: float | None = None
    slope_per_hour: float = 0.0


class MetricBaseline(BaseModel):
    """Mean and standard deviation of one metric on one server over a
    window. `count` 0 means there is no history to compare against yet."""

    server_id: str
    metric: str
    count: int = 0
    mean: float = 0.0
    stddev: float = 0.0
