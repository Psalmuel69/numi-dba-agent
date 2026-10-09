"""Maintenance schedules (see gateway.domain.maintenance_schedules).

  POST /v1/maintenance-schedules                 a DBA's request, from chat
  GET  /v1/maintenance-schedules                 list (status, server_id)
  GET  /v1/maintenance-schedules/due             runs open now, not started
  GET  /v1/maintenance-schedules/{id}
  POST /v1/maintenance-schedules/{id}/decision   approve | reject | pause | resume | cancel
  POST /v1/maintenance-schedules/{id}/runs       claim an open run (once)

Agent service token only. Whoever requests or decides is re-resolved from
their channel account, exactly as for a tool call or an approval; Numi's
own autonomous principal can do neither.
"""

from __future__ import annotations

import datetime as dt
import re

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from numi.common.models.failures import FailureCode
from numi.common.models.maintenance_schedule import (
    MaintenanceScheduleCreate,
    ScheduleDecision,
    ScheduleRunClaim,
)
from numi.gateway.api.deps import get_session, get_state, require_agent_service_token, resolve_identity
from numi.gateway.api.state import GatewayState
from numi.gateway.domain import maintenance_schedules as schedules
from numi.gateway.domain.autonomy import is_autonomous
from numi.gateway.infrastructure.db.models import MaintenanceScheduleRecord

router = APIRouter(
    prefix="/v1/maintenance-schedules",
    tags=["maintenance-schedules"],
    dependencies=[Depends(require_agent_service_token)],
)

_SCHEDULE_ID = re.compile(r"^msch_[0-9A-Za-z]{10,40}$")
_HTTP = {
    FailureCode.UNAUTHORIZED: 403,
    FailureCode.POLICY_DENIED: 403,
    FailureCode.INVALID_TARGET: 422,
    FailureCode.DATABASE_OFFLINE: 422,
    FailureCode.CHANGE_TICKET_REQUIRED: 422,
    FailureCode.INVALID_ARGUMENTS: 422,
}


def _now() -> dt.datetime:
    return schedules.utcnow()


def _refused(exc: schedules.ScheduleRefused) -> JSONResponse:
    return JSONResponse(
        status_code=_HTTP.get(exc.code, 422),
        content={"detail": exc.detail, "code": exc.code.value, "missing": exc.missing},
    )


async def _record(session: AsyncSession, schedule_id: str) -> MaintenanceScheduleRecord:
    if not _SCHEDULE_ID.match(schedule_id):
        raise HTTPException(status_code=404, detail="No such maintenance schedule.")
    record = await session.get(MaintenanceScheduleRecord, schedule_id)
    if record is None:
        raise HTTPException(status_code=404, detail="No such maintenance schedule.")
    return record


@router.post("")
async def create_schedule(
    body: MaintenanceScheduleCreate,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
):
    if is_autonomous(body.channel):
        raise HTTPException(status_code=403, detail="Maintenance is scheduled by a person, not by Numi.")
    identity = await resolve_identity(state, body.channel, body.channel_account_id)
    now = _now()
    try:
        record = await schedules.create(state, session, identity, body, now=now)
    except schedules.ScheduleRefused as exc:
        await session.rollback()
        return _refused(exc)
    await session.commit()
    return schedules.view(record, now=now)


@router.get("")
async def list_schedules(
    status: list[str] | None = Query(default=None),
    server_id: str | None = Query(default=None, max_length=200),
    session: AsyncSession = Depends(get_session),
) -> dict:
    now = _now()
    records = await schedules.list_records(session, now=now, statuses=status, server_id=server_id)
    await session.commit()
    return {"items": [schedules.view(r, now=now) for r in records]}


@router.get("/due")
async def due_runs(session: AsyncSession = Depends(get_session)) -> dict:
    now = _now()
    found = await schedules.due(session, now=now)
    await session.commit()
    return {
        "items": [
            {
                "schedule": schedules.view(record, now=now),
                "occurrence_start": start.isoformat(),
                "occurrence_end": (start + dt.timedelta(minutes=record.run_minutes)).isoformat(),
            }
            for record, start in found
        ]
    }


@router.get("/{schedule_id}")
async def get_schedule(schedule_id: str, session: AsyncSession = Depends(get_session)) -> dict:
    record = await _record(session, schedule_id)
    now = _now()
    schedules.refresh_status(record, now)
    await session.commit()
    return schedules.view(record, now=now)


@router.post("/{schedule_id}/decision")
async def decide_schedule(
    schedule_id: str,
    body: ScheduleDecision,
    state: GatewayState = Depends(get_state),
    session: AsyncSession = Depends(get_session),
):
    if is_autonomous(body.channel):
        raise HTTPException(status_code=403, detail="Schedules are decided by a person, not by Numi.")
    identity = await resolve_identity(state, body.channel, body.channel_account_id)
    record = await _record(session, schedule_id)
    now = _now()
    try:
        record = await schedules.decide(state, session, record, identity, body.decision, now=now)
    except schedules.ScheduleRefused as exc:
        await session.rollback()
        return _refused(exc)
    await session.commit()
    return schedules.view(record, now=now)


@router.post("/{schedule_id}/runs")
async def claim_run(schedule_id: str, body: ScheduleRunClaim, session: AsyncSession = Depends(get_session)):
    record = await _record(session, schedule_id)
    try:
        start = dt.datetime.fromisoformat(body.occurrence_start)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="occurrence_start is not a date and time.") from exc
    if start.tzinfo is None:
        start = start.replace(tzinfo=dt.UTC)
    try:
        run_id = await schedules.claim(session, record, start.astimezone(dt.UTC), now=_now())
    except schedules.ScheduleRefused as exc:
        await session.rollback()
        return JSONResponse(status_code=409, content={"detail": exc.detail})
    await session.commit()
    return {"run_id": run_id}
