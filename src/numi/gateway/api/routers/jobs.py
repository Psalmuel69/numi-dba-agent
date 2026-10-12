"""The Agent's scheduled jobs and their runs, for the dashboard's Jobs page.

  PUT   /v1/jobs                 — the Agent declares its whole set of jobs
  POST  /v1/jobs/{job_id}/runs   — a run started; returns its run id
  PATCH /v1/jobs/runs/{run_id}   — that run finished (status, one-line outcome)
  GET   /v1/jobs/{job_id}/runs/last?target=  — when it last succeeded

Agent token only. These are records about Numi's own housekeeping; nothing
here can change what Numi may do.
"""

from __future__ import annotations

import datetime as dt
import re

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession

from numi.common.models.jobs import JobDeclarations, JobRunFinish, JobRunStart
from numi.gateway.api.deps import get_session, require_agent_service_token
from numi.gateway.domain import jobs

router = APIRouter(prefix="/v1/jobs", tags=["jobs"], dependencies=[Depends(require_agent_service_token)])

JOB_ID = r"^[a-z][a-z0-9_]{0,63}$"
RUN_ID = r"^run_[0-9A-Za-z]{10,40}$"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@router.put("")
async def declare_jobs(body: JobDeclarations, session: AsyncSession = Depends(get_session)) -> dict:
    for job in body.jobs:
        if not _valid(job.job_id):
            raise HTTPException(status_code=422, detail=f"Invalid job id: {job.job_id!r}")
    return {"status": "ok", "count": await jobs.declare(session, body, _now())}


@router.post("/{job_id}/runs")
async def start_run(
    body: JobRunStart,
    job_id: str = Path(pattern=JOB_ID),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return {"run_id": await jobs.start_run(session, job_id, body, _now())}


@router.patch("/runs/{run_id}")
async def finish_run(
    body: JobRunFinish,
    run_id: str = Path(pattern=RUN_ID),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not await jobs.finish_run(session, run_id, body, _now()):
        raise HTTPException(status_code=404, detail="No such run.")
    return {"status": "ok"}


@router.get("/{job_id}/runs/last")
async def last_succeeded(
    job_id: str = Path(pattern=JOB_ID),
    target: str | None = Query(default=None, max_length=200),
    session: AsyncSession = Depends(get_session),
) -> dict:
    finished = await jobs.last_succeeded(session, job_id, target)
    return {"finished_at": finished.isoformat() if finished else None}


def _valid(job_id: str) -> bool:
    return re.match(JOB_ID, job_id) is not None
