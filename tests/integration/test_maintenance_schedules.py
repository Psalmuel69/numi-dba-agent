"""Maintenance DBAs schedule from chat, at the Gateway
(gateway.domain.maintenance_schedules): who may schedule, confirm and
approve what; production's change ticket, end date and window; and the gate
that lets a write run under a schedule only as its owner, in its scope,
during the run Numi claimed, and only while a fresh read still lists it."""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from numi.common.config import Settings
from numi.common.service_auth import DASHBOARD_AUDIENCE, ServiceTokenIssuer
from numi.execution.api.app import create_app as create_execution_app
from numi.gateway.api.app import create_app as create_gateway_app
from numi.gateway.domain import maintenance_schedules as schedules
from numi.gateway.infrastructure.db.models import AuditEventRecord
from tests.canned_adapter import CannedDatabaseAdapter

UTC = dt.UTC
# A Thursday, 10:00 in Africa/Lagos (the test servers' timezone).
START = dt.datetime(2026, 10, 8, 9, 0, tzinfo=UTC)
DEV = {"environment": "development", "instance": "postgres-dev-02", "database": "TestDatabase"}
PROD = {"environment": "production", "instance": "analytics-postgres-prod", "database": "TestDatabase"}
STALE = {
    "candidate": "stale_statistics",
    "schema_name": "public",
    "table_name": "sample_table",
    "modified_pct": 45.0,
    "row_count": 20000,
}


class _Clock:
    def __init__(self, now: dt.datetime):
        self.now = now

    def __call__(self) -> dt.datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    """One clock for the schedules and the dashboard that reads them. Found:
    with the dashboard on the real clock, a run started at the test's 01:05
    read as "interrupted" once the real time was 6+ hours later."""
    from numi.gateway.api.routers import dashboard as dashboard_router

    c = _Clock(START)
    monkeypatch.setattr(schedules, "utcnow", c)
    monkeypatch.setattr(dashboard_router, "_now", c)
    return c


def _factory(store: list[dict]):
    class _Engine(CannedDatabaseAdapter):
        async def maintenance_candidates(self):
            return [dict(r) for r in store]

        async def update_statistics(self, schema, table):
            store[:] = [
                r
                for r in store
                if not (
                    r["candidate"] == "stale_statistics"
                    and r["schema_name"] == schema
                    and r["table_name"] == table
                )
            ]
            return await super().update_statistics(schema, table)

    async def factory(request):
        return _Engine(request.database), None

    return factory


class _SlowWrites(httpx.AsyncBaseTransport):
    """The Execution Service, except a statistics update never answers in
    time (found live: a scheduled index rebuild outran the Gateway's wait)."""

    def __init__(self, app):
        self._inner = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request):
        if b'"database.update_statistics"' in request.content:
            raise httpx.ReadTimeout("the database is still working", request=request)
        return await self._inner.handle_async_request(request)


def _app(store: list[dict], tmp_path, *, slow_writes: bool = False):
    # Every write is the "critical" rate tier (2 a minute per user); these
    # tests make many within one real minute, so the limits are lifted.
    tier = dict.fromkeys(
        (
            "per_user_per_minute",
            "per_conversation_per_minute",
            "per_tool_per_minute",
            "per_database_per_minute",
            "per_environment_per_minute",
        ),
        100,
    )
    limits = tmp_path / "rate_limits.yaml"
    limits.write_text(yaml.safe_dump({"rate_limits": {"read": tier, "write": tier, "critical": tier}}))
    settings = Settings(
        _env_file=None,
        control_db_url="sqlite+aiosqlite:///:memory:",
        service_jwt_secret="test-secret",
        service_jwt_issuer="numi-internal",
        rate_limit_config_path=str(limits),
    )
    execution = create_execution_app(settings, adapter_factory=_factory(store))
    transport = _SlowWrites(execution) if slow_writes else httpx.ASGITransport(app=execution)
    gateway = create_gateway_app(settings, execution_transport=transport)
    issuer = ServiceTokenIssuer("test-secret", "numi-internal")
    agent = {"X-Service-Token": issuer.issue(service_name="agent", audience="numi-gateway")}
    dashboard = {"X-Service-Token": issuer.issue(service_name="dashboard", audience=DASHBOARD_AUDIENCE)}
    return gateway, agent, dashboard


def _create(client, h, account="dba_l2@example.com", **overrides):
    body = {
        "channel": "dev",
        "channel_account_id": account,
        "conversation_id": "slack:C123:1790000000.000100",
        "server_id": "postgres-dev-02",
        "databases": ["TestDatabase"],
        "operations": ["update_statistics"],
        "cadence": {"kind": "daily", "time": "02:00", "timezone": "Africa/Lagos"},
        "request_text": "update statistics on postgres-dev-02 TestDatabase every night at 2am",
    }
    body.update(overrides)
    return client.post("/v1/maintenance-schedules", headers=h, json=body)


def _decide(client, h, schedule_id, decision, account="dba_l2@example.com"):
    return client.post(
        f"/v1/maintenance-schedules/{schedule_id}/decision",
        headers=h,
        json={"channel": "dev", "channel_account_id": account, "decision": decision},
    )


def _stats(client, h, target, *, schedule_id=None, account="dba_l2@example.com", table="sample_table"):
    body = {
        "tool_id": "database.update_statistics",
        "arguments": {"schema_name": "public", "table": table, "reason": "scheduled maintenance"},
        "target": {**target, "schema": "public", "object": table},
        "reason": "scheduled maintenance",
        "conversation_id": "maintenance-schedule:test",
        "request_id": f"req_{dt.datetime.now().timestamp()}",
        "channel": "dev",
        "channel_account_id": account,
    }
    if schedule_id:
        body["schedule_id"] = schedule_id
    response = client.post("/v1/tool-calls", headers=h, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _claim(client, h, schedule_id, occurrence_start):
    return client.post(
        f"/v1/maintenance-schedules/{schedule_id}/runs",
        headers=h,
        json={"occurrence_start": occurrence_start},
    )


def _schedule_events(app, client, schedule_id):
    async def rows():
        async with app.state.gateway.db.session() as session:
            result = await session.execute(
                select(AuditEventRecord).where(AuditEventRecord.event_type.like("%SCHEDULE%"))
            )
            return [
                r.event_type
                for r in result.scalars()
                if (r.correlation_ids or {}).get("schedule_id") == schedule_id
            ]

    return client.portal.call(rows)


def test_a_development_schedule_is_confirmed_by_its_owner_and_runs_only_in_its_claimed_run(clock, tmp_path):
    store = [dict(STALE)]
    app, h, _ = _app(store, tmp_path)
    with TestClient(app) as client:
        created = _create(client, h)
        assert created.status_code == 200, created.text
        view = created.json()
        sid = view["schedule_id"]
        assert view["status"] == "PENDING_CONFIRMATION" and view["needs_approval"] is False
        assert view["description"] == "Every day at 02:00 Africa/Lagos"
        assert view["next_run_at"] == "2026-10-09T01:00:00+00:00"

        # Someone else can't confirm another DBA's schedule.
        other = _decide(client, h, sid, "approve", account="dba_l3@example.com")
        assert other.status_code == 403 and "Only" in other.json()["detail"]
        confirmed = _decide(client, h, sid, "approve")
        assert confirmed.json()["status"] == "ACTIVE" and confirmed.json()["approver"] is None

        # Between runs: nothing is due and a scheduled call is refused.
        assert client.get("/v1/maintenance-schedules/due", headers=h).json()["items"] == []
        early = _stats(client, h, DEV, schedule_id=sid)
        assert (
            early["failure_code"] == "SCHEDULE_NOT_PERMITTED"
            and "none of its runs is open" in early["message"]
        )

        # The run opens; until Numi claims it, the schedule covers nothing.
        clock.now = dt.datetime(2026, 10, 9, 1, 5, tzinfo=UTC)
        [due] = client.get("/v1/maintenance-schedules/due", headers=h).json()["items"]
        assert due["schedule"]["schedule_id"] == sid
        assert due["occurrence_start"] == "2026-10-09T01:00:00+00:00"
        unclaimed = _stats(client, h, DEV, schedule_id=sid)
        assert "wasn't started by Numi" in unclaimed["message"]
        first = _claim(client, h, sid, due["occurrence_start"])
        assert first.status_code == 200 and first.json()["run_id"].startswith("run_")
        assert _claim(client, h, sid, due["occurrence_start"]).status_code == 409
        assert client.get("/v1/maintenance-schedules/due", headers=h).json()["items"] == []

        # Only its owner, only its database and operations.
        someone_else = _stats(client, h, DEV, schedule_id=sid, account="dba_l3@example.com")
        assert (
            someone_else["failure_code"] == "SCHEDULE_NOT_PERMITTED" and "runs as" in someone_else["message"]
        )
        elsewhere = _stats(client, h, {**DEV, "database": "postgres"}, schedule_id=sid)
        assert (
            elsewhere["failure_code"] == "SCHEDULE_NOT_PERMITTED"
            and "covers TestDatabase only" in elsewhere["message"]
        )

        ran = _stats(client, h, DEV, schedule_id=sid)
        assert ran["status"] == "EXECUTED", ran
        # Done: a fresh read no longer lists it, so a second attempt is refused.
        again = _stats(client, h, DEV, schedule_id=sid)
        assert "no longer lists it" in again["message"]

        # After the run's hour, the schedule covers nothing again.
        clock.now = dt.datetime(2026, 10, 9, 2, 1, tzinfo=UTC)
        store.append(dict(STALE))
        late = _stats(client, h, DEV, schedule_id=sid)
        assert "none of its runs is open" in late["message"]


def test_a_production_schedule_needs_a_ticket_an_end_date_and_the_window(clock, tmp_path):
    app, h, _ = _app([dict(STALE)], tmp_path)
    prod = {"server_id": "analytics-postgres-prod", "databases": ["TestDatabase"]}
    with TestClient(app) as client:
        no_ticket = _create(client, h, **prod)
        assert no_ticket.status_code == 422
        assert no_ticket.json()["missing"] == ["change_ticket"]
        assert "change ticket" in no_ticket.json()["detail"]

        no_end = _create(client, h, change_ticket="CHG-1234", **prod)
        assert no_end.json()["missing"] == ["ends_on"]

        too_far = _create(
            client,
            h,
            change_ticket="CHG-1234",
            cadence={"kind": "daily", "time": "02:00", "timezone": "Africa/Lagos", "ends_on": "2026-12-31"},
            **prod,
        )
        assert "30 days" in too_far.json()["detail"]

        midday = _create(
            client,
            h,
            change_ticket="CHG-1234",
            cadence={"kind": "daily", "time": "12:00", "timezone": "Africa/Lagos", "ends_on": "2026-10-15"},
            **prod,
        )
        assert midday.status_code == 403 and "maintenance window" in midday.json()["detail"]

        bad_ticket = _create(
            client,
            h,
            change_ticket="??",
            cadence={"kind": "daily", "time": "02:00", "timezone": "Africa/Lagos", "ends_on": "2026-10-15"},
            **prod,
        )
        assert bad_ticket.json()["missing"] == ["change_ticket"]

        ok = _create(
            client,
            h,
            change_ticket="CHG-1234",
            cadence={"kind": "daily", "time": "02:00", "timezone": "Africa/Lagos", "ends_on": "2026-10-15"},
            **prod,
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["status"] == "PENDING_APPROVAL" and ok.json()["change_ticket"] == "CHG-1234"


def test_production_approval_is_the_requester_or_a_dba_who_may_run_it_there(clock, tmp_path):
    store = [dict(STALE)]
    app, h, _ = _app(store, tmp_path)
    cadence = {"kind": "daily", "time": "02:00", "timezone": "Africa/Lagos", "ends_on": "2026-10-15"}
    prod = {
        "server_id": "analytics-postgres-prod",
        "databases": ["TestDatabase"],
        "change_ticket": "CHG-1234",
    }
    with TestClient(app) as client:
        sid = _create(client, h, cadence=cadence, **prod).json()["schedule_id"]
        # DBA_L1 isn't allowed on this production server at all.
        l1 = _decide(client, h, sid, "approve", account="dba_l1@example.com")
        assert l1.status_code == 403
        approved = _decide(client, h, sid, "approve", account="dba_l3@example.com")
        assert approved.json()["status"] == "ACTIVE" and approved.json()["approver"]

        # The requester may approve their own, too.
        own = _create(client, h, cadence={**cadence, "time": "03:00"}, **prod).json()["schedule_id"]
        assert _decide(client, h, own, "approve").json()["status"] == "ACTIVE"

        # Without the schedule, the same production write still needs approval.
        clock.now = dt.datetime(2026, 10, 9, 1, 5, tzinfo=UTC)  # 02:05 Lagos, inside 01:00-04:00
        assert _stats(client, h, PROD)["status"] == "APPROVAL_REQUIRED"
        _claim(client, h, sid, "2026-10-09T01:00:00+00:00")
        ran = _stats(client, h, PROD, schedule_id=sid)
        assert ran["status"] == "EXECUTED", ran


def test_nobody_may_schedule_what_their_role_may_not_run(clock, tmp_path):
    app, h, _ = _app([], tmp_path)
    with TestClient(app) as client:
        l1_prod = _create(
            client,
            h,
            account="dba_l1@example.com",
            server_id="analytics-postgres-prod",
            change_ticket="CHG-1",
            cadence={"kind": "once", "time": "02:00", "timezone": "Africa/Lagos", "date": "2026-10-10"},
        )
        assert l1_prod.status_code == 403
        not_a_dba = _create(client, h, account="notadba@example.com")
        assert not_a_dba.status_code == 403
        numi = client.post(
            "/v1/maintenance-schedules",
            headers=h,
            json={
                "channel": "autonomous",
                "channel_account_id": "numi-monitor",
                "conversation_id": "x",
                "server_id": "postgres-dev-02",
                "operations": ["update_statistics"],
                "cadence": {"kind": "daily", "time": "02:00"},
            },
        )
        assert numi.status_code == 403
        unknown = _create(client, h, server_id="no-such-server")
        assert unknown.json()["missing"] == ["server"]
        past = _create(client, h, cadence={"kind": "once", "time": "02:00", "date": "2026-10-01"})
        assert past.status_code == 422 and "no run left" in past.json()["detail"]


def test_pause_resume_cancel_expiry_and_duplicates(clock, tmp_path):
    app, h, _ = _app([dict(STALE)], tmp_path)
    with TestClient(app) as client:
        sid = _create(client, h).json()["schedule_id"]
        assert _create(client, h).json()["detail"].startswith("That is already scheduled")
        _decide(client, h, sid, "approve")
        assert _decide(client, h, sid, "pause", account="dba_l3@example.com").json()["status"] == "PAUSED"
        clock.now = dt.datetime(2026, 10, 9, 1, 5, tzinfo=UTC)
        assert client.get("/v1/maintenance-schedules/due", headers=h).json()["items"] == []
        assert _decide(client, h, sid, "resume").json()["status"] == "ACTIVE"
        assert len(client.get("/v1/maintenance-schedules/due", headers=h).json()["items"]) == 1
        assert _decide(client, h, sid, "cancel").json()["status"] == "CANCELLED"
        assert _decide(client, h, sid, "resume").status_code == 422

        # Nobody confirms it: it lapses once its first run would have closed.
        clock.now = START
        lapsing = _create(client, h, databases=["postgres"]).json()["schedule_id"]
        clock.now = dt.datetime(2026, 10, 9, 2, 1, tzinfo=UTC)
        assert client.get(f"/v1/maintenance-schedules/{lapsing}", headers=h).json()["status"] == "EXPIRED"
        assert _decide(client, h, lapsing, "approve").status_code == 422


def test_scheduled_runs_are_audited_and_shown_on_the_jobs_page(clock, tmp_path):
    app, h, dash = _app([dict(STALE)], tmp_path)
    with TestClient(app) as client:
        sid = _create(client, h).json()["schedule_id"]
        _decide(client, h, sid, "approve")
        clock.now = dt.datetime(2026, 10, 9, 1, 5, tzinfo=UTC)
        run_id = _claim(client, h, sid, "2026-10-09T01:00:00+00:00").json()["run_id"]
        assert _stats(client, h, DEV, schedule_id=sid)["status"] == "EXECUTED"

        jobs = client.get("/v1/dashboard/jobs?hours=24", headers=dash).json()["jobs"]
        [row] = [j for j in jobs if j["job_id"] == sid]
        assert row["category"] == "Maintenance" and row["source"] == "scheduled"
        assert row["schedule"] == "Every day at 02:00 Africa/Lagos"
        assert row["details"]["owner"] and row["details"]["databases"] == ["TestDatabase"]
        assert row["last_run"]["run_id"] == run_id and row["last_run"]["status"] == "running"
        runs = client.get(f"/v1/dashboard/jobs/{sid}/runs", headers=dash)
        assert runs.status_code == 200 and runs.json()["runs"][0]["run_id"] == run_id

        kinds = _schedule_events(app, client, sid)
    assert kinds[:2] == ["MAINTENANCE_SCHEDULE_REQUESTED", "MAINTENANCE_SCHEDULE_CONFIRMED"]
    assert "SCHEDULED_EXECUTION" in kinds


def test_a_write_that_outruns_the_wait_fails_cleanly_and_stays_audited(clock, tmp_path):
    """Before: the Gateway raised, the request rolled back, and the write
    left no audit row at all (not even SCHEDULED_EXECUTION)."""
    app, h, _ = _app([dict(STALE)], tmp_path, slow_writes=True)

    async def failed_calls():
        async with app.state.gateway.db.session() as session:
            rows = await session.execute(
                select(AuditEventRecord).where(AuditEventRecord.event_type == "TOOL_CALL_FAILED")
            )
            return [r.error_code for r in rows.scalars()]

    with TestClient(app) as client:
        sid = _create(client, h).json()["schedule_id"]
        _decide(client, h, sid, "approve")
        clock.now = dt.datetime(2026, 10, 9, 1, 5, tzinfo=UTC)
        _claim(client, h, sid, "2026-10-09T01:00:00+00:00")
        slow = _stats(client, h, DEV, schedule_id=sid)
        assert slow["status"] == "FAILED" and slow["failure_code"] == "EXECUTION_TIMEOUT"
        assert "stopped waiting" in slow["message"] and "check before trying again" in slow["message"]
        assert "SCHEDULED_EXECUTION" in _schedule_events(app, client, sid)
        assert client.portal.call(failed_calls) == ["EXECUTION_TIMEOUT"]
