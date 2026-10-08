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


@pytest.mark.asyncio
async def test_the_report_card_shows_numis_unattended_work_breakers_refusals_and_approvals():
    import datetime as dt

    from numi.gateway.domain.audit import AuditLog
    from numi.gateway.infrastructure.db.models import ApprovalRecord

    client, issuer, incidents = await _scenario()
    h = _dashboard(issuer)
    dev = incidents["postgres-local"]
    gateway = client._transport.app.state.gateway  # type: ignore[attr-defined]
    config = gateway.autonomy
    now = dt.datetime.now(dt.UTC)
    target = {"environment": "development", "instance": "postgres-local", "session_id": "9"}

    async with gateway.db.session() as session:
        audit = AuditLog(session)
        # The gate refused an action: the reason comes from the incident's timeline.
        await audit.record(
            event_type="TOOL_CALL_DENIED",
            correlation_ids={"request_id": f"{dev.incident_id}:kill-9"},
            actor_subject_id=config.principal_subject_id,
            channel="autonomous",
            tool_id="database.kill_session",
            target=target,
            error_code="AUTONOMY_NOT_PERMITTED",
        )
        # Maintenance refusals: the item's note is the reason only while the
        # item is still refused, not after a later retry overwrote it.
        for item_id in ("i1", "i2"):
            await audit.record(
                event_type="TOOL_CALL_DENIED",
                correlation_ids={"request_id": f"{dev.incident_id}:{item_id}"},
                actor_subject_id=config.principal_subject_id,
                channel="autonomous",
                tool_id="database.update_statistics",
                target={"environment": "development", "instance": "postgres-local", "database": "app"},
                error_code="AUTONOMY_NOT_PERMITTED",
            )
        # Enough unresolved outcomes in a row to open the breaker.
        for i in range(config.breaker_failure_threshold):
            await audit.record(
                event_type="AUTONOMOUS_ACTION_OUTCOME",
                correlation_ids={
                    "request_id": f"{dev.incident_id}:kill-{20 + i}",
                    "server_id": "postgres-local",
                },
                actor_subject_id=config.principal_subject_id,
                channel="autonomous",
                tool_id="database.kill_session",
                execution_result="UNRESOLVED",
            )
        # An approval Numi asked for that nobody answered in time.
        session.add(
            ApprovalRecord(
                approval_id="appr_expiredreportcard01",
                request_id=f"{dev.incident_id}:kill-30",
                actor_subject_id=config.principal_subject_id,
                tool_id="database.kill_session",
                tool_version="1",
                target=target,
                normalized_arguments={},
                risk={"risk_level": "HIGH"},
                policy={},
                action_hash="x",
                requires_dual_approval=False,
                status="PENDING",
                created_at=now - dt.timedelta(hours=2),
                expires_at=now - dt.timedelta(hours=2) + dt.timedelta(minutes=10),
            )
        )
        await session.commit()
    store = gateway.incident_store
    await store.update(
        dev.incident_id,
        evidence={
            "items": [
                {
                    "id": "i1",
                    "status": "refused",
                    "note": "Numi won't run this maintenance on public.t: outside its window.",
                },
                {"id": "i2", "status": "done", "note": "verified"},
            ]
        },
    )
    await store.append_event(
        dev.incident_id,
        "ACTION_REFUSED",
        {
            "request_id": f"{dev.incident_id}:kill-9",
            "failure_code": "AUTONOMY_NOT_PERMITTED",
            "message": "Numi's circuit breaker for postgres-local is open: 3 of its recent actions failed.",
        },
    )
    for _ in range(2):  # sighted twice, listed once
        await store.append_event(
            dev.incident_id, "REPEATING_AFTER_FIX", {"earlier_fixes": ["inc_a", "inc_b"]}
        )

    card = (await client.get("/v1/dashboard/report-card?days=7", headers=h)).json()

    assert card["autonomy"]["configured"] is True and card["window_days"] == 7
    headline = card["headline"]
    assert headline["actions"] == 1
    assert headline["by_tool"] == [{"tool_id": "database.kill_session", "count": 1}]
    assert headline["outcomes"] == {"verified": 1, "unresolved": 0, "failed": 0, "unchecked": 0}
    assert headline["confirmed_rate"] == 1.0

    [action] = card["actions"]
    assert action["server_id"] == "postgres-local" and action["environment"] == "development"
    assert action["incident_id"] == dev.incident_id and action["outcome"] == "verified"
    assert action["checked_after_seconds"] is not None
    # Its row opens the audit drill-down, which shows the whole chain.
    detail = (await client.get(f"/v1/dashboard/audit/{action['audit_event_id']}", headers=h)).json()
    assert detail["event"]["event_type"] == "TOOL_CALL_EXECUTED"

    assert len(card["daily"]["buckets"]) == 7
    assert sum(b["verified"] for b in card["daily"]["buckets"]) == 1

    # Only servers Numi acted on (or failed on) in the window.
    [breaker] = card["breakers"]["servers"]
    assert breaker["server_id"] == "postgres-local" and breaker["actions"] == 1
    assert breaker["open"] is True and breaker["open_until"]
    assert breaker["failures"] == breaker["recent_failures"] == config.breaker_failure_threshold
    assert [t["server_id"] for t in card["breakers"]["trips"]] == ["postgres-local"]

    held = card["held_back"]
    reasons = {i["reason"]: i for i in held["items"]}
    assert reasons["Circuit breaker open"]["tool_id"] == "database.kill_session"
    assert "circuit breaker" in reasons["Circuit breaker open"]["detail"]
    assert reasons["Came back after earlier fixes"]["incident_id"] == dev.incident_id
    assert "2 earlier fixes" in reasons["Came back after earlier fixes"]["detail"]
    maintenance = {
        i["detail"] for i in held["items"] if i["tool_id"] == "database.update_statistics"
    }
    assert maintenance == {"Numi won't run this maintenance on public.t: outside its window.", None}
    assert sum(r["count"] for r in held["by_reason"]) == len(held["items"]) == 4

    approvals = card["approvals"]
    assert approvals["counts"]["expired"] == 1 and approvals["counts"]["pending"] == 1
    assert approvals["counts"]["requested"] == 2
    [expired] = approvals["expired"]
    assert expired["approval_id"] == "appr_expiredreportcard01" and expired["incident_id"] == dev.incident_id
    assert headline["approvals_expired"] == 1 and headline["held_back"] == 4

    prod = (await client.get("/v1/dashboard/report-card?days=7&environment=production", headers=h)).json()
    assert prod["headline"]["actions"] == 0 and prod["held_back"]["items"] == []
    assert prod["breakers"] == {"servers": [], "trips": []}
    assert prod["approvals"]["counts"] == {
        "requested": 1,
        "approved": 0,
        "rejected": 0,
        "expired": 0,
        "pending": 1,
    }

    assert (await client.get("/v1/dashboard/report-card?days=5", headers=h)).status_code == 422
    assert (await client.get("/v1/dashboard/report-card?environment=moon", headers=h)).status_code == 422


@pytest.mark.asyncio
async def test_a_database_offline_on_purpose_is_shown_as_such_and_never_counted_as_failed():
    from numi.gateway.domain.audit import AuditLog

    client, issuer, _ = await _scenario()
    h = _dashboard(issuer)
    gateway = client._transport.app.state.gateway  # type: ignore[attr-defined]
    overview = "/v1/dashboard/overview"
    before = (await client.get(overview, headers=h)).json()["problems"]["failed_executions_24h"]
    async with gateway.db.session() as session:
        await AuditLog(session).record(
            event_type="TOOL_CALL_DENIED",
            correlation_ids={"request_id": "req_offline"},
            actor_subject_id="dev-sub-l2-002",
            channel="dev",
            tool_id="database.get_health",
            target={"environment": "development", "instance": "postgres-local", "database": "archive"},
            error_code="DATABASE_OFFLINE",
        )
        await session.commit()

    refused = (await client.get("/v1/dashboard/audit?outcome=refused&q=archive", headers=h)).json()["items"]
    assert [r["execution"] for r in refused] == ["DATABASE_OFFLINE"]
    after = (await client.get(overview, headers=h)).json()["problems"]["failed_executions_24h"]
    assert after == before


@pytest.mark.asyncio
async def test_the_incident_timeline_has_each_incident_from_detection_to_recovery():
    client, issuer, incidents = await _scenario()
    h = _dashboard(issuer)
    spans = (await client.get("/v1/dashboard/incident-spans?hours=24", headers=h)).json()
    by_server = {i["server_id"]: i for i in spans["items"]}
    fixed, waiting = by_server["postgres-local"], by_server["analytics-postgres-prod"]
    assert fixed["incident_id"] == incidents["postgres-local"].incident_id
    assert fixed["open"] is False and fixed["end"] and fixed["start"] <= fixed["end"]
    assert waiting["open"] is True and waiting["end"] is None
    # Worst priority first: the production incident outranks the dev one.
    assert spans["servers"][0] == "analytics-postgres-prod"
    assert spans["start"] < spans["end"]
    dev_url = "/v1/dashboard/incident-spans?hours=24&environment=development"
    only_dev = (await client.get(dev_url, headers=h)).json()
    assert [i["server_id"] for i in only_dev["items"]] == ["postgres-local"]
    assert (await client.get("/v1/dashboard/incident-spans?hours=5", headers=h)).status_code == 422


@pytest.mark.asyncio
async def test_the_investigations_page_shows_every_check_each_rejected_draft_and_the_conclusion():
    """Chat shows only the result. The Agent records the working on the
    investigation's timeline, and the Investigations page is where a DBA
    reads it: every check and how it went, the rejected drafts, the
    conclusion."""
    from numi.agent.tool_client import ToolClient
    from numi.common.ids import new_id
    from numi.common.models.investigation import (
        InvestigationCreateRequest,
        InvestigationEventCreateRequest,
        InvestigationUpdateRequest,
    )

    client, issuer, incidents = await _scenario()
    h = _dashboard(issuer)
    gateway_app = client._transport.app  # type: ignore[attr-defined]
    agent = ToolClient("http://gateway", issuer, transport=httpx.ASGITransport(app=gateway_app))
    inv = new_id("inv")
    await agent.create_investigation(
        InvestigationCreateRequest(
            investigation_id=inv,
            conversation_id="slack:T1:C1:1700000000.000100",
            user_subject_id="dev-sub-l2-002",
            server_id="postgres-local",
            environment="development",
            target={"instance": "postgres-local", "database": "orders"},
            problem="Why is the orders database slow?\nIt started at noon.",
        )
    )
    rows = [{"query": f"select {i}", "calls": i} for i in range(25)]
    result = {"columns": ["query", "calls"], "rows": rows}
    top_queries = {"tool_id": "database.get_top_queries", "result": result}
    await agent.update_investigation(
        inv,
        InvestigationUpdateRequest(
            status="CONCLUDED_NO_ACTION",
            actions=[top_queries],
            evidence=[
                "database.get_top_queries: Completed.",
                "database.get_health failed: Could not connect.",
                "(a draft conclusion naming orders_archive was rejected — not found in any evidence)",
            ],
            findings=["A missing index on orders.customer_id."],
        ),
    )
    on = {"server_id": "postgres-local", "database": "orders"}
    health, top = {"tool_id": "database.get_health", **on}, {"tool_id": "database.get_top_queries", **on}
    for event_type, payload in [
        ("ASKED", {"message": "orders db is crawling since noon, why?"}),
        ("TOOL_CALLED", {**health, "status": "FAILED", "failure_code": "DATABASE_UNAVAILABLE",
                         "message": "Could not connect.", "duration_ms": 40}),
        # A re-check keeps no result of its own: it mustn't take the next call's.
        ("TOOL_CALLED", {**top, "status": "EXECUTED", "recheck": True}),
        ("TOOL_CALLED", {**top, "status": "EXECUTED", "row_count": 25, "duration_ms": 120,
                         "reason": "Find the heaviest queries"}),
        ("DRAFT_REJECTED", {"check": "grounding", "summary": "orders_archive is being scanned.",
                            "reason": "It named orders_archive, which no evidence mentions."}),
        ("CONCLUDED", {"summary": "Slow because of a missing index.",
                       "root_cause": "A missing index on orders.customer_id.", "confidence": "high",
                       "recommendation": "Create the index.", "verification": None}),
    ]:
        event = InvestigationEventCreateRequest(event_type=event_type, payload=payload)
        await agent.append_investigation_event(inv, event)

    listing = (await client.get("/v1/dashboard/investigations?hours=24", headers=h)).json()
    by_id = {i["investigation_id"]: i for i in listing["items"]}
    item = by_id[inv]
    assert item["source"] == "chat" and item["user"]
    assert item["problem_line"] == "orders db is crawling since noon, why?"  # the DBA's words
    assert item["conclusion_line"] == "Slow because of a missing index."
    assert (item["checks"], item["failed_checks"], item["drafts_rejected"]) == (3, 1, 1)
    # The monitor's own investigations are listed too.
    assert incidents["postgres-local"].investigation_id in by_id
    assert by_id[incidents["postgres-local"].investigation_id]["source"] == "monitor"

    only_chat = (await client.get("/v1/dashboard/investigations?hours=24&source=chat", headers=h)).json()
    assert [i["investigation_id"] for i in only_chat["items"]] == [inv]
    found = (await client.get("/v1/dashboard/investigations?hours=24&q=orders database", headers=h)).json()
    assert [i["investigation_id"] for i in found["items"]] == [inv]
    concluded = (await client.get("/v1/dashboard/investigations?hours=24&status=concluded", headers=h)).json()
    assert inv in {i["investigation_id"] for i in concluded["items"]}

    detail = (await client.get(f"/v1/dashboard/investigations/{inv}", headers=h)).json()
    assert detail["problem"] == "orders db is crawling since noon, why?"
    assert detail["understood_as"] == "Why is the orders database slow?\nIt started at noon."
    assert detail["database"] == "orders"
    # Only what the checks table doesn't already say.
    assert detail["evidence"] == ["database.get_health failed: Could not connect."]
    assert detail["conclusion"] == {
        "summary": "Slow because of a missing index.",
        "root_cause": "A missing index on orders.customer_id.",
        "confidence": "high",
        "recommendation": "Create the index.",
        "verification": None,
    }
    failed, recheck, ok = detail["tools"]
    assert failed["status"] == "FAILED" and failed["message"] == "Could not connect."
    assert failed["result"] is None
    assert recheck["recheck"] is True and recheck["result"] is None
    assert ok["status"] == "EXECUTED" and ok["reason"] == "Find the heaviest queries"
    assert ok["result"]["columns"] == ["query", "calls"]
    assert len(ok["result"]["rows"]) == 20 and ok["result"]["truncated"] is True
    [draft] = detail["drafts"]
    assert draft["check"] == "grounding" and "orders_archive" in draft["reason"]

    for bad in ("inv_doesnotexist0000000000", "..%2F..%2Fv1%2Ftool-calls", "nope"):
        assert (await client.get(f"/v1/dashboard/investigations/{bad}", headers=h)).status_code == 404
    assert (await client.get("/v1/dashboard/investigations?source=email", headers=h)).status_code == 422
    assert (await client.get("/v1/dashboard/investigations", headers={})).status_code in (401, 403)
