"""Numi's own scheduled jobs, for the dashboard's Jobs page: what is
scheduled, whether it is on, and how each run went.

These are Numi's jobs (the daily report, the weekly review, ...), not jobs
inside the monitored databases.

**Adding a new job** takes two steps:
1. Declare it in `declared_jobs` below (name, schedule, on or off, how to
   switch it on). The Agent re-declares the whole list every few minutes.
2. Wrap each run in `async with recorder.run("<job_id>") as run:`,
   optionally setting `run.detail` (one line) and `run.status`.
The dashboard picks it up with no other change.

Recording never changes what a job does: if the Gateway can't be reached,
the job runs anyway and the miss is logged.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

from numi.common.config import Settings
from numi.common.models.jobs import JobDeclaration, JobDeclarations
from numi.common.observability import get_logger

logger = get_logger(__name__)

DECLARE_EVERY_SECONDS = 300
_FIRST_DECLARE_AFTER_SECONDS = 15
_DAY_NAMES = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}


@dataclass
class JobRun:
    """What a job says about its own run. Unchanged, it succeeded."""

    status: str = "succeeded"
    detail: str = ""


class JobRecorder:
    def __init__(self, tool_client, settings: Settings):
        self._tools = tool_client
        # Off on in-memory SQLite (tests): background writes there share one
        # connection with the test's own session, as for the audit sealer.
        self.enabled = ":memory:" not in settings.control_db_url

    @contextlib.asynccontextmanager
    async def run(self, job_id: str, target: str | None = None) -> AsyncIterator[JobRun]:
        run = JobRun()
        run_id = await self._tools.start_job_run(job_id, target) if self.enabled else None
        try:
            yield run
        except asyncio.CancelledError:
            raise  # stopped mid-run (shutdown): left "running", shown as interrupted later
        except Exception as exc:
            if run_id:
                detail = run.detail or f"{type(exc).__name__}: {exc}"
                await self._tools.finish_job_run(run_id, "failed", detail[:300])
            raise
        else:
            if run_id:
                await self._tools.finish_job_run(run_id, run.status, run.detail)

    async def declare(self, jobs: list[JobDeclaration]) -> None:
        if self.enabled:
            await self._tools.declare_jobs(JobDeclarations(service="agent", jobs=jobs))

    async def keep_declared(self, build: Callable[[], list[JobDeclaration]]) -> None:
        """Re-declare the jobs every few minutes, which also tells the
        dashboard the Agent is alive."""
        await asyncio.sleep(_FIRST_DECLARE_AFTER_SECONDS)
        while True:
            try:
                await self.declare(build())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — try again next round
                logger.warning("declare_jobs_failed", error_type=type(exc).__name__, error=str(exc))
            await asyncio.sleep(DECLARE_EVERY_SECONDS)


@contextlib.asynccontextmanager
async def unrecorded() -> AsyncIterator[JobRun]:
    """For a job run with no recorder (tests, or the monitor on its own)."""
    yield JobRun()


def declared_jobs(settings: Settings, monitor) -> list[JobDeclaration]:
    """Every job Numi schedules, on or off. Add new jobs here."""
    monitor_on = bool(getattr(monitor, "enabled", False))
    monitor_off_hint = "Set MONITOR_ENABLED=true in .env, then: docker compose up -d agent"
    report_hour = settings.daily_report_hour_utc
    review_hour = settings.maintenance_review_hour_utc
    weekly_day = settings.weekly_review_day.lower()[:3]
    weekly_channel = settings.incident_slack_channel or settings.daily_report_slack_channel
    servers = [
        {"server_id": s.server_id, "interval_seconds": s.interval_seconds}
        for s in getattr(monitor, "servers", []) or []
    ]
    return [
        JobDeclaration(
            job_id="daily_report",
            name="Daily health report",
            category="Reports",
            schedule=f"Daily at {report_hour:02d}:00 UTC",
            trigger={"cron": {"hour": report_hour, "minute": 0}},
            enabled=bool(settings.daily_report_slack_channel),
            how_to_enable="Set DAILY_REPORT_SLACK_CHANNEL in .env, then: docker compose up -d agent",
            details={"servers": settings.daily_report_servers or "every active server"},
        ),
        JobDeclaration(
            job_id="weekly_review",
            name="Weekly operational review",
            category="Reports",
            schedule=f"{_DAY_NAMES.get(weekly_day, weekly_day)}s at "
            f"{settings.weekly_review_hour_utc:02d}:00 UTC",
            trigger={
                "cron": {"day_of_week": weekly_day, "hour": settings.weekly_review_hour_utc, "minute": 0}
            },
            enabled=monitor_on and bool(weekly_channel),
            how_to_enable="Needs the monitor on (MONITOR_ENABLED=true) and INCIDENT_SLACK_CHANNEL "
            "or DAILY_REPORT_SLACK_CHANNEL set",
        ),
        JobDeclaration(
            job_id="alert_investigation",
            name="Alert-triggered investigation",
            category="Reports",
            schedule="When an external monitoring alert arrives",
            trigger={"event": "alert"},
            enabled=bool(settings.alert_webhook_slack_channel),
            how_to_enable="Set ALERT_WEBHOOK_SECRET (channels) and ALERT_WEBHOOK_SLACK_CHANNEL (agent)",
        ),
        JobDeclaration(
            job_id="monitor_probes",
            name="Monitor probes",
            category="Monitoring",
            schedule=f"Every {settings.monitor_interval_seconds} s per server",
            trigger={"interval_seconds": settings.monitor_interval_seconds},
            enabled=monitor_on,
            how_to_enable=monitor_off_hint,
            details={"servers": servers},
        ),
        JobDeclaration(
            job_id="watchlist_refresh",
            name="Watch-list refresh",
            category="Monitoring",
            schedule=f"Every {settings.monitor_refresh_seconds} s",
            trigger={"interval_seconds": settings.monitor_refresh_seconds},
            enabled=monitor_on,
            how_to_enable=monitor_off_hint,
        ),
        JobDeclaration(
            job_id="maintenance_review",
            name="Maintenance review",
            category="Maintenance",
            schedule=f"Daily at {review_hour:02d}:00 UTC per server, and when the Agent starts",
            trigger={"cron": {"hour": review_hour, "minute": 0}},
            enabled=monitor_on,
            how_to_enable=monitor_off_hint,
        ),
        JobDeclaration(
            job_id="metrics_housekeeping",
            name="Metric clean-up",
            category="Housekeeping",
            schedule="Daily: removes probe samples older than 14 days",
            trigger={"interval_seconds": 24 * 3600},
            enabled=monitor_on,
            how_to_enable=monitor_off_hint,
        ),
    ]
