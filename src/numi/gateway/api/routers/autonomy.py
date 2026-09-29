"""Autonomy status, metrics and action outcomes.

  GET  /v1/autonomy/status    — the policy in force (read-only view of
                                config/autonomy.yaml), per-server limits
                                and breakers, and the incident metrics
  POST /v1/autonomy/outcomes  — the Agent reports whether an unattended
                                action's verification succeeded; failures
                                count towards that server's breaker
  GET  /v1/autonomy/review     — the weekly operational review's data
                                (gateway.domain.review): open work,
                                recurring issues, outstanding approvals,
                                maintenance, success measures, per-playbook
                                signals

Nothing here can change the policy: there is no write path to the autonomy
config. An outcome can only ever make Numi *more* restricted (an
UNRESOLVED outcome counts towards opening the breaker), and only for an
action the Gateway itself recorded as autonomously executed.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.gateway.api.deps import get_session, get_state, require_agent_service_token
from numi.gateway.api.state import GatewayState
from numi.gateway.domain.audit import AuditLog
from numi.gateway.domain.autonomy import (
    AUTONOMOUS_ACTION_OUTCOME,
    AUTONOMOUS_EXECUTION,
    FAILED_OUTCOMES,
    OUTCOME_VERIFIED,
    autonomy_events,
)
from numi.gateway.domain.review import build_review

router = APIRouter(
    prefix="/v1/autonomy", tags=["autonomy"], dependencies=[Depends(require_agent_service_token)]
)


class OutcomeRequest(BaseModel):
    request_id: str
    server_id: str
    tool_id: str
    outcome: Literal["VERIFIED", "UNRESOLVED"]
    incident_id: str | None = None


@router.post("/outcomes")
async def record_outcome(
    body: OutcomeRequest,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if state.autonomy is None:
        raise HTTPException(status_code=404, detail="Autonomous operation is not configured.")
    since = dt.datetime.now(dt.UTC) - dt.timedelta(days=1)
    executions = await autonomy_events(
        session, AUTONOMOUS_EXECUTION, since=since, server_id=body.server_id
    )
    if not any((e.correlation_ids or {}).get("request_id") == body.request_id for e in executions):
        raise HTTPException(
            status_code=404, detail="No autonomous execution recorded for that request."
        )
    await AuditLog(session).record(
        event_type=AUTONOMOUS_ACTION_OUTCOME,
        correlation_ids={
            "request_id": body.request_id,
            "server_id": body.server_id,
            "incident_id": body.incident_id or "",
        },
        actor_subject_id=state.autonomy.principal_subject_id,
        channel=AUTONOMOUS_CHANNEL,
        tool_id=body.tool_id,
        execution_result=body.outcome,
    )
    await session.commit()
    return {"status": "ok"}


@router.get("/status")
async def autonomy_status(
    window_days: int = Query(default=7, ge=1, le=90),
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    config = state.autonomy
    if config is None:
        return {"configured": False}
    now = dt.datetime.now(dt.UTC)
    breaker_since = now - dt.timedelta(minutes=config.breaker_open_minutes)
    hour_ago = now - dt.timedelta(hours=1)
    window_start = now - dt.timedelta(days=window_days)
    earliest = min(breaker_since, hour_ago, window_start)

    executions = await autonomy_events(session, AUTONOMOUS_EXECUTION, since=earliest)
    outcomes = await autonomy_events(session, AUTONOMOUS_ACTION_OUTCOME, since=earliest)

    servers: dict[str, dict] = {}
    for server in state.server_registry.all():
        sid = server.id
        recent_failures = sum(
            1
            for o in outcomes
            if _server(o) == sid and _at(o) >= breaker_since and o.execution_result in FAILED_OUTCOMES
        )
        actions = sum(1 for e in executions if _server(e) == sid and _at(e) >= hour_ago)
        if recent_failures or actions:
            servers[sid] = {
                "actions_last_hour": actions,
                "recent_failures": recent_failures,
                "breaker_open": recent_failures >= config.breaker_failure_threshold,
            }

    return {
        "configured": True,
        "enabled": config.enabled,
        "max_level": config.max_level,
        "principal": {"subject_id": config.principal_subject_id, "role": config.principal_role.value},
        "levels": config.levels,
        "server_overrides": config.server_overrides,
        "limits": {
            "max_actions_per_server_per_hour": config.max_actions_per_server_per_hour,
            "breaker_failure_threshold": config.breaker_failure_threshold,
            "breaker_open_minutes": config.breaker_open_minutes,
            "kill_session_min_blocked_seconds": config.kill_session.min_blocked_seconds,
        },
        "servers": servers,
        "metrics": await _metrics(state, session, window_start, executions, outcomes),
    }


@router.get("/review")
async def autonomy_review(
    days: int = Query(default=7, ge=1, le=90),
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    now = dt.datetime.now(dt.UTC)
    since = now - dt.timedelta(days=days)
    executions = await autonomy_events(session, AUTONOMOUS_EXECUTION, since=since)
    outcomes = await autonomy_events(session, AUTONOMOUS_ACTION_OUTCOME, since=since)
    denials = [
        e
        for e in await autonomy_events(session, "TOOL_CALL_DENIED", since=since)
        if e.channel == AUTONOMOUS_CHANNEL
    ]
    review = await build_review(
        state,
        session,
        since=since,
        now=now,
        autonomous_executions=len(executions),
        autonomous_denials=denials,
    )
    return {**review, "metrics": await _metrics(state, session, since, executions, outcomes)}


async def _metrics(state, session, since, executions, outcomes) -> dict:
    """The design brief's success measures, over the window."""
    incidents = await state.incident_store.list_incidents(since=since, limit=5000)
    window_executions = [e for e in executions if _at(e) >= since]
    window_outcomes = Counter(o.execution_result for o in outcomes if _at(o) >= since)
    judged = sum(window_outcomes.values())
    resolve_minutes = [
        (i.resolved_at - i.detected_at).total_seconds() / 60
        for i in incidents
        if i.state == "RESOLVED" and i.resolved_at and i.detected_at
    ]
    approvals = await _incident_approval_decisions(session, since)
    denials = await _autonomous_denials(session, since)
    events = await state.incident_store.event_counts(since=since)
    states = Counter(i.state for i in incidents)
    return {
        "window_days": (dt.datetime.now(dt.UTC) - since).days,
        "incidents_detected": len(incidents),
        "incidents_by_kind": dict(Counter(i.kind for i in incidents)),
        "incidents_by_state": dict(states),
        "investigations_completed": sum(1 for i in incidents if i.diagnosis),
        "autonomous_actions": len(window_executions),
        "verified": window_outcomes.get(OUTCOME_VERIFIED, 0),
        "unverified_or_failed": judged - window_outcomes.get(OUTCOME_VERIFIED, 0),
        "verification_success_rate": (
            round(window_outcomes.get(OUTCOME_VERIFIED, 0) / judged, 3) if judged else None
        ),
        # Ever escalated in the window (most later recover or get fixed),
        # and how many are escalated right now.
        "escalations": events.get("ESCALATED", 0),
        "escalated_now": states.get("ESCALATED", 0),
        "human_approvals": approvals,
        "autonomy_denials": denials,
        "false_positives": sum(1 for i in incidents if i.false_positive),
        "mean_minutes_to_resolve": (
            round(sum(resolve_minutes) / len(resolve_minutes), 1) if resolve_minutes else None
        ),
    }


async def _incident_approval_decisions(session, since) -> dict:
    counts: Counter = Counter()
    for event_type in ("APPROVAL_APPROVED", "APPROVAL_REJECTED"):
        for event in await autonomy_events(session, event_type, since=since):
            if str((event.correlation_ids or {}).get("request_id", "")).startswith("inc_"):
                counts[event_type.removeprefix("APPROVAL_").lower()] += 1
    return dict(counts)


async def _autonomous_denials(session, since) -> dict:
    events = await autonomy_events(session, "TOOL_CALL_DENIED", since=since)
    return dict(Counter(e.error_code for e in events if e.channel == AUTONOMOUS_CHANNEL))


def _server(event) -> str:
    return str((event.correlation_ids or {}).get("server_id", ""))


def _at(event) -> dt.datetime:
    created = event.created_at
    return created if created.tzinfo else created.replace(tzinfo=dt.UTC)
