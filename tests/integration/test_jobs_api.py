"""The dashboard's Jobs page: Numi's own scheduled jobs (not jobs inside the
databases). The Agent declares them and records each run; the dashboard
reads what is scheduled, when it last ran, how it went and when it runs
next. Writes take the Agent's token, reads the dashboard's."""

from __future__ import annotations

import contextlib
import datetime as dt

import httpx
import pytest

from numi.common.models.jobs import JobDeclaration, JobDeclarations
from numi.common.service_auth import DASHBOARD_AUDIENCE, ServiceTokenIssuer
from numi.gateway.domain.jobs import next_cron
from numi.gateway.infrastructure.db.models import JobRunRecord
from tests.stack import build_stack


@contextlib.asynccontextmanager
async def _clients():
    """A Gateway on its own database, closed again afterwards: a database
    left open is finished off by its worker thread after the test's event
    loop has closed (an "Event loop is closed" warning in a later test)."""
    stack = await build_stack()
    gateway = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stack.gateway_app), base_url="http://gateway"
    )
    issuer = ServiceTokenIssuer(stack.settings.service_jwt_secret, stack.settings.service_jwt_issuer)
    agent = {"X-Service-Token": stack.agent_service_token()}
    dashboard = {"X-Service-Token": issuer.issue(service_name="dashboard", audience=DASHBOARD_AUDIENCE)}
    try:
        yield stack, gateway, agent, dashboard
    finally:
        await gateway.aclose()
        await stack.gateway_app.state.gateway.db.dispose()


def _declarations(**enabled) -> dict:
    jobs = [
        JobDeclaration(
            job_id="daily_report",
            name="Daily health report",
            category="Reports",
            schedule="Daily at 06:00 UTC",
            trigger={"cron": {"hour": 6, "minute": 0}},
            enabled=enabled.get("daily_report", True),
            how_to_enable="Set DAILY_REPORT_SLACK_CHANNEL",
        ),
        JobDeclaration(
            job_id="watchlist_refresh",
            name="Watch-list refresh",
            category="Monitoring",
            schedule="Every 300 s",
            trigger={"interval_seconds": 300},
        ),
        JobDeclaration(
            job_id="monitor_probes",
            name="Monitor probes",
            category="Monitoring",
            trigger={"interval_seconds": 120},
            details={"servers": [{"server_id": "postgres-local", "interval_seconds": 120}]},
        ),
    ]
    return JobDeclarations(jobs=jobs).model_dump(mode="json")


@pytest.mark.asyncio
async def test_jobs_are_declared_runs_recorded_and_shown_with_status_and_next_run():
    async with _clients() as (_, gateway, agent, dashboard):
        assert (await gateway.put("/v1/jobs", json=_declarations(), headers=agent)).json()["count"] == 3

        run_id = (await gateway.post("/v1/jobs/daily_report/runs", json={}, headers=agent)).json()["run_id"]
        finished = await gateway.patch(
            f"/v1/jobs/runs/{run_id}",
            json={"status": "succeeded", "detail": "Posted: 5 server(s) checked"},
            headers=agent,
        )
        assert finished.status_code == 200
        refresh = (await gateway.post("/v1/jobs/watchlist_refresh/runs", json={}, headers=agent)).json()[
            "run_id"
        ]
        await gateway.patch(
            f"/v1/jobs/runs/{refresh}", json={"status": "failed", "detail": "No answer"}, headers=agent
        )

        overview = (await gateway.get("/v1/dashboard/jobs", headers=dashboard)).json()
        jobs = {j["job_id"]: j for j in overview["jobs"]}
        daily = jobs["daily_report"]
        assert daily["status"] == "succeeded" and daily["runs_24h"] == 1 and daily["failures_24h"] == 0
        assert daily["last_run"]["detail"] == "Posted: 5 server(s) checked"
        assert daily["last_run"]["duration_ms"] is not None
        assert dt.datetime.fromisoformat(daily["next_run_at"]).hour == 6
        assert (
            jobs["watchlist_refresh"]["status"] == "failed" and jobs["watchlist_refresh"]["failures_24h"] == 1
        )
        assert jobs["watchlist_refresh"]["next_run_at"]  # last start + 300 s
        # Seen by the Gateway itself, without anything logged twice.
        assert {"catalog_refresh", "audit_sealing", "monitor_probes:postgres-local"} <= set(jobs)
        assert jobs["monitor_probes:postgres-local"]["status"] == "late"  # never probed in this test
        assert "monitor_probes" not in jobs  # one row per server instead of an umbrella row
        # The timeline leaves out jobs that run every few minutes.
        assert [r["job_id"] for r in overview["timeline"]] == ["daily_report"]
        assert overview["agent"]["stale"] is False

        runs = (await gateway.get("/v1/dashboard/jobs/daily_report/runs", headers=dashboard)).json()["runs"]
        assert [r["status"] for r in runs] == ["succeeded"]


@pytest.mark.asyncio
async def test_a_switched_off_job_says_how_to_switch_it_on_and_undeclared_jobs_go():
    async with _clients() as (_, gateway, agent, dashboard):
        await gateway.put("/v1/jobs", json=_declarations(daily_report=False), headers=agent)
        jobs = {
            j["job_id"]: j
            for j in (await gateway.get("/v1/dashboard/jobs", headers=dashboard)).json()["jobs"]
        }
        assert jobs["daily_report"]["status"] == "off" and jobs["daily_report"]["next_run_at"] is None
        assert jobs["daily_report"]["how_to_enable"] == "Set DAILY_REPORT_SLACK_CHANNEL"

        only_one = JobDeclarations(jobs=[JobDeclaration(job_id="daily_report", name="Daily health report")])
        await gateway.put("/v1/jobs", json=only_one.model_dump(mode="json"), headers=agent)
        jobs = {
            j["job_id"] for j in (await gateway.get("/v1/dashboard/jobs", headers=dashboard)).json()["jobs"]
        }
        assert "watchlist_refresh" not in jobs and "daily_report" in jobs


@pytest.mark.asyncio
async def test_a_run_left_running_by_a_restart_shows_as_interrupted():
    async with _clients() as (stack, gateway, agent, dashboard):
        await gateway.put("/v1/jobs", json=_declarations(), headers=agent)
        async with stack.gateway_app.state.gateway.db.session() as session:
            session.add(
                JobRunRecord(
                    job_id="daily_report",
                    started_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=7),
                    status="running",
                )
            )
            await session.commit()
        jobs = {
            j["job_id"]: j
            for j in (await gateway.get("/v1/dashboard/jobs", headers=dashboard)).json()["jobs"]
        }
        assert jobs["daily_report"]["status"] == "interrupted"


@pytest.mark.asyncio
async def test_the_agent_can_ask_when_a_job_last_succeeded_for_one_target():
    async with _clients() as (_, gateway, agent, dashboard):

        async def run(target: str, status: str) -> None:
            run_id = (
                await gateway.post("/v1/jobs/maintenance_review/runs", json={"target": target}, headers=agent)
            ).json()["run_id"]
            await gateway.patch(f"/v1/jobs/runs/{run_id}", json={"status": status}, headers=agent)

        async def last(target: str):
            response = await gateway.get(
                "/v1/jobs/maintenance_review/runs/last", params={"target": target}, headers=agent
            )
            assert response.status_code == 200
            return response.json()["finished_at"]

        assert await last("sqlserver-dev-01") is None
        await run("sqlserver-dev-01", "succeeded")
        await run("postgres-dev-02", "failed")
        finished = dt.datetime.fromisoformat(await last("sqlserver-dev-01"))
        assert dt.datetime.now(dt.UTC) - finished < dt.timedelta(minutes=1)
        assert await last("postgres-dev-02") is None  # a failed run doesn't count
        assert (
            await gateway.get("/v1/jobs/maintenance_review/runs/last", headers=dashboard)
        ).status_code == 401


@pytest.mark.asyncio
async def test_only_the_agent_writes_and_only_the_dashboard_reads():
    async with _clients() as (_, gateway, agent, dashboard):
        assert (await gateway.put("/v1/jobs", json=_declarations(), headers=dashboard)).status_code == 401
        assert (await gateway.get("/v1/dashboard/jobs", headers=agent)).status_code == 401
        bad = JobDeclarations(jobs=[JobDeclaration(job_id="Bad-Id!", name="x")]).model_dump(mode="json")
        assert (await gateway.put("/v1/jobs", json=bad, headers=agent)).status_code == 422
        assert (
            await gateway.patch("/v1/jobs/runs/run_doesnotexist000", json={"status": "failed"}, headers=agent)
        ).status_code == 404
        assert (await gateway.get("/v1/dashboard/jobs?hours=5", headers=dashboard)).status_code == 422


def test_next_cron_finds_the_next_daily_and_weekly_occurrence():
    now = dt.datetime(2026, 10, 7, 12, 30, tzinfo=dt.UTC)  # a Wednesday
    assert next_cron({"hour": 6, "minute": 0}, now) == dt.datetime(2026, 10, 8, 6, 0, tzinfo=dt.UTC)
    assert next_cron({"hour": 13, "minute": 0}, now) == dt.datetime(2026, 10, 7, 13, 0, tzinfo=dt.UTC)
    assert next_cron({"day_of_week": "mon", "hour": 7, "minute": 0}, now) == dt.datetime(
        2026, 10, 12, 7, 0, tzinfo=dt.UTC
    )
    assert next_cron({"day_of_week": "someday", "hour": 7}, now) is None
