"""The Gateway side of the monitor: the incident/metric-sample API, and the
autonomous principal — who it is, what it may read, and what it may never
do (write without the autonomy policy's say-so, or approve anything)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from numi.common.config import Settings
from numi.common.service_auth import ServiceTokenIssuer
from numi.execution.api.app import create_app as create_execution_app
from numi.gateway.api.app import create_app as create_gateway_app
from numi.gateway.domain.autonomy import AutonomyConfig
from numi.gateway.infrastructure.db.models import AuditEventRecord
from tests.canned_adapter import canned_adapter_factory

REPO_ROOT = Path(__file__).resolve().parents[2]

_AUTONOMY_YAML = """
enabled: true
max_level: 3
principal: {subject_id: numi-autonomous, display_name: "Numi (autonomous)", role: DBA_L2}
levels:
  development: {database.kill_session: 3, database.cancel_query: 2, database.create_index: 1}
  production: {database.kill_session: 2, database.create_index: 1}
"""


def _clients(tmp_path, *, autonomy_yaml: str | None = _AUTONOMY_YAML):
    autonomy_path = tmp_path / "autonomy.yaml"
    if autonomy_yaml is not None:
        autonomy_path.write_text(autonomy_yaml, encoding="utf-8")
    settings = Settings(
        control_db_url="sqlite+aiosqlite:///:memory:",
        service_jwt_secret="test-secret",
        service_jwt_issuer="numi-internal",
        autonomy_config_path=str(autonomy_path),
    )
    execution_app = create_execution_app(settings, adapter_factory=canned_adapter_factory)
    gateway_app = create_gateway_app(settings, execution_transport=httpx.ASGITransport(app=execution_app))
    issuer = ServiceTokenIssuer(settings.service_jwt_secret, settings.service_jwt_issuer)
    token = issuer.issue(service_name="agent", audience="numi-gateway")
    return gateway_app, {"X-Service-Token": token}


def _call(
    client,
    headers,
    tool_id,
    target,
    *,
    arguments=None,
    channel="autonomous",
    account="numi-monitor",
    approval_id=None,
):
    body = {
        "tool_id": tool_id,
        "arguments": arguments or {},
        "target": target,
        "reason": "test",
        "conversation_id": "monitor:test",
        "request_id": f"req_{tool_id}_{channel}_{approval_id or ''}",
        "channel": channel,
        "channel_account_id": account,
    }
    if approval_id:
        body["approval_id"] = approval_id
    response = client.post("/v1/tool-calls", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


_DEV = {"environment": "development", "instance": "postgres-dev-02"}
_PROD = {"environment": "production", "instance": "analytics-postgres-prod"}


def _kill_target(base: dict) -> dict:
    return {**base, "database": "TestDatabase", "session_id": "9182"}


_KILL_ARGS = {"session_id": "9182", "reason": "idle-in-transaction head blocker"}
_CREATE_INDEX_ARGS = {
    "schema_name": "public",
    "table": "sample_table",
    "columns": ["name"],
    "name": "ix_t",
    "reason": "missing index on a hot lookup",
}


# --- the autonomous principal ------------------------------------------------


def test_the_autonomous_principal_can_run_read_only_probes(tmp_path):
    app, headers = _clients(tmp_path)
    with TestClient(app) as client:
        body = _call(client, headers, "database.get_health", _DEV)
    assert body["status"] == "EXECUTED"


def test_its_calls_are_audited_under_the_principal_on_the_autonomous_channel(tmp_path):
    app, headers = _clients(tmp_path)

    async def audit_rows():
        async with app.state.gateway.db.session() as session:
            rows = await session.execute(select(AuditEventRecord))
            return [(r.actor_subject_id, r.channel, r.event_type) for r in rows.scalars()]

    with TestClient(app) as client:
        _call(client, headers, "database.get_health", _DEV)
        rows = client.portal.call(audit_rows)
    assert ("numi-autonomous", "autonomous", "TOOL_CALL_EXECUTED") in rows


def test_without_an_autonomy_config_the_principal_does_not_exist(tmp_path):
    app, headers = _clients(tmp_path, autonomy_yaml=None)
    with TestClient(app) as client:
        response = client.post(
            "/v1/tool-calls",
            headers=headers,
            json={
                "tool_id": "database.get_health",
                "arguments": {},
                "target": _DEV,
                "reason": "t",
                "conversation_id": "c",
                "request_id": "r",
                "channel": "autonomous",
                "channel_account_id": "numi-monitor",
            },
        )
    assert response.status_code == 401


def test_a_level_one_write_is_refused_so_it_can_only_be_recommended(tmp_path):
    app, headers = _clients(tmp_path)
    with TestClient(app) as client:
        body = _call(
            client,
            headers,
            "database.create_index",
            {**_DEV, "database": "TestDatabase", "schema": "public", "object": "sample_table"},
            arguments=_CREATE_INDEX_ARGS,
        )
    assert body["status"] == "DENIED"
    assert body["failure_code"] == "AUTONOMY_NOT_PERMITTED"


def test_an_unlisted_write_is_level_zero_and_refused(tmp_path):
    app, headers = _clients(tmp_path)
    with TestClient(app) as client:
        body = _call(
            client,
            headers,
            "database.update_statistics",
            {**_DEV, "database": "TestDatabase", "schema": "public", "object": "sample_table"},
            arguments={"schema_name": "public", "table": "sample_table", "reason": "stale statistics"},
        )
    assert body["status"] == "DENIED"
    assert body["failure_code"] == "AUTONOMY_NOT_PERMITTED"


def test_an_autonomous_write_needs_approval_even_where_rbac_would_allow_it(tmp_path):
    """cancel_query is ALLOW for DBA_L2 in development, but the autonomy
    policy says level 2 — so the autonomous principal must still ask."""
    app, headers = _clients(tmp_path)
    with TestClient(app) as client:
        body = _call(
            client,
            headers,
            "database.cancel_query",
            _kill_target(_DEV),
            arguments={"session_id": "9182", "reason": "runaway"},
        )
    assert body["status"] == "APPROVAL_REQUIRED"


def test_a_production_kill_needs_approval(tmp_path):
    app, headers = _clients(tmp_path)
    with TestClient(app) as client:
        body = _call(client, headers, "database.kill_session", _kill_target(_PROD), arguments=_KILL_ARGS)
    assert body["status"] == "APPROVAL_REQUIRED"


def test_the_kill_switch_caps_every_write_at_recommend_only_but_reads_continue(tmp_path):
    app, headers = _clients(tmp_path, autonomy_yaml=_AUTONOMY_YAML.replace("enabled: true", "enabled: false"))
    with TestClient(app) as client:
        kill = _call(client, headers, "database.kill_session", _kill_target(_DEV), arguments=_KILL_ARGS)
        health = _call(client, headers, "database.get_health", _DEV)
    assert kill["failure_code"] == "AUTONOMY_NOT_PERMITTED"
    assert health["status"] == "EXECUTED"


def test_the_autonomous_principal_can_never_approve_anything(tmp_path):
    app, headers = _clients(tmp_path)
    with TestClient(app) as client:
        pending = _call(client, headers, "database.kill_session", _kill_target(_PROD), arguments=_KILL_ARGS)
        response = client.post(
            f"/v1/approvals/{pending['approval_id']}/approve",
            headers=headers,
            json={"channel": "autonomous", "channel_account_id": "numi-monitor"},
        )
        status = client.get(f"/v1/approvals/{pending['approval_id']}", headers=headers).json()["status"]
    assert response.status_code == 403
    assert status == "PENDING"


def test_a_human_approves_and_the_principal_then_executes(tmp_path):
    """Separation of duties holds: the principal requests, a DBA approves."""
    app, headers = _clients(tmp_path)
    with TestClient(app) as client:
        pending = _call(client, headers, "database.kill_session", _kill_target(_PROD), arguments=_KILL_ARGS)
        approved = client.post(
            f"/v1/approvals/{pending['approval_id']}/approve",
            headers=headers,
            json={"channel": "slack", "channel_account_id": "U_MOCK_L2"},
        )
        assert approved.status_code == 200, approved.text
        body = client.post(
            "/v1/tool-calls",
            headers=headers,
            json={
                "tool_id": "database.kill_session",
                "arguments": _KILL_ARGS,
                "target": _kill_target(_PROD),
                "reason": "test",
                "conversation_id": "monitor:test",
                "request_id": "req_database.kill_session_autonomous_",
                "channel": "autonomous",
                "channel_account_id": "numi-monitor",
                "approval_id": pending["approval_id"],
            },
        ).json()
    assert body["status"] == "EXECUTED", body


def test_interactive_dba_requests_are_unaffected_by_the_autonomy_policy(tmp_path):
    """create_index is level 1 for the principal (refused), but a DBA_L2
    person in development may still ask for it, and gets an approval card."""
    app, headers = _clients(tmp_path)
    with TestClient(app) as client:
        body = _call(
            client,
            headers,
            "database.create_index",
            {**_DEV, "database": "TestDatabase", "schema": "public", "object": "sample_table"},
            arguments=_CREATE_INDEX_ARGS,
            channel="slack",
            account="U_MOCK_L2",
        )
    assert body["status"] == "APPROVAL_REQUIRED", body


# --- incident + metric-sample API ------------------------------------------


def _incident(incident_id: str = "inc_1", fingerprint: str = "postgres-dev-02:BLOCKING_CHAIN") -> dict:
    return {
        "incident_id": incident_id,
        "server_id": "postgres-dev-02",
        "kind": "BLOCKING_CHAIN",
        "fingerprint": fingerprint,
        "severity": "MEDIUM",
        "title": "Blocking chain on postgres-dev-02",
        "summary": "2 sessions blocked",
        "evidence": {"chains": []},
        "detected_at": dt.datetime.now(dt.UTC).isoformat(),
    }


def test_incident_lifecycle_over_http(tmp_path):
    app, headers = _clients(tmp_path)
    with TestClient(app) as client:
        created = client.post("/v1/incidents", headers=headers, json=_incident()).json()
        assert created["status"] == "OPEN"
        assert created["state"] == "DETECTED"
        assert created["occurrences"] == 1

        again = client.post("/v1/incidents", headers=headers, json=_incident()).json()
        assert again["incident_id"] == "inc_1"
        assert len(client.get("/v1/incidents", headers=headers).json()) == 1

        found = client.get(
            "/v1/incidents",
            headers=headers,
            params={"open_only": "true", "fingerprint": "postgres-dev-02:BLOCKING_CHAIN"},
        ).json()
        assert [i["incident_id"] for i in found] == ["inc_1"]

        client.post(
            "/v1/incidents/inc_1/events",
            headers=headers,
            json={"event_type": "DETECTED", "payload": {"a": 1}},
        )
        client.patch(
            "/v1/incidents/inc_1", headers=headers, json={"occurrences": 3, "slack_thread_ts": "1.2"}
        )
        closed = client.patch("/v1/incidents/inc_1", headers=headers, json={"state": "RECOVERED"}).json()
        assert closed["status"] == "CLOSED"
        assert closed["resolved_at"] is not None
        assert closed["occurrences"] == 3
        assert closed["slack_thread_ts"] == "1.2"

        assert client.get("/v1/incidents", headers=headers, params={"open_only": "true"}).json() == []
        by_thread = client.get("/v1/incidents", headers=headers, params={"slack_thread_ts": "1.2"}).json()
        assert [i["incident_id"] for i in by_thread] == ["inc_1"]
        assert client.get("/v1/incidents", headers=headers, params={"slack_thread_ts": "9.9"}).json() == []
        events = client.get("/v1/incidents/inc_1/events", headers=headers).json()
        assert [e["event_type"] for e in events] == ["DETECTED"]
        assert client.get("/v1/incidents/missing", headers=headers).status_code == 404


def test_incident_endpoints_require_the_service_token(tmp_path):
    app, _headers = _clients(tmp_path)
    with TestClient(app) as client:
        assert client.get("/v1/incidents").status_code == 401
        assert client.post("/v1/incidents", json=_incident()).status_code == 401


def test_metric_samples_produce_a_baseline(tmp_path):
    app, headers = _clients(tmp_path)
    now = dt.datetime.now(dt.UTC)
    samples = [
        {
            "server_id": "s1",
            "metric": "connections",
            "value": v,
            "ts": (now - dt.timedelta(minutes=i)).isoformat(),
        }
        for i, v in enumerate([10, 12, 14])
    ]
    with TestClient(app) as client:
        client.post("/v1/metric-samples", headers=headers, json={"samples": samples})
        baseline = client.get(
            "/v1/metric-samples/baseline",
            headers=headers,
            params={"server_id": "s1", "metric": "connections"},
        ).json()
        empty = client.get(
            "/v1/metric-samples/baseline",
            headers=headers,
            params={"server_id": "s2", "metric": "connections"},
        ).json()
    assert baseline["count"] == 3
    assert baseline["mean"] == 12
    assert empty["count"] == 0


# --- the repo's own autonomy config ------------------------------------------


def test_the_shipped_autonomy_config_matches_the_agreed_levels():
    config = AutonomyConfig.load(REPO_ROOT / "config" / "autonomy.yaml")
    assert config is not None
    assert config.enabled is True
    assert config.principal_role.value == "DBA_L2"
    # Nothing is changed without a DBA's approval, in any environment.
    assert config.max_level == 2
    assert all(level <= 2 for tools in config.levels.values() for level in tools.values())
    assert config.levels["production"]["database.kill_session"] == 2
    assert config.kill_session.timer_wait_idle_environments == frozenset({"development"})
    for env in ("development", "uat", "production"):
        for tool in (
            "database.create_index",
            "database.modify_configuration",
            "database.restart_instance",
            "database.failover",
        ):
            assert config.levels[env][tool] <= 1, (env, tool)


def test_metric_trend_over_http(tmp_path):
    app, headers = _clients(tmp_path)
    now = dt.datetime.now(dt.UTC)
    samples = [
        {
            "server_id": "s1",
            "metric": "db_size_mb:app",
            "value": 1000 + 10 * h,
            "ts": (now - dt.timedelta(hours=10 - h)).isoformat(),
        }
        for h in range(11)
    ]
    with TestClient(app) as client:
        client.post("/v1/metric-samples", headers=headers, json={"samples": samples})
        trend = client.get(
            "/v1/metric-samples/trend",
            headers=headers,
            params={"server_id": "s1", "metric": "db_size_mb:app"},
        ).json()
    assert trend["count"] == 11
    assert abs(trend["slope_per_hour"] - 10) < 0.01
    assert trend["latest"] == 1100
