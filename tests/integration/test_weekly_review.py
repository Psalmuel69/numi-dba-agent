"""Stage 5 / M5.4: the weekly review end to end — real Gateway (review
endpoint, incident store, approvals) and Execution service, canned engine,
no Slack prompt."""

from __future__ import annotations

import pytest

from numi.agent.autonomy.commands import diagnosis_feedback_command
from numi.agent.autonomy.probes import MonitoredServer
from numi.agent.autonomy.review import weekly_review
from numi.common.models.incident import IncidentState
from tests.integration.test_autonomy_end_to_end import _drain, _stack


class _ProposingLLM:
    def __init__(self):
        self.seen = ""

    async def propose_playbook_improvements(self, *, review_data):
        self.seen = review_data
        return "• Tighten the idle-head rule (policy question)."


@pytest.mark.asyncio
async def test_the_review_covers_open_work_approvals_measures_and_feedback():
    _gateway_app, tool_client, runtime, notifier = await _stack()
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

    fixed = incidents["postgres-local"]
    reply = await diagnosis_feedback_command(tool_client, fixed.incident_id, "right", "U_MOCK_L2")
    assert "root-cause accuracy" in reply

    data = await tool_client.autonomy_review(days=7)
    assert [i["server_id"] for i in data["open_incidents"]["items"]] == ["analytics-postgres-prod"]
    approvals = data["outstanding_approvals"]
    assert approvals["incidents_awaiting_approval"] == [incidents["analytics-postgres-prod"].incident_id]
    assert [c["tool_id"] for c in approvals["pending_cards"]] == ["database.kill_session"]
    rates = data["rates"]
    assert rates["incidents"] == 2
    assert rates["human_intervention_rate"] == 0.5  # the approval card
    assert rates["escalation_rate"] == 0.0
    assert rates["root_cause_accuracy"] == 1.0 and rates["diagnoses_judged"] == 1
    assert rates["policy_violations"] == 0
    assert data["metrics"]["autonomous_actions"] == 1
    [playbook] = [p for p in data["playbooks"] if p["diagnosis_right"]]
    assert playbook["incidents"] >= 1 and playbook["resolved"] >= 1

    llm = _ProposingLLM()
    text = await weekly_review(tool_client, monitor=runtime, llm=llm)
    for heading in (
        "Weekly review",
        "**Open now** — 1",
        "**Waiting on a human** — 1 pending approval card(s)",
        "**Backups**",
        "Root-cause accuracy: 1/1 (100%)",
        "**Playbook proposals** (suggestions only",
        "Tighten the idle-head rule",
    ):
        assert heading in text, (heading, text)
    assert "postgres-local:" in text  # a backup line per monitored server
    # The LLM gets the compact rollup only: no incident text or evidence.
    assert '"playbooks"' in llm.seen and "update accounts" not in llm.seen


@pytest.mark.asyncio
async def test_feedback_on_an_incident_without_a_diagnosis_is_refused():
    _gateway_app, tool_client, runtime, _ = await _stack(head_state="active")
    server = MonitoredServer("postgres-local", "postgresql", "development", 120)
    runtime.responder = None  # detect only: no investigation, so no diagnosis
    await runtime.run_cycle(server)
    [incident] = await tool_client.list_incidents()
    reply = await diagnosis_feedback_command(tool_client, incident.incident_id, "wrong", "U1")
    assert "no diagnosis yet" in reply
    assert "DIAGNOSIS_FEEDBACK" not in [
        e.event_type for e in await tool_client.incident_events(incident.incident_id)
    ]


@pytest.mark.asyncio
async def test_a_diagnosis_marked_wrong_drops_out_of_memory_and_right_brings_it_back():
    gateway_app, tool_client, runtime, _ = await _stack()
    server = MonitoredServer("postgres-local", "postgresql", "development", 120)
    runtime.responder.servers = {server.server_id: server}
    await runtime.run_cycle(server)
    await _drain(runtime)
    [incident] = await tool_client.list_incidents()
    state = gateway_app.state.gateway

    recalled = [e.investigation_id for e in await state.investigation_memory.recall("postgres-local")]
    assert incident.investigation_id in recalled

    await diagnosis_feedback_command(tool_client, incident.incident_id, "wrong", "U_MOCK_L2")
    assert await state.incident_store.investigations_marked_wrong() == {incident.investigation_id}
    recalled = [e.investigation_id for e in await state.investigation_memory.recall("postgres-local")]
    assert incident.investigation_id not in recalled

    await diagnosis_feedback_command(tool_client, incident.incident_id, "right", "U_MOCK_L2")
    recalled = [e.investigation_id for e in await state.investigation_memory.recall("postgres-local")]
    assert incident.investigation_id in recalled
