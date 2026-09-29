"""Incident persistence and metric baselines (the Agent's monitor).

Service-token protected like `investigations`: only the Agent calls these,
and it only records what its own deterministic detectors observed. Nothing
here can change what Numi is *allowed* to do — that is the autonomy
config's job (`gateway.domain.autonomy`), which no endpoint writes.
"""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, HTTPException, Query

from numi.common.models.incident import (
    IncidentCreateRequest,
    IncidentEventCreateRequest,
    IncidentStateConflict,
    IncidentUpdateRequest,
    MetricSampleBatch,
)
from numi.gateway.api.deps import get_state, require_agent_service_token
from numi.gateway.api.state import GatewayState
from numi.gateway.infrastructure.db.models import IncidentEventRecord, IncidentRecord

router = APIRouter(
    prefix="/v1/incidents", tags=["incidents"], dependencies=[Depends(require_agent_service_token)]
)
metrics_router = APIRouter(
    prefix="/v1/metric-samples",
    tags=["incidents"],
    dependencies=[Depends(require_agent_service_token)],
)


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _serialize(record: IncidentRecord) -> dict:
    return {
        "incident_id": record.incident_id,
        "server_id": record.server_id,
        "kind": record.kind,
        "fingerprint": record.fingerprint,
        "title": record.title,
        "severity": record.severity,
        "status": record.status,
        "state": record.state,
        "summary": record.summary,
        "evidence": record.evidence,
        "diagnosis": record.diagnosis,
        "candidate_action": record.candidate_action,
        "investigation_id": record.investigation_id,
        "approval_id": record.approval_id,
        "action_request_ids": record.action_request_ids,
        "slack_thread_ts": record.slack_thread_ts,
        "source": record.source,
        "detected_at": _iso(record.detected_at),
        "last_seen_at": _iso(record.last_seen_at),
        "resolved_at": _iso(record.resolved_at),
        "occurrences": record.occurrences,
        "false_positive": record.false_positive,
        "priority": record.priority,
        "group_id": record.group_id,
        "created_at": _iso(record.created_at),
        "updated_at": _iso(record.updated_at),
    }


def _serialize_event(record: IncidentEventRecord) -> dict:
    return {
        "event_type": record.event_type,
        "payload": record.payload,
        "created_at": _iso(record.created_at),
    }


@router.get("")
async def list_incidents(
    open_only: bool = Query(default=False),
    server_id: str | None = Query(default=None),
    fingerprint: str | None = Query(default=None),
    approval_id: str | None = Query(default=None),
    slack_thread_ts: str | None = Query(default=None),
    group_id: str | None = Query(default=None),
    since_minutes: int | None = Query(default=None, ge=1, le=60 * 24 * 90),
    limit: int = Query(default=50, ge=1, le=500),
    state: GatewayState = Depends(get_state),
) -> list[dict]:
    records = await state.incident_store.list_incidents(
        open_only=open_only,
        server_id=server_id,
        fingerprint=fingerprint,
        approval_id=approval_id,
        slack_thread_ts=slack_thread_ts,
        group_id=group_id,
        since=(
            dt.datetime.now(dt.UTC) - dt.timedelta(minutes=since_minutes) if since_minutes else None
        ),
        limit=limit,
    )
    return [_serialize(r) for r in records]


@router.post("")
async def create_incident(
    body: IncidentCreateRequest, state: GatewayState = Depends(get_state)
) -> dict:
    fields = body.model_dump()
    record = await state.incident_store.create(**fields)
    return _serialize(record)


@router.get("/{incident_id}")
async def get_incident(incident_id: str, state: GatewayState = Depends(get_state)) -> dict:
    record = await state.incident_store.get(incident_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Incident not found.")
    return _serialize(record)


@router.patch("/{incident_id}")
async def update_incident(
    incident_id: str, body: IncidentUpdateRequest, state: GatewayState = Depends(get_state)
) -> dict:
    try:
        record = await state.incident_store.update(incident_id, **body.model_dump())
    except IncidentStateConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if record is None:
        raise HTTPException(status_code=404, detail="Incident not found.")
    return _serialize(record)


@router.post("/{incident_id}/events")
async def append_incident_event(
    incident_id: str, body: IncidentEventCreateRequest, state: GatewayState = Depends(get_state)
) -> dict:
    await state.incident_store.append_event(incident_id, body.event_type, body.payload)
    return {"status": "ok"}


@router.get("/{incident_id}/events")
async def list_incident_events(
    incident_id: str,
    limit: int = Query(default=200, ge=1, le=1000),
    state: GatewayState = Depends(get_state),
) -> list[dict]:
    return [_serialize_event(e) for e in await state.incident_store.events(incident_id, limit=limit)]


@metrics_router.post("")
async def add_metric_samples(
    body: MetricSampleBatch, state: GatewayState = Depends(get_state)
) -> dict:
    await state.incident_store.add_samples(body.samples)
    return {"status": "ok", "count": len(body.samples)}


@metrics_router.get("/baseline")
async def metric_baseline(
    server_id: str = Query(...),
    metric: str = Query(...),
    window_hours: int = Query(default=24, ge=1, le=24 * 30),
    state: GatewayState = Depends(get_state),
) -> dict:
    since = dt.datetime.now(dt.UTC) - dt.timedelta(hours=window_hours)
    baseline = await state.incident_store.baseline(server_id, metric, since=since)
    return baseline.model_dump()


@metrics_router.get("/trend")
async def metric_trend(
    server_id: str = Query(...),
    metric: str = Query(...),
    window_hours: int = Query(default=168, ge=1, le=24 * 90),
    state: GatewayState = Depends(get_state),
) -> dict:
    since = dt.datetime.now(dt.UTC) - dt.timedelta(hours=window_hours)
    return (await state.incident_store.trend(server_id, metric, since=since)).model_dump()


@metrics_router.post("/prune")
async def prune_metric_samples(
    older_than_days: int = Query(default=14, ge=1, le=365),
    state: GatewayState = Depends(get_state),
) -> dict:
    before = dt.datetime.now(dt.UTC) - dt.timedelta(days=older_than_days)
    return {"status": "ok", "deleted": await state.incident_store.prune_samples(before=before)}
