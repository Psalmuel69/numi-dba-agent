"""Numi's own scheduled jobs (agent.jobs): each run is recorded for the
dashboard's Jobs page, and recording never changes what a job does."""

from __future__ import annotations

import asyncio

import pytest

from numi.agent.jobs import JobRecorder, declared_jobs
from numi.agent.scheduled_report import run_recorded
from numi.common.config import Settings


class FakeJobsClient:
    def __init__(self, start_ok: bool = True):
        self.start_ok = start_ok
        self.started: list[tuple[str, str | None]] = []
        self.finished: list[tuple[str, str, str]] = []
        self.declared = []

    async def start_job_run(self, job_id, target=None):
        self.started.append((job_id, target))
        return f"run_{len(self.started)}" if self.start_ok else None

    async def finish_job_run(self, run_id, status, detail=""):
        self.finished.append((run_id, status, detail))

    async def declare_jobs(self, declarations):
        self.declared.append(declarations)
        return True


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, control_db_url="postgresql+asyncpg://x@y/z", **overrides)


@pytest.mark.asyncio
async def test_a_run_is_recorded_from_start_to_finish():
    client = FakeJobsClient()
    recorder = JobRecorder(client, _settings())
    async with recorder.run("maintenance_review", "postgres-dev-02") as run:
        run.detail = "6 database(s) reviewed; nothing due"
    assert client.started == [("maintenance_review", "postgres-dev-02")]
    assert client.finished == [("run_1", "succeeded", "6 database(s) reviewed; nothing due")]


@pytest.mark.asyncio
async def test_a_failing_job_is_recorded_as_failed_and_still_raises():
    client = FakeJobsClient()
    recorder = JobRecorder(client, _settings())
    with pytest.raises(RuntimeError):
        async with recorder.run("daily_report"):
            raise RuntimeError("registry down")
    assert client.finished == [("run_1", "failed", "RuntimeError: registry down")]

    async with recorder.run("weekly_review") as run:
        run.status, run.detail = "failed", "Couldn't build the review"
    assert client.finished[-1] == ("run_2", "failed", "Couldn't build the review")


@pytest.mark.asyncio
async def test_the_job_runs_even_when_its_record_cant_be_written():
    client = FakeJobsClient(start_ok=False)
    ran = []
    async with JobRecorder(client, _settings()).run("daily_report"):
        ran.append(True)
    assert ran == [True] and client.finished == []


@pytest.mark.asyncio
async def test_nothing_is_recorded_on_in_memory_sqlite():
    """Background writes there share one connection with a test's own
    session (the audit sealer skips it for the same reason)."""
    client = FakeJobsClient()
    recorder = JobRecorder(client, Settings(_env_file=None, control_db_url="sqlite+aiosqlite:///:memory:"))
    assert recorder.enabled is False
    async with recorder.run("daily_report"):
        pass
    await recorder.declare([])
    assert client.started == [] and client.declared == []


class _Monitor:
    def __init__(self, enabled: bool, servers=()):
        self.enabled = enabled
        self.servers = list(servers)


def test_the_declared_jobs_say_what_is_on_and_how_to_switch_the_rest_on():
    off = {j.job_id: j for j in declared_jobs(_settings(), _Monitor(False))}
    assert set(off) == {
        "daily_report",
        "weekly_review",
        "alert_investigation",
        "monitor_probes",
        "watchlist_refresh",
        "maintenance_review",
        "metrics_housekeeping",
    }
    assert not any(j.enabled for j in off.values())
    assert "DAILY_REPORT_SLACK_CHANNEL" in off["daily_report"].how_to_enable
    assert "MONITOR_ENABLED" in off["monitor_probes"].how_to_enable

    from numi.agent.autonomy.probes import MonitoredServer

    on = {
        j.job_id: j
        for j in declared_jobs(
            _settings(daily_report_slack_channel="C1", daily_report_hour_utc=7, weekly_review_day="fri"),
            _Monitor(True, [MonitoredServer("sqlserver-dev-01", "sqlserver", "development", 120)]),
        )
    }
    assert on["daily_report"].enabled and on["daily_report"].trigger == {"cron": {"hour": 7, "minute": 0}}
    assert on["daily_report"].schedule == "Daily at 07:00 UTC"
    assert on["weekly_review"].enabled and on["weekly_review"].trigger["cron"]["day_of_week"] == "fri"
    assert on["monitor_probes"].details["servers"] == [
        {"server_id": "sqlserver-dev-01", "interval_seconds": 120}
    ]
    assert not on["alert_investigation"].enabled  # no alert channel


class _Runner:
    def __init__(self, outcome):
        self.outcome = outcome

    async def run_once(self):
        self.last_outcome = self.outcome
        return "digest"


@pytest.mark.asyncio
async def test_the_daily_report_run_says_how_it_went():
    client = FakeJobsClient()
    recorder = JobRecorder(client, _settings())
    await run_recorded(_Runner({"servers": 5, "failed": 1, "published": True, "registry": True}), recorder)
    await run_recorded(_Runner({"servers": 0, "failed": 0, "published": True, "registry": False}), recorder)
    await run_recorded(_Runner({"servers": 5, "failed": 0, "published": False, "registry": True}), recorder)
    assert [(status, detail) for _, status, detail in client.finished] == [
        ("succeeded", "Posted: 5 server(s) checked, 1 couldn't be checked"),
        ("failed", "The server registry was unreachable; nothing was checked"),
        ("failed", "Built, but couldn't be posted to Slack"),
    ]


@pytest.mark.asyncio
async def test_the_monitors_jobs_are_recorded(monkeypatch):
    from numi.agent.autonomy import runtime as runtime_module
    from numi.agent.autonomy.runtime import AutonomyRuntime
    from tests.unit.test_autonomy_incidents import FakeNotifier
    from tests.unit.test_autonomy_runtime import FakeMonitorClient

    client = FakeMonitorClient({})
    jobs = FakeJobsClient()
    monitor = AutonomyRuntime(
        settings=_settings(monitor_servers="postgres-dev-02"), tool_client=client, notifier=FakeNotifier()
    )
    monitor.jobs = JobRecorder(jobs, _settings())

    async def broken_review(*args, **kwargs):
        raise RuntimeError("no data")

    monkeypatch.setattr(runtime_module, "weekly_review", broken_review)
    await monitor.post_weekly_review()  # never raises
    assert jobs.finished[-1][1:] == ("failed", "Couldn't build the review (RuntimeError)")

    async def prune(*, older_than_days):
        return 42

    client.prune_metric_samples = prune
    task = asyncio.create_task(monitor._housekeeping())
    for _ in range(50):
        if any(job == "metrics_housekeeping" for job, _ in jobs.started) and len(jobs.finished) >= 2:
            break
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert jobs.finished[-1][1:] == ("succeeded", "Removed 42 sample(s) older than 14 days")
