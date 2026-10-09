"""The operational dashboard's reads (§10).

GET routes only, for the dashboard service only (its own token audience,
which every other Gateway route refuses): what Numi is monitoring,
investigating, executing, waiting on approval for and escalating; metric
series; incident history; servers and storage; approvals; the audit trail
(filtered, paged, exported, drilled into, and checked for tampering);
search; the policies in force; and Numi's report card for its unattended
work. Nothing here writes; approving stays in Slack/Teams, where the
approver is verified.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from numi.gateway.api.deps import get_session, get_state, require_dashboard_service_token
from numi.gateway.api.state import GatewayState
from numi.gateway.domain import (
    dashboard_audit,
    dashboard_investigations,
    dashboard_pages,
    dashboard_report,
    jobs,
)
from numi.gateway.domain.audit_chain import verify_chain
from numi.gateway.domain.dashboard import build_incident_detail, build_overview

router = APIRouter(
    prefix="/v1/dashboard",
    tags=["dashboard"],
    dependencies=[Depends(require_dashboard_service_token)],
)

Environment = Literal["development", "uat", "production"]
Risk = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
Outcome = Literal["executed", "failed", "refused", "requested", "approved", "rejected", "verified"]
Metric = Literal[
    "connections",
    "connection_pct",
    "blocked_sessions",
    "long_running_queries",
    "host_cpu_percent",
    "health_check_ms",
]
_INCIDENT_ID = re.compile(r"^inc_[0-9A-Za-z]{10,40}$")
_AUDIT_ID = re.compile(r"^aud_[0-9A-Za-z]{10,40}$")
_INVESTIGATION_ID = re.compile(r"^inv_[0-9A-Za-z]{10,40}$")
_INTEGRITY_CACHE_SECONDS = 30.0
_integrity: dict[str, tuple[float, dict]] = {}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _hours(hours: int) -> int:
    if hours not in dashboard_pages.RANGES_HOURS:
        raise HTTPException(status_code=422, detail=f"hours must be one of {dashboard_pages.RANGES_HOURS}")
    return hours


@router.get("/overview")
async def overview(
    environment: Environment | None = None,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await build_overview(state, session, now=_now(), environment=environment)


@router.get("/metrics")
async def metrics(
    metric: Metric,
    hours: int = 24,
    environment: Environment | None = None,
    server_id: str | None = Query(default=None, max_length=128),
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await dashboard_pages.metric_series(
        state,
        session,
        metric=metric,
        hours=_hours(hours),
        now=_now(),
        environment=environment,
        server_id=server_id,
    )


@router.get("/incident-timeline")
async def incident_timeline(
    hours: int = 24,
    environment: Environment | None = None,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await dashboard_pages.incident_timeline(
        state, session, hours=_hours(hours), now=_now(), environment=environment
    )


@router.get("/incidents")
async def incidents(
    status: Literal["open", "closed", "all"] = "all",
    priority: Literal["P1", "P2", "P3", "P4"] | None = None,
    kind: str | None = Query(default=None, max_length=64, pattern=r"^[A-Z_]+$"),
    server_id: str | None = Query(default=None, max_length=128),
    environment: Environment | None = None,
    q: str | None = Query(default=None, max_length=200),
    hours: int = 336,
    page: int = Query(default=1, ge=1, le=10_000),
    page_size: int = Query(default=50, ge=1, le=200),
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await dashboard_pages.incident_list(
        state,
        session,
        now=_now(),
        status=status,
        priority=priority,
        kind=kind,
        server_id=server_id,
        environment=environment,
        q=q,
        hours=_hours(hours),
        page=page,
        page_size=page_size,
    )


@router.get("/incidents/{incident_id}")
async def incident_detail(
    incident_id: str,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not _INCIDENT_ID.match(incident_id):
        raise HTTPException(status_code=404, detail="No such incident.")
    detail = await build_incident_detail(state, session, incident_id, now=_now())
    if detail is None:
        raise HTTPException(status_code=404, detail="No such incident.")
    return detail


@router.get("/servers")
async def servers(
    environment: Environment | None = None,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    now = _now()
    overview = await build_overview(state, session, now=now, environment=environment)
    return {
        "servers": overview["servers"],
        "unmonitored_servers": overview["unmonitored_servers"],
        "storage": await dashboard_pages.storage(state, session, now=now, environment=environment),
    }


@router.get("/approvals")
async def approvals(
    environment: Environment | None = None,
    hours: int = 168,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await dashboard_pages.approvals(
        state, session, now=_now(), environment=environment, hours=_hours(hours)
    )


def _filters(
    q: str | None = Query(default=None, max_length=200),
    user: str | None = Query(default=None, max_length=128),
    environment: Environment | None = None,
    risk: Risk | None = None,
    channel: str | None = Query(default=None, max_length=32, pattern=r"^[a-z_]+$"),
    outcome: Outcome | None = None,
    include_reads: bool = False,
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
) -> dashboard_audit.AuditFilters:
    return dashboard_audit.AuditFilters(
        q=q,
        user=user,
        environment=environment,
        risk=risk,
        channel=channel,
        outcome=outcome,
        include_reads=include_reads,
        since=since,
        until=until,
    )


@router.get("/audit")
async def audit(
    filters: dashboard_audit.AuditFilters = Depends(_filters),
    page: int = Query(default=1, ge=1, le=100_000),
    page_size: int = Query(default=50, ge=1, le=200),
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await dashboard_audit.audit_page(state, session, filters, page=page, page_size=page_size)


@router.get("/audit/facets")
async def audit_facets(
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await dashboard_audit.audit_facets(state, session, now=_now())


@router.get("/audit/export.csv")
async def audit_export(
    filters: dashboard_audit.AuditFilters = Depends(_filters),
    state: GatewayState = Depends(get_state),
) -> StreamingResponse:
    stamp = _now().strftime("%Y%m%d-%H%M%S")
    return StreamingResponse(
        dashboard_audit.audit_csv(state, state.db.session_factory, filters),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="numi-audit-{stamp}.csv"'},
    )


@router.get("/audit/integrity")
async def audit_integrity(state: GatewayState = Depends(get_state)) -> dict:
    cached = _integrity.get("result")
    if cached and time.monotonic() - cached[0] < _INTEGRITY_CACHE_SECONDS:
        return cached[1]
    result = await verify_chain(state.db.session_factory)
    _integrity["result"] = (time.monotonic(), result)
    return result


@router.get("/audit/{audit_event_id}")
async def audit_detail(
    audit_event_id: str,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not _AUDIT_ID.match(audit_event_id):
        raise HTTPException(status_code=404, detail="No such audit event.")
    detail = await dashboard_audit.audit_detail(state, session, audit_event_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="No such audit event.")
    return detail


@router.get("/search")
async def search(
    q: str = Query(min_length=1, max_length=100),
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await dashboard_pages.search(state, session, q=q, now=_now())


@router.get("/policies")
async def policies(state: GatewayState = Depends(get_state)) -> dict:
    return dashboard_pages.policies(state)


@router.get("/incident-spans")
async def incident_spans(
    hours: int = 24,
    environment: Environment | None = None,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await dashboard_pages.incident_spans(
        state, session, hours=_hours(hours), now=_now(), environment=environment
    )


@router.get("/investigations")
async def investigations(
    hours: int = 168,
    source: Literal["chat", "monitor", "alert", "daily digest"] | None = None,
    status: Literal["running", "concluded"] | None = None,
    environment: Environment | None = None,
    q: str | None = Query(default=None, max_length=200),
    page: int = Query(default=1, ge=1, le=10000),
    page_size: int = Query(default=50, ge=1, le=200),
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if hours not in (24, 168, 720):
        raise HTTPException(status_code=422, detail="hours must be 24, 168 or 720")
    return await dashboard_investigations.investigation_list(
        state,
        session,
        now=_now(),
        hours=hours,
        source=source,
        status=status,
        environment=environment,
        q=q,
        page=page,
        page_size=page_size,
    )


@router.get("/investigations/{investigation_id}")
async def investigation(
    investigation_id: str,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not _INVESTIGATION_ID.match(investigation_id):
        raise HTTPException(status_code=404, detail="No such investigation.")
    detail = await dashboard_investigations.investigation_detail(state, session, investigation_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="No such investigation.")
    return detail


@router.get("/jobs")
async def jobs_overview(
    hours: int = 24,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if hours not in (24, 168):
        raise HTTPException(status_code=422, detail="hours must be 24 or 168")
    return await jobs.jobs_overview(state, session, now=_now(), hours=hours)


@router.get("/jobs/{job_id}/runs")
async def job_runs(
    # A Numi job's id, or a maintenance schedule's (msch_...).
    job_id: str = Path(pattern=r"^(?:[a-z][a-z0-9_]{0,63}|msch_[0-9A-Za-z]{10,40})$"),
    limit: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return {"job_id": job_id, "runs": await jobs.job_runs(session, job_id, now=_now(), limit=limit)}


@router.get("/report-card")
async def report_card(
    days: int = 30,
    environment: Environment | None = None,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if days not in dashboard_report.REPORT_DAYS:
        raise HTTPException(status_code=422, detail=f"days must be one of {dashboard_report.REPORT_DAYS}")
    return await dashboard_report.report_card(
        state, session, now=_now(), days=days, environment=environment
    )
