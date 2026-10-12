"""Numi's scheduled jobs, for the dashboard's Jobs page.

Two kinds:
- **Recorded**: the Agent declares each job (name, schedule, on or off, how
  to switch it on) and records every run's start and finish: daily report,
  weekly review, maintenance reviews, metric clean-up, watch-list refresh,
  alert investigations.
- **Seen by the Gateway itself**, from records it already keeps, so nothing
  is logged twice: monitor probes (metric samples and failed probes in the
  audit log), catalog refresh (each server's discovery time) and audit
  sealing (the chain head).
- **Scheduled by a DBA** in chat: maintenance schedules (one row each, from
  gateway.domain.maintenance_schedules); each run is recorded like a
  recorded job's, under the schedule's id.

The Agent re-declares its jobs every few minutes, so the declarations'
age also says whether the Agent is alive.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Any

from sqlalchemy import delete, func, select

from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.jobs import JobDeclarations, JobRunFinish, JobRunStart
from numi.gateway.domain.dashboard import _aware, _iso
from numi.gateway.domain.maintenance_schedules import job_rows as schedule_job_rows
from numi.gateway.infrastructure.db.models import (
    AuditChainHeadRecord,
    AuditEventRecord,
    JobRunRecord,
    JobScheduleRecord,
    MaintenanceScheduleRecord,
    MetricSampleRecord,
)

RUN_RETENTION = dt.timedelta(days=30)
# The Agent re-declares every 5 minutes; three missed rounds means it's down.
AGENT_STALE_AFTER = dt.timedelta(minutes=15)
# A run still "running" after this was cut short (the Agent restarted).
INTERRUPTED_AFTER = dt.timedelta(hours=6)
# Jobs that run more often than this are left off the run timeline (a dense
# band says nothing); their table row still shows the last run.
TIMELINE_MIN_INTERVAL = dt.timedelta(minutes=30)
_DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_LIST_RUNS = 50


# --- writes (from the Agent) ---------------------------------------------------------------


async def declare(session, declarations: JobDeclarations, now: dt.datetime) -> int:
    """Upsert the service's jobs; remove the ones it no longer declares."""
    existing = {
        r.job_id: r
        for r in (
            await session.execute(
                select(JobScheduleRecord).where(JobScheduleRecord.service == declarations.service)
            )
        ).scalars()
    }
    declared = set()
    for job in declarations.jobs:
        declared.add(job.job_id)
        record = existing.get(job.job_id) or await session.get(JobScheduleRecord, job.job_id)
        if record is None:
            record = JobScheduleRecord(job_id=job.job_id)
            session.add(record)
        record.name = job.name
        record.category = job.category
        record.schedule = job.schedule
        record.trigger = dict(job.trigger)
        record.enabled = job.enabled
        record.how_to_enable = job.how_to_enable
        record.details = dict(job.details)
        record.service = declarations.service
        record.updated_at = now
    for job_id, record in existing.items():
        if job_id not in declared:
            await session.delete(record)
    await session.commit()
    return len(declared)


async def start_run(session, job_id: str, start: JobRunStart, now: dt.datetime) -> str:
    record = JobRunRecord(
        job_id=job_id, target=start.target, started_at=start.started_at or now, status="running"
    )
    session.add(record)
    await session.commit()
    return record.run_id


async def finish_run(session, run_id: str, finish: JobRunFinish, now: dt.datetime) -> bool:
    record = await session.get(JobRunRecord, run_id)
    if record is None:
        return False
    finished = finish.finished_at or now
    record.status = finish.status
    record.detail = finish.detail[:2000]
    record.finished_at = finished
    record.duration_ms = max(0, int((_aware(finished) - _aware(record.started_at)).total_seconds() * 1000))
    await session.execute(
        delete(JobRunRecord)
        .where(JobRunRecord.job_id == record.job_id, JobRunRecord.started_at < now - RUN_RETENTION)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return True


async def last_succeeded(session, job_id: str, target: str | None = None) -> dt.datetime | None:
    """When `job_id` (for `target`, if given) last finished successfully."""
    query = select(func.max(JobRunRecord.finished_at)).where(
        JobRunRecord.job_id == job_id, JobRunRecord.status == "succeeded"
    )
    if target is not None:
        query = query.where(JobRunRecord.target == target)
    return _aware((await session.execute(query)).scalar())


# --- schedule arithmetic ---------------------------------------------------------------------


def next_cron(cron: dict[str, Any], now: dt.datetime) -> dt.datetime | None:
    """Next UTC occurrence of {"hour", "minute", optional "day_of_week"}."""
    try:
        hour, minute = int(cron.get("hour", 0)), int(cron.get("minute", 0))
    except (TypeError, ValueError):
        return None
    day = cron.get("day_of_week")
    weekday = _DAYS.get(str(day)[:3].lower()) if day else None
    if day and weekday is None:
        return None
    first = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    for add in range(8):
        candidate = first + dt.timedelta(days=add)
        if candidate > now and (weekday is None or candidate.weekday() == weekday):
            return candidate
    return None


def interval_of(trigger: dict[str, Any]) -> dt.timedelta | None:
    seconds = trigger.get("interval_seconds")
    return dt.timedelta(seconds=int(seconds)) if isinstance(seconds, int | float) and seconds > 0 else None


# --- reads (the dashboard) ---------------------------------------------------------------------


def _run_item(r: JobRunRecord, now: dt.datetime) -> dict[str, Any]:
    status = r.status
    if status == "running" and now - _aware(r.started_at) > INTERRUPTED_AFTER:
        status = "interrupted"
    return {
        "run_id": r.run_id,
        "job_id": r.job_id,
        "target": r.target,
        "started_at": _iso(r.started_at),
        "finished_at": _iso(r.finished_at),
        "status": status,
        "detail": r.detail,
        "duration_ms": r.duration_ms,
    }


async def jobs_overview(state, session, *, now: dt.datetime, hours: int = 24) -> dict[str, Any]:
    schedules = list((await session.execute(select(JobScheduleRecord))).scalars())
    since = now - dt.timedelta(hours=max(hours, 24))
    runs = list(
        (
            await session.execute(
                select(JobRunRecord)
                .where(JobRunRecord.started_at >= since)
                .order_by(JobRunRecord.started_at.desc())
                .limit(5000)
            )
        ).scalars()
    )
    by_job: dict[str, list[JobRunRecord]] = defaultdict(list)
    for r in runs:
        by_job[r.job_id].append(r)
    # Each job's latest run, even when it's older than the window.
    latest: dict[str, JobRunRecord] = {}
    for job_id in {s.job_id for s in schedules} - set(by_job):
        found = (
            await session.execute(
                select(JobRunRecord)
                .where(JobRunRecord.job_id == job_id)
                .order_by(JobRunRecord.started_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if found is not None:
            latest[job_id] = found

    day_ago = now - dt.timedelta(hours=24)
    jobs: list[dict[str, Any]] = []
    for s in sorted(schedules, key=lambda s: (s.category, s.name)):
        if s.job_id == "monitor_probes" and s.enabled:
            continue  # shown as one row per server below
        job_runs = by_job.get(s.job_id, [])
        last = job_runs[0] if job_runs else latest.get(s.job_id)
        last_item = _run_item(last, now) if last is not None else None
        trigger = s.trigger or {}
        next_at = None
        if s.enabled and "cron" in trigger:
            next_at = next_cron(trigger["cron"], now)
        elif s.enabled and interval_of(trigger) and last is not None:
            next_at = _aware(last.started_at) + interval_of(trigger)
        if not s.enabled:
            status = "off"
        elif last_item is None:
            status = "never_run" if "event" not in trigger else "waiting"
        else:
            status = last_item["status"]
        recent = [r for r in job_runs if _aware(r.started_at) >= day_ago]
        jobs.append(
            {
                "job_id": s.job_id,
                "name": s.name,
                "category": s.category,
                "schedule": s.schedule,
                "trigger": trigger,
                "enabled": s.enabled,
                "how_to_enable": s.how_to_enable,
                "details": s.details or {},
                "source": "recorded",
                "status": status,
                "last_run": last_item,
                "next_run_at": _iso(next_at),
                "runs_24h": len(recent),
                "failures_24h": sum(1 for r in recent if r.status == "failed"),
            }
        )

    agent_seen = max((_aware(s.updated_at) for s in schedules if s.service == "agent"), default=None)
    probes = next((s for s in schedules if s.job_id == "monitor_probes"), None)
    jobs.extend(await _probe_jobs(session, probes, now))
    jobs.append(await _catalog_job(state, now))
    jobs.append(await _sealing_job(state, session, now))
    scheduled = await _schedule_jobs(session, by_job, now)
    jobs.extend(scheduled)

    window_start = now - dt.timedelta(hours=hours)
    frequent = {
        s.job_id
        for s in schedules
        if (interval_of(s.trigger or {}) or TIMELINE_MIN_INTERVAL) < TIMELINE_MIN_INTERVAL
    }
    names = {s.job_id: s.name for s in schedules}
    names.update({row["job_id"]: row["name"] for row in scheduled})
    timeline = [
        {**_run_item(r, now), "name": names.get(r.job_id, r.job_id)}
        for r in runs
        if r.job_id not in frequent and _aware(r.started_at) >= window_start
    ][:1000]
    return {
        "generated_at": _iso(now),
        "hours": hours,
        "start": _iso(window_start),
        "end": _iso(now),
        "agent": {
            "last_seen_at": _iso(agent_seen),
            "stale": agent_seen is None or now - agent_seen > AGENT_STALE_AFTER,
        },
        "jobs": jobs,
        "timeline": timeline,
    }


async def job_runs(
    session, job_id: str, *, now: dt.datetime, limit: int = _LIST_RUNS
) -> list[dict[str, Any]]:
    records = (
        await session.execute(
            select(JobRunRecord)
            .where(JobRunRecord.job_id == job_id)
            .order_by(JobRunRecord.started_at.desc())
            .limit(limit)
        )
    ).scalars()
    return [_run_item(r, now) for r in records]


async def _probe_jobs(session, probes: JobScheduleRecord | None, now: dt.datetime) -> list[dict[str, Any]]:
    """One row per watched server, from the samples a successful probe
    writes and the failed probes in the audit log."""
    if probes is None or not probes.enabled:
        return []
    servers = [s for s in (probes.details or {}).get("servers") or [] if isinstance(s, dict)]
    day_ago = now - dt.timedelta(hours=24)
    hour_ago = now - dt.timedelta(hours=1)
    ok_rows = dict(
        (
            await session.execute(
                select(MetricSampleRecord.server_id, func.count())
                .where(MetricSampleRecord.metric == "connections", MetricSampleRecord.ts >= day_ago)
                .group_by(MetricSampleRecord.server_id)
            )
        ).all()
    )
    last_rows = dict(
        (
            await session.execute(
                select(MetricSampleRecord.server_id, func.max(MetricSampleRecord.ts))
                .where(MetricSampleRecord.metric == "connections")
                .group_by(MetricSampleRecord.server_id)
            )
        ).all()
    )
    failures: dict[str, list[dt.datetime]] = defaultdict(list)
    for target, created in (
        await session.execute(
            select(AuditEventRecord.target, AuditEventRecord.created_at).where(
                AuditEventRecord.created_at >= day_ago,
                AuditEventRecord.channel == AUTONOMOUS_CHANNEL,
                AuditEventRecord.tool_id == "database.get_health",
                AuditEventRecord.event_type.in_(("TOOL_CALL_FAILED", "TOOL_CALL_DENIED")),
            )
        )
    ).all():
        failures[str((target or {}).get("instance") or "")].append(_aware(created))
    rows = []
    for s in servers:
        server_id = str(s.get("server_id") or "")
        interval = int(s.get("interval_seconds") or 120)
        last = _aware(last_rows.get(server_id))
        failed = failures.get(server_id, [])
        if last is None or now - last > dt.timedelta(seconds=interval * 3):
            status = "late"
        elif any(t >= hour_ago for t in failed) and (not last or max(failed) > last):
            status = "failed"
        else:
            status = "succeeded"
        rows.append(
            {
                "job_id": f"monitor_probes:{server_id}",
                "name": "Monitor probes",
                "category": probes.category,
                "schedule": f"Every {interval} s",
                "trigger": {"interval_seconds": interval},
                "enabled": True,
                "how_to_enable": "",
                "details": {"server_id": server_id},
                "source": "derived",
                "target": server_id,
                "status": status,
                "last_run": {"started_at": _iso(last), "status": "succeeded"} if last else None,
                "next_run_at": _iso(last + dt.timedelta(seconds=interval)) if last else None,
                "runs_24h": int(ok_rows.get(server_id, 0)) + len(failed),
                "failures_24h": len(failed),
            }
        )
    return rows


async def _schedule_jobs(session, by_job: dict[str, list[JobRunRecord]], now: dt.datetime) -> list[dict]:
    """One row per maintenance schedule (open, or closed in the last week).
    Read only: the status shown is worked out, never written back."""
    records = list((await session.execute(select(MaintenanceScheduleRecord))).scalars())
    last_runs: dict[str, JobRunRecord] = {}
    for r in records:
        runs = by_job.get(r.schedule_id)
        if runs:
            last_runs[r.schedule_id] = runs[0]
        elif r.last_run_id:
            run = await session.get(JobRunRecord, r.last_run_id)
            if run is not None:
                last_runs[r.schedule_id] = run
    rows = schedule_job_rows(records, last_runs, now=now)
    day_ago = now - dt.timedelta(hours=24)
    for row in rows:
        recent = [r for r in by_job.get(row["job_id"], []) if _aware(r.started_at) >= day_ago]
        row["runs_24h"] = len(recent)
        row["failures_24h"] = sum(1 for r in recent if r.status == "failed")
        if row["last_run"] is not None:
            row["last_run"] = _run_item(last_runs[row["job_id"]], now)
            if row["status"] not in ("missed", "paused") and row["enabled"]:
                row["status"] = row["last_run"]["status"]
    return rows


async def _catalog_job(state, now: dt.datetime) -> dict[str, Any]:
    minutes = state.settings.discovery_refresh_minutes
    servers = []
    for entry in state.server_registry.all():
        catalog = await state.catalog_store.get(entry.id)
        if catalog is None or catalog.discovered_at is None:
            continue
        servers.append(
            {
                "server_id": entry.id,
                "discovered_at": _iso(catalog.discovered_at),
                "databases": len(catalog.databases),
                "warnings": list(catalog.warnings or [])[:5],
            }
        )
    servers.sort(key=lambda s: s["discovered_at"] or "", reverse=True)
    last = servers[0]["discovered_at"] if servers else None
    return {
        "job_id": "catalog_refresh",
        "name": "Catalog refresh",
        "category": "Housekeeping",
        "schedule": f"On use, when a server's catalog is older than {minutes} min"
        + (", and at Gateway start" if state.settings.discovery_on_startup else ""),
        "trigger": {"event": "use"},
        "enabled": True,
        "how_to_enable": "",
        "details": {"servers": servers},
        "source": "derived",
        # A discovery warning (one database it couldn't read) isn't a failed refresh.
        "status": "succeeded" if last else "never_run",
        "last_run": {"started_at": last, "status": "succeeded"} if last else None,
        "next_run_at": None,
        "runs_24h": sum(
            1
            for s in servers
            if s["discovered_at"]
            and dt.datetime.fromisoformat(s["discovered_at"]) >= now - dt.timedelta(hours=24)
        ),
        "failures_24h": 0,
    }


async def _sealing_job(state, session, now: dt.datetime) -> dict[str, Any]:
    interval = state.settings.audit_seal_interval_seconds
    head = (
        await session.execute(select(AuditChainHeadRecord).where(AuditChainHeadRecord.id == 1))
    ).scalar_one_or_none()
    waiting = (await session.execute(select(func.count()).where(AuditEventRecord.seq.is_(None)))).scalar_one()
    oldest = (
        await session.execute(
            select(func.min(AuditEventRecord.created_at)).where(AuditEventRecord.seq.is_(None))
        )
    ).scalar_one()
    lagging = oldest is not None and now - _aware(oldest) > dt.timedelta(minutes=2)
    last = _aware(head.updated_at) if head is not None else None
    return {
        "job_id": "audit_sealing",
        "name": "Audit trail sealing",
        "category": "Housekeeping",
        "schedule": f"Every {interval} s" if interval else "Off",
        "trigger": {"interval_seconds": interval} if interval else {},
        "enabled": bool(interval),
        "how_to_enable": "Set AUDIT_SEAL_INTERVAL_SECONDS above 0 (Gateway)",
        "details": {"sealed": head.seq if head else 0, "waiting": int(waiting)},
        "source": "derived",
        "status": "off" if not interval else ("late" if lagging else "succeeded"),
        "last_run": {"started_at": _iso(last), "status": "succeeded"} if last else None,
        "next_run_at": None,
        "runs_24h": None,
        "failures_24h": 0,
    }
