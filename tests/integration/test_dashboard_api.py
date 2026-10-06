"""§10 operational dashboard: the Gateway's read-only dashboard routes end to
end — real Gateway, Execution service and monitor, canned engine, no Slack.
One dev incident fixed unattended, one production incident waiting on an
approval card, then the overview and an incident's timeline as the dashboard
service reads them, and the token rules that keep the dashboard read-only."""

from __future__ import annotations

import json

import httpx
import pytest

from numi.agent.autonomy.probes import MonitoredServer
from numi.common.models.incident import IncidentState
from numi.common.service_auth import DASHBOARD_AUDIENCE, ServiceTokenIssuer
from tests.integration.test_autonomy_end_to_end import _drain, _stack


async def _scenario():
    gateway_app, tool_client, runtime, _ = await _stack()
    dev = MonitoredServer("postgres-local", "postgresql", "development", 120)
    prod = MonitoredServer("analytics-postgres-prod", "postgresql", "production", 120)
    runtime.responder.servers = {s.server_id: s for s in (dev, prod)}
    runtime.servers = [dev, prod]
    await runtime.run_cycle(dev)  # fixed unattended
    await runtime.run_cycle(prod)  # waits on an approval card
    await _drain(runtime)
    incidents = {i.server_id: i for i in await tool_client.list_incidents()}
    assert incidents["postgres-local"].state == IncidentState.RESOLVED
    assert incidents["analytics-postgres-prod"].state == IncidentState.AWAITING_APPROVAL
    settings = gateway_app.state.gateway.settings
    issuer = ServiceTokenIssuer(settings.service_jwt_secret, settings.service_jwt_issuer)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app), base_url="http://gateway")
    return client, issuer, incidents


def _dashboard(issuer) -> dict:
    return {"X-Service-Token": issuer.issue(service_name="dashboard", audience=DASHBOARD_AUDIENCE)}


@pytest.mark.asyncio
async def test_the_overview_shows_monitoring_incidents_approvals_investigations_and_actions():
    client, issuer, incidents = await _scenario()
    prod = incidents["analytics-postgres-prod"]

    response = await client.get("/v1/dashboard/overview", headers=_dashboard(issuer))

    assert response.status_code == 200
    data = response.json()
    summary = data["summary"]
    assert summary["open_incidents"] == 1
    assert summary["awaiting_approval"] == 1
    assert summary["resolved_24h"] == 1
    assert summary["escalated"] == 0
    assert summary["maintenance_open"] == 0 and summary["maintenance_needs_review"] == 0

    servers = {s["server_id"]: s for s in data["servers"]}
    assert servers["analytics-postgres-prod"]["status"] == "attention"
    assert servers["analytics-postgres-prod"]["open_incidents"] == 1
    assert servers["postgres-local"]["status"] == "ok"
    assert servers["postgres-local"]["metrics"]["blocked_sessions"] >= 0
    assert servers["postgres-local"]["last_probe_seconds"] is not None
    assert "connections" in servers["postgres-local"]["series"]
    assert all(s["server_id"] not in servers for s in data["unmonitored_servers"])

    [incident] = data["incidents"]
    assert incident["incident_id"] == prod.incident_id
    assert incident["state"] == "AWAITING_APPROVAL"
    [card] = data["approvals"]
    assert card["tool_id"] == "database.kill_session"
    assert card["incident_id"] == prod.incident_id
    assert card["expires_in_seconds"] > 0

    [action] = [a for a in data["executions"]["recent"] if a["server_id"] == "postgres-local"]
    assert action["tool_id"] == "database.kill_session"
    assert action["unattended"] is True and action["by_numi"] is True and action["actor"] == "Numi"
    assert data["executions"]["last_24h"]["unattended_actions"] == 1

    sources = {i["source"] for i in data["investigations"]["recent"] + data["investigations"]["active"]}
    assert sources == {"monitor"}
    assert {"DETECTED", "VERIFIED"} <= {a["event_type"] for a in data["activity"]}
    assert data["autonomy"]["configured"] is True and data["autonomy"]["breakers_open"] == []

    # Never a server's host or port.
    text = json.dumps(data)
    assert '"host"' not in text and '"port"' not in text


@pytest.mark.asyncio
async def test_an_incident_detail_is_its_timeline_diagnosis_and_proposed_action():
    client, issuer, incidents = await _scenario()
    prod = incidents["analytics-postgres-prod"]

    response = await client.get(f"/v1/dashboard/incidents/{prod.incident_id}", headers=_dashboard(issuer))

    assert response.status_code == 200
    detail = response.json()
    assert detail["state"] == "AWAITING_APPROVAL"
    assert detail["candidate_action"]["tool_id"] == "database.kill_session"
    assert detail["diagnosis"]
    assert [e["event_type"] for e in detail["events"]][:3] == ["DETECTED", "INVESTIGATING", "DIAGNOSED"]
    assert detail["investigation"]["investigation_id"] == prod.investigation_id

    for bad in ("inc_doesnotexist0000000000", "..%2F..%2Fv1%2Ftool-calls", "nope"):
        response = await client.get(f"/v1/dashboard/incidents/{bad}", headers=_dashboard(issuer))
        assert response.status_code == 404


@pytest.mark.asyncio
async def test_only_the_dashboards_token_opens_the_dashboard_and_it_opens_nothing_else():
    client, issuer, _ = await _scenario()
    agent = {"X-Service-Token": issuer.issue(service_name="agent", audience="numi-gateway")}

    assert (await client.get("/v1/dashboard/overview")).status_code == 401
    assert (await client.get("/v1/dashboard/overview", headers=agent)).status_code == 401
    # The dashboard's token is refused by every other Gateway route.
    assert (await client.get("/v1/incidents", headers=_dashboard(issuer))).status_code == 401
    refused = await client.post(
        "/v1/tool-calls",
        headers=_dashboard(issuer),
        json={"tool_id": "database.kill_session", "arguments": {}, "target": {}},
    )
    assert refused.status_code == 401
    # Read-only: the dashboard routes take no writes.
    assert (await client.post("/v1/dashboard/overview", headers=_dashboard(issuer))).status_code == 405


# --- the pages ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_audit_explorer_filters_pages_drills_down_exports_and_proves_integrity():
    from numi.gateway.domain.audit_chain import seal_pending

    client, issuer, incidents = await _scenario()
    h = _dashboard(issuer)

    default = (await client.get("/v1/dashboard/audit", headers=h)).json()
    everything = (await client.get("/v1/dashboard/audit?include_reads=true", headers=h)).json()
    assert 0 < default["total"] < everything["total"]  # routine reads hidden by default
    assert not any(
        r["event_type"] == "TOOL_CALL_EXECUTED" and r["tool_id"].startswith("database.get")
        for r in default["items"]
    )

    # A monitor's read is routine whatever its outcome (a failing probe is an incident of its own).
    assert not any(
        r["tool_id"].startswith("database.get") and r["channel"] == "autonomous" for r in default["items"]
    )
    kill = [
        r
        for r in default["items"]
        if r["tool_id"] == "database.kill_session" and r["event_type"] == "TOOL_CALL_EXECUTED"
    ]
    assert [r["server_id"] for r in kill] == ["postgres-local"]
    [executed] = kill
    assert executed["action"] == "End session"
    assert executed["execution"] == "EXECUTED" and executed["verification"] == "VERIFIED"
    assert executed["user"] == "Numi (autonomous)" and executed["channel"] == "autonomous"
    assert executed["environment"] == "development" and executed["risk_level"]

    requested = (await client.get("/v1/dashboard/audit?outcome=requested", headers=h)).json()["items"]
    assert [r["server_id"] for r in requested] == ["analytics-postgres-prod"]
    prod = (await client.get("/v1/dashboard/audit?environment=production", headers=h)).json()["items"]
    assert prod and all(r["environment"] == "production" for r in prod)
    assert (await client.get("/v1/dashboard/audit?user=numi", headers=h)).json()["total"] == default["total"]
    assert (await client.get("/v1/dashboard/audit?user=nobody-at-all", headers=h)).json()["total"] == 0
    assert (await client.get("/v1/dashboard/audit?q=analytics", headers=h)).json()["total"] >= 1
    paged = (await client.get("/v1/dashboard/audit?include_reads=true&page=2&page_size=5", headers=h)).json()
    assert paged["page"] == 2 and len(paged["items"]) == 5

    facets = (await client.get("/v1/dashboard/audit/facets", headers=h)).json()
    assert "autonomous" in facets["channels"] and any(
        u["name"] == "Numi (autonomous)" for u in facets["users"]
    )

    detail = (await client.get(f"/v1/dashboard/audit/{executed['audit_event_id']}", headers=h)).json()
    chain = [r["event_type"] for r in detail["chain"]]
    assert {"AUTONOMOUS_EXECUTION", "TOOL_CALL_EXECUTED", "AUTONOMOUS_ACTION_OUTCOME"} <= set(chain)
    assert (
        detail["event"]["incident_id"] == incidents["postgres-local"].incident_id
        or detail["event"]["request_id"]
    )

    csv_text = (await client.get("/v1/dashboard/audit/export.csv?outcome=executed", headers=h)).text
    lines = csv_text.strip().splitlines()
    assert lines[0].startswith("at,user,subject_id,channel,action")
    assert any("End session" in line for line in lines[1:])

    gateway_app = client._transport.app  # type: ignore[attr-defined]
    await seal_pending(gateway_app.state.gateway.db.session_factory)
    from numi.gateway.api.routers import dashboard as router_module

    router_module._integrity.clear()
    integrity = (await client.get("/v1/dashboard/audit/integrity", headers=h)).json()
    assert (
        integrity["intact"] is True
        and integrity["sealed"] == everything["total"]
        and integrity["unsealed"] == 0
    )

    for bad in ("nope", "aud_..%2F..", "aud_x;1"):
        assert (await client.get(f"/v1/dashboard/audit/{bad}", headers=h)).status_code == 404
    assert (await client.get("/v1/dashboard/audit?risk=WHATEVER", headers=h)).status_code == 422


@pytest.mark.asyncio
async def test_metrics_incidents_servers_approvals_search_and_policies():
    client, issuer, incidents = await _scenario()
    h = _dashboard(issuer)

    series = (await client.get("/v1/dashboard/metrics?metric=connections&hours=6", headers=h)).json()
    assert set(series["series"]) == {"postgres-local", "analytics-postgres-prod"}
    assert (await client.get("/v1/dashboard/metrics?metric=password&hours=6", headers=h)).status_code == 422
    assert (
        await client.get("/v1/dashboard/metrics?metric=connections&hours=5", headers=h)
    ).status_code == 422
    only_prod = (
        await client.get("/v1/dashboard/metrics?metric=connections&hours=6&environment=production", headers=h)
    ).json()
    assert set(only_prod["series"]) == {"analytics-postgres-prod"}

    timeline = (await client.get("/v1/dashboard/incident-timeline?hours=6", headers=h)).json()
    assert len(timeline["buckets"]) == 24
    last = timeline["buckets"][-1]
    assert sum(last[p] for p in ("P1", "P2", "P3", "P4")) == 1  # the production incident still open

    open_ = (await client.get("/v1/dashboard/incidents?status=open", headers=h)).json()
    closed = (await client.get("/v1/dashboard/incidents?status=closed", headers=h)).json()
    assert [i["server_id"] for i in open_["items"]] == ["analytics-postgres-prod"]
    assert [i["server_id"] for i in closed["items"]] == ["postgres-local"]

    servers = (await client.get("/v1/dashboard/servers?environment=development", headers=h)).json()
    assert [s["server_id"] for s in servers["servers"]] == ["postgres-local"]
    assert isinstance(servers["storage"], list)

    approvals = (await client.get("/v1/dashboard/approvals", headers=h)).json()
    [pending] = approvals["pending"]
    assert pending["tool_id"] == "database.kill_session" and pending["environment"] == "production"

    found = (await client.get("/v1/dashboard/search?q=analytics", headers=h)).json()
    assert any(s["server_id"] == "analytics-postgres-prod" for s in found["servers"])
    assert any(
        i["incident_id"] == incidents["analytics-postgres-prod"].incident_id for i in found["incidents"]
    )

    policies = (await client.get("/v1/dashboard/policies", headers=h)).json()
    assert policies["environments"]["production"]["database.kill_session"]
    assert policies["autonomy"]["levels"]

    prod = (await client.get("/v1/dashboard/overview?environment=production", headers=h)).json()
    assert [s["server_id"] for s in prod["servers"]] == ["analytics-postgres-prod"]
    assert prod["health"] == {"warning": 1} or prod["health"] == {"critical": 1}
    assert prod["problems"]["blocking_chains"] == 1
