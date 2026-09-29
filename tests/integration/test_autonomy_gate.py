"""The Gateway's level-3 decision (gateway.domain.autonomy.AutonomyGate):
Numi may end a session unattended only when the Gateway's OWN fresh read
shows an idle head blocker that has held others up long enough, within the
hourly limit, and with the server's circuit breaker closed."""

from __future__ import annotations

import httpx
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from numi.common.config import Settings
from numi.common.service_auth import ServiceTokenIssuer
from numi.execution.api.app import create_app as create_execution_app
from numi.gateway.api.app import create_app as create_gateway_app
from numi.gateway.infrastructure.db.models import AuditEventRecord
from tests.canned_adapter import _StatefulCannedDatabaseAdapter

_YAML = """
enabled: true
max_level: 3
principal: {{subject_id: numi-autonomous, role: DBA_L2}}
levels:
  development: {{database.kill_session: 3, database.cancel_query: 3}}
  uat: {{database.kill_session: 3}}
  production: {{database.kill_session: 2}}
preconditions:
  kill_session: {{min_blocked_seconds: 60, timer_wait_counts_as_idle_in: [development]}}
limits:
  max_actions_per_server_per_hour: {max_actions}
  breaker_failure_threshold: 2
  breaker_open_minutes: 60
"""

_DEV = {"environment": "development", "instance": "postgres-dev-02", "database": "TestDatabase"}


def _factory(
    *,
    head_state="idle in transaction",
    blocked_seconds=120,
    kills_take_effect=True,
    head_wait=None,
    sqlserver=False,
    blocking_fails=False,
):
    terminated: set[str] = set()

    class _Engine(_StatefulCannedDatabaseAdapter):
        async def blocking(self):
            if blocking_fails:
                raise TimeoutError("simulated slow read")
            row = {
                "database_name": "TestDatabase",
                "blocked_session_id": 201,
                "blocking_session_id": 9182,
                "blocked_seconds": blocked_seconds,
            }
            if sqlserver:
                row.update(
                    blocking_status=head_state,
                    blocking_wait_type=head_wait,
                    blocking_has_request=1,
                    blocking_open_transactions=1,
                )
            else:
                row.update(blocking_state=head_state, blocking_wait_event=head_wait)
            rows = [row]
            return [r for r in rows if str(r["blocking_session_id"]) not in terminated]

        async def kill_session(self, session_id, reason):
            if kills_take_effect:
                terminated.add(str(session_id))
            return {"terminated": True, "session_id": session_id}

    async def factory(request):
        return _Engine(request.database, set()), None

    return factory


def _app(tmp_path, *, max_actions=3, roomy_rate_limits=False, **engine):
    path = tmp_path / "autonomy.yaml"
    path.write_text(_YAML.format(max_actions=max_actions), encoding="utf-8")
    extra = {}
    if roomy_rate_limits:
        # The general rate limiter allows only 2 critical-tier calls (a
        # kill_session) per minute; a test that needs a third lifts it.
        tier = {
            k: 100
            for k in (
                "per_user_per_minute",
                "per_conversation_per_minute",
                "per_tool_per_minute",
                "per_database_per_minute",
                "per_environment_per_minute",
            )
        }
        limits = tmp_path / "rate_limits.yaml"
        limits.write_text(yaml.safe_dump({"rate_limits": {"read": tier, "write": tier, "critical": tier}}))
        extra["rate_limit_config_path"] = str(limits)
    settings = Settings(
        _env_file=None,
        control_db_url="sqlite+aiosqlite:///:memory:",
        service_jwt_secret="test-secret",
        service_jwt_issuer="numi-internal",
        autonomy_config_path=str(path),
        **extra,
    )
    execution = create_execution_app(settings, adapter_factory=_factory(**engine))
    gateway = create_gateway_app(settings, execution_transport=httpx.ASGITransport(app=execution))
    token = ServiceTokenIssuer("test-secret", "numi-internal").issue(
        service_name="agent", audience="numi-gateway"
    )
    return gateway, {"X-Service-Token": token}


def _kill(
    client,
    headers,
    session_id="9182",
    request_id="inc_1:kill-9182",
    tool="database.kill_session",
    target=None,
):
    response = client.post(
        "/v1/tool-calls",
        headers=headers,
        json={
            "tool_id": tool,
            "arguments": {"session_id": session_id, "reason": "idle head blocker, test"},
            "target": {**(target or _DEV), "session_id": session_id},
            "reason": "test",
            "conversation_id": "incident:inc_1",
            "request_id": request_id,
            "channel": "autonomous",
            "channel_account_id": "numi-monitor",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _audit(app, client, event_type):
    async def rows():
        async with app.state.gateway.db.session() as session:
            result = await session.execute(
                select(AuditEventRecord).where(AuditEventRecord.event_type == event_type)
            )
            return list(result.scalars())

    return client.portal.call(rows)


def test_an_idle_head_blocker_is_ended_without_approval_and_audited(tmp_path):
    app, headers = _app(tmp_path)
    with TestClient(app) as client:
        body = _kill(client, headers)
        [decision] = _audit(app, client, "AUTONOMOUS_EXECUTION")
    assert body["status"] == "EXECUTED", body
    assert decision.actor_subject_id == "numi-autonomous"
    assert decision.correlation_ids["server_id"] == "postgres-dev-02"
    assert "waived at autonomy level 3" in decision.policy_decision
    evidence = decision.risk["autonomy_preconditions"]
    assert evidence["head_session_id"] == "9182"
    assert evidence["head_state"] == "idle in transaction"
    assert evidence["blocked_session_ids"] == ["201"]


def test_an_active_head_blocker_is_refused(tmp_path):
    app, headers = _app(tmp_path, head_state="active")
    with TestClient(app) as client:
        body = _kill(client, headers)
    assert body["status"] == "DENIED"
    assert body["failure_code"] == "AUTONOMY_NOT_PERMITTED"
    assert "'active', not idle" in body["message"]


def test_a_session_that_is_not_the_head_is_refused(tmp_path):
    app, headers = _app(tmp_path)
    with TestClient(app) as client:
        body = _kill(client, headers, session_id="201", request_id="inc_1:kill-201")
    assert body["failure_code"] == "AUTONOMY_NOT_PERMITTED"
    assert "not the head of a blocking chain" in body["message"]


def test_a_head_that_has_not_blocked_long_enough_is_refused(tmp_path):
    app, headers = _app(tmp_path, blocked_seconds=20)
    with TestClient(app) as client:
        body = _kill(client, headers)
    assert body["failure_code"] == "AUTONOMY_NOT_PERMITTED"
    assert "under the 60s minimum" in body["message"]


def test_the_hourly_limit_stops_further_unattended_actions(tmp_path):
    app, headers = _app(tmp_path, max_actions=1, kills_take_effect=False)
    with TestClient(app) as client:
        first = _kill(client, headers, request_id="inc_1:kill-a")
        second = _kill(client, headers, request_id="inc_1:kill-b")
    assert first["status"] == "EXECUTED"
    assert second["failure_code"] == "AUTONOMY_NOT_PERMITTED"
    assert "in the last hour" in second["message"]


def test_two_unresolved_outcomes_open_the_breaker(tmp_path):
    app, headers = _app(tmp_path, kills_take_effect=False, roomy_rate_limits=True)
    with TestClient(app) as client:
        for request_id in ("inc_1:kill-a", "inc_1:kill-b"):
            assert _kill(client, headers, request_id=request_id)["status"] == "EXECUTED"
            reported = client.post(
                "/v1/autonomy/outcomes",
                headers=headers,
                json={
                    "request_id": request_id,
                    "server_id": "postgres-dev-02",
                    "tool_id": "database.kill_session",
                    "outcome": "UNRESOLVED",
                },
            )
            assert reported.status_code == 200, reported.text
        third = _kill(client, headers, request_id="inc_1:kill-c")
        status = client.get("/v1/autonomy/status", headers=headers).json()
    assert third["failure_code"] == "AUTONOMY_NOT_PERMITTED"
    assert "circuit breaker" in third["message"]
    assert status["servers"]["postgres-dev-02"]["breaker_open"] is True
    assert status["metrics"]["autonomous_actions"] == 2
    assert status["metrics"]["unverified_or_failed"] == 2
    assert status["metrics"]["autonomy_denials"] == {"AUTONOMY_NOT_PERMITTED": 1}
    assert status["metrics"]["escalations"] == 0  # no incident events in this test


def test_an_outcome_for_an_action_the_gateway_never_ran_is_rejected(tmp_path):
    """Outcomes can only ever tighten, and only for real unattended actions."""
    app, headers = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            "/v1/autonomy/outcomes",
            headers=headers,
            json={
                "request_id": "inc_x:kill-1",
                "server_id": "postgres-dev-02",
                "tool_id": "database.kill_session",
                "outcome": "VERIFIED",
            },
        )
    assert response.status_code == 404


def test_level_three_without_defined_preconditions_still_needs_approval(tmp_path):
    app, headers = _app(tmp_path)
    with TestClient(app) as client:
        body = _kill(client, headers, tool="database.cancel_query", request_id="inc_1:cancel")
    assert body["status"] == "APPROVAL_REQUIRED"


def test_status_describes_the_policy_in_force(tmp_path):
    app, headers = _app(tmp_path)
    with TestClient(app) as client:
        status = client.get("/v1/autonomy/status", headers=headers).json()
    assert status["configured"] is True
    assert status["enabled"] is True
    assert status["principal"] == {"subject_id": "numi-autonomous", "role": "DBA_L2"}
    assert status["levels"]["development"]["database.kill_session"] == 3
    assert status["limits"]["kill_session_min_blocked_seconds"] == 60
    assert status["servers"] == {}


def test_a_pg_sleep_head_counts_as_idle_in_development(tmp_path):
    app, headers = _app(tmp_path, head_state="active", head_wait="PgSleep")
    with TestClient(app) as client:
        body = _kill(client, headers)
        [decision] = _audit(app, client, "AUTONOMOUS_EXECUTION")
    assert body["status"] == "EXECUTED", body
    assert decision.risk["autonomy_preconditions"]["head_wait"] == "PgSleep"


def test_a_waitfor_head_counts_as_idle_in_development_on_sql_server(tmp_path):
    app, headers = _app(tmp_path, head_state="suspended", head_wait="WAITFOR", sqlserver=True)
    with TestClient(app) as client:
        body = _kill(
            client,
            headers,
            target={"environment": "development", "instance": "sqlserver-dev-01", "database": "TestDatabase"},
        )
    assert body["status"] == "EXECUTED", body


def test_a_timer_wait_head_is_not_idle_outside_the_listed_environments(tmp_path):
    app, headers = _app(tmp_path, head_state="suspended", head_wait="WAITFOR", sqlserver=True)
    with TestClient(app) as client:
        body = _kill(
            client,
            headers,
            target={"environment": "uat", "instance": "sqlserver-uat-01", "database": "TestDatabase"},
        )
    assert body["failure_code"] == "AUTONOMY_NOT_PERMITTED", body
    assert "only waiting on a timer (WAITFOR), which counts as idle only in development" in body["message"]


def test_unreadable_evidence_is_refused_with_a_retryable_code(tmp_path):
    app, headers = _app(tmp_path, blocking_fails=True)
    with TestClient(app) as client:
        body = _kill(client, headers)
        executions = _audit(app, client, "AUTONOMOUS_EXECUTION")
    assert body["status"] == "DENIED"
    assert body["failure_code"] == "DEPENDENCY_UNAVAILABLE"
    assert "re-check of blocking failed" in body["message"]
    assert executions == []
