"""Stage 5 / M5.1: incident priority, correlation into groups, most-urgent-
first handling under resource limits, and the safe P1 @here."""

from __future__ import annotations

import asyncio

import pytest

from numi.agent.autonomy.commands import incidents_command
from numi.agent.autonomy.detectors import Detection, Signal, SignalKind
from numi.agent.autonomy.incidents import IncidentManager
from numi.agent.autonomy.priority import most_urgent, priority_for, rank
from numi.agent.autonomy.probes import MonitoredServer
from numi.agent.autonomy.responder import IncidentResponder, PrioritySlots, problem_statement
from numi.channels.slack.blocks import to_slack_mrkdwn
from numi.common.models.incident import IncidentState, IncidentView
from tests.unit.test_autonomy_incidents import FakeIncidentClient, FakeNotifier
from tests.unit.test_autonomy_responder import FakeOrchestrator

DEV = MonitoredServer("postgres-dev-02", "postgresql", "development", 120, criticality="low")
DEV_MSSQL = MonitoredServer("sqlserver-dev-01", "sqlserver", "development", 120, criticality="low")
PROD = MonitoredServer(
    "analytics-postgres-prod",
    "postgresql",
    "production",
    120,
    criticality="high",
    classification="restricted",
)


def _signal(server, kind=SignalKind.BLOCKING_CHAIN, severity="MEDIUM", evidence=None) -> Signal:
    return Signal(
        kind=kind,
        server_id=server.server_id,
        severity=severity,
        title=f"{kind.value} on {server.server_id}",
        summary="summary",
        evidence=evidence or {},
    )


def _fired(signal) -> Detection:
    return Detection(signals=[signal], evaluated=frozenset({signal.kind}))


def _manager(client, notifier=None, servers=()):
    manager = IncidentManager(tool_client=client, notifier=notifier, channel_id="C_INC")
    manager.servers = {s.server_id: s for s in servers}
    return manager


# --- priority -------------------------------------------------------------------


def test_priority_reflects_severity_environment_and_business_impact():
    assert priority_for(severity="HIGH", server=PROD, evidence={}) == "P1"  # 3+2+1+1
    assert priority_for(severity="MEDIUM", server=DEV, evidence={}) == "P4"  # 2-1
    assert priority_for(severity="CRITICAL", server=PROD, evidence={}) == "P1"
    assert priority_for(severity="MEDIUM", server=PROD, evidence={}) == "P2"  # 2+2+1+1
    standard_uat = MonitoredServer("u", "postgresql", "uat", 120)
    assert priority_for(severity="MEDIUM", server=standard_uat, evidence={}) == "P3"  # 2+1
    # A wide blast radius adds one.
    assert priority_for(severity="HIGH", server=DEV, evidence={"total_blocked_sessions": 12}) == "P3"
    assert priority_for(severity="MEDIUM", server=DEV, evidence={"utilization_pct": 97}) == "P4"


def test_rank_and_most_urgent():
    assert rank("P1") < rank("P4") < rank(None)
    assert most_urgent("P3", None, "P2") == "P2"
    assert most_urgent() == "P4"


@pytest.mark.asyncio
async def test_a_p1_incident_is_labelled_and_pings_the_channel_but_p4_does_not():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier, servers=(PROD, DEV))
    [prod] = await manager.process(PROD, _fired(_signal(PROD, severity="HIGH")))
    [dev] = await manager.process(DEV, _fired(_signal(DEV)))

    assert prod.priority == "P1" and dev.priority == "P4"
    assert notifier.posts[0][1].startswith("🚨 **[P1]")
    assert notifier.mentions[0] == "here"
    assert notifier.posts[1][1].startswith("🚨 **[P4]")
    assert notifier.mentions[1] == ""


@pytest.mark.asyncio
async def test_a_priority_rise_on_a_later_sighting_is_posted_and_p1_pings():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier, servers=(PROD,))
    [incident] = await manager.process(PROD, _fired(_signal(PROD, severity="LOW")))
    assert incident.priority == "P2"  # 1+2+1+1

    await manager.process(PROD, _fired(_signal(PROD, severity="HIGH")))

    stored = client.incidents[incident.incident_id]
    assert stored.priority == "P1"
    assert (incident.incident_id, "PRIORITY_RAISED") in client.events
    assert "Priority raised from P2 to **P1**" in notifier.posts[-1][1]
    assert notifier.mentions[-1] == "here"


# --- correlation ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_same_shared_cause_kind_on_two_servers_is_grouped():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier, servers=(DEV_MSSQL, PROD))
    [first] = await manager.process(DEV_MSSQL, _fired(_signal(DEV_MSSQL, SignalKind.CONNECTION_SPIKE)))
    [second] = await manager.process(PROD, _fired(_signal(PROD, SignalKind.CONNECTION_SPIKE)))

    group = {client.incidents[i.incident_id].group_id for i in (first, second)}
    assert group == {first.incident_id}  # the earliest member names the group
    assert any("Correlated incidents" in text for _, text in notifier.posts)
    assert (second.incident_id, "CORRELATED") in client.events


@pytest.mark.asyncio
async def test_unrelated_blocking_chains_at_the_same_time_stay_separate():
    client = FakeIncidentClient()
    manager = _manager(client, FakeNotifier(), servers=(DEV, DEV_MSSQL))
    [a] = await manager.process(DEV, _fired(_signal(DEV)))
    [b] = await manager.process(DEV_MSSQL, _fired(_signal(DEV_MSSQL)))
    assert client.incidents[a.incident_id].group_id is None
    assert client.incidents[b.incident_id].group_id is None


@pytest.mark.asyncio
async def test_related_servers_are_grouped_for_any_kind_and_a_third_member_joins():
    related_dev = MonitoredServer(
        "postgres-dev-02", "postgresql", "development", 120, related_servers=("sqlserver-dev-01",)
    )
    third = MonitoredServer("kika-prod", "postgresql", "production", 300)
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier, servers=(related_dev, DEV_MSSQL, third))
    [a] = await manager.process(related_dev, _fired(_signal(related_dev)))
    [b] = await manager.process(DEV_MSSQL, _fired(_signal(DEV_MSSQL)))
    assert client.incidents[a.incident_id].group_id == a.incident_id
    assert client.incidents[b.incident_id].group_id == a.incident_id

    # kika-prod is related to neither and has a different kind: not grouped.
    [c] = await manager.process(third, _fired(_signal(third, SignalKind.REPLICATION_LAG)))
    assert client.incidents[c.incident_id].group_id is None


@pytest.mark.asyncio
async def test_a_grouped_investigation_is_told_about_its_peers():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier, servers=(DEV_MSSQL, PROD))
    await manager.process(DEV_MSSQL, _fired(_signal(DEV_MSSQL, SignalKind.CONNECTION_SPIKE)))
    [second] = await manager.process(PROD, _fired(_signal(PROD, SignalKind.CONNECTION_SPIKE)))
    orchestrator = FakeOrchestrator()
    responder = IncidentResponder(orchestrator=orchestrator, tool_client=client, incidents=manager)

    await responder.submit(client.incidents[second.incident_id], PROD)

    problem = orchestrator.calls[0]["problem"]
    assert "At the same time, on related servers" in problem
    assert "CONNECTION_SPIKE on sqlserver-dev-01" in problem


def test_problem_statement_without_peers_is_unchanged():
    incident = IncidentView(incident_id="i", kind="BLOCKING_CHAIN", title="T", summary="S")
    assert "At the same time" not in problem_statement(incident)


# --- resource limits ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_priority_slots_serve_the_most_urgent_waiter_first():
    slots = PrioritySlots(1)
    await slots.acquire(4)  # held
    order: list[str] = []

    async def wait(label, urgency):
        await slots.acquire(urgency)
        order.append(label)
        slots.release()

    p4 = asyncio.create_task(wait("P4", 4))
    await asyncio.sleep(0)
    p1 = asyncio.create_task(wait("P1", 1))
    await asyncio.sleep(0)
    slots.release()
    await asyncio.gather(p4, p1)
    assert order == ["P1", "P4"]


@pytest.mark.asyncio
async def test_over_the_hourly_budget_an_incident_is_handled_without_an_ai_diagnosis():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier, servers=(DEV, DEV_MSSQL))
    [a] = await manager.process(DEV, _fired(_signal(DEV)))
    [b] = await manager.process(DEV_MSSQL, _fired(_signal(DEV_MSSQL)))
    orchestrator = FakeOrchestrator()
    responder = IncidentResponder(
        orchestrator=orchestrator, tool_client=client, incidents=manager, investigations_per_hour=1
    )

    await responder.submit(client.incidents[a.incident_id], DEV)
    await responder.submit(client.incidents[b.incident_id], DEV_MSSQL)

    assert len(orchestrator.calls) == 1
    assert (b.incident_id, "INVESTIGATION_DEFERRED") in client.events
    deferred = client.incidents[b.incident_id]
    assert "investigation budget" in deferred.diagnosis
    # It still went on to the act step (here: nothing safe to do, so escalated).
    assert deferred.state == IncidentState.ESCALATED


@pytest.mark.asyncio
async def test_incidents_listing_is_most_urgent_first():
    client = FakeIncidentClient()
    manager = _manager(client, FakeNotifier(), servers=(DEV, PROD))
    await manager.process(DEV, _fired(_signal(DEV)))
    await manager.process(PROD, _fired(_signal(PROD, severity="HIGH")))
    text = await incidents_command(client)
    assert text.index("**[P1]**") < text.index("**[P4]**")


# --- the P1 mention is the only way to ping ------------------------------------------


def test_broadcast_mentions_in_any_rendered_text_are_removed():
    text = "Hi <!channel> and <!here|here>, also <!everyone> and <!subteam^S0123|dbas> — `<!here>`"
    rendered = to_slack_mrkdwn(text)
    for mention in ("<!channel>", "<!here|here>", "<!everyone>", "<!subteam^S0123|dbas>"):
        assert mention not in rendered
    assert "<!here>" not in rendered


@pytest.mark.asyncio
async def test_the_sender_adds_here_only_when_asked(monkeypatch):
    from numi.channels.slack import sender as sender_module

    sent = []

    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"ok": True, "ts": "1.1"}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, path, headers=None, json=None):
            sent.append(json)
            return _Response()

    monkeypatch.setattr(sender_module.httpx, "AsyncClient", _Client)
    slack = sender_module.SlackMessageSender("xoxb-test")
    await slack.post_message("C1", "P1 incident <!channel>", [{"type": "section"}], mention="here")
    await slack.post_message("C1", "P4 incident", [{"type": "section"}])

    assert sent[0]["text"].startswith("<!here> ")
    assert "<!channel>" not in sent[0]["text"]
    assert sent[0]["blocks"][0]["text"]["text"] == "<!here>"
    assert "<!here>" not in sent[1]["text"]
    assert sent[1]["blocks"] == [{"type": "section"}]
