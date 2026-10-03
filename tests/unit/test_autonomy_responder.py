"""IncidentResponder (agent.autonomy.responder): each new incident gets one
read-only investigation, and its diagnosis lands on the incident and in its
Slack thread — without ever overwriting a state the monitor set meanwhile."""

from __future__ import annotations

import asyncio

import pytest

from numi.agent.autonomy.detectors import Detection, Signal, SignalKind
from numi.agent.autonomy.incidents import IncidentManager
from numi.agent.autonomy.probes import MonitoredServer
from numi.agent.autonomy.responder import IncidentResponder, format_diagnosis, problem_statement
from numi.agent.orchestrator import ScheduledSummary
from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.incident import IncidentState, IncidentUpdateRequest, IncidentView
from tests.unit.test_autonomy_incidents import FakeIncidentClient, FakeNotifier

_SERVER = MonitoredServer("postgres-dev-02", "postgresql", "development", 120)

_REPORT = (
    "Followed the 'Blocking / Locking Investigation' playbook.\n"
    "Summary: Session 100 has held an advisory lock idle in transaction for 5 minutes, blocking 2 sessions.\n"
    "Evidence: database.get_blocking_sessions: Completed.; a very long evidence trail\n"
    "Root Cause (Likely): An application transaction left open after its work finished.\n"
    "Recommended Action: Terminate session 100 after confirming its owner."
)


def _summary(**overrides) -> ScheduledSummary:
    base = dict(
        server_id="postgres-dev-02",
        environment="development",
        investigation_id="inv_1",
        status="ok",
        text=_REPORT,
        findings=("An application transaction left open.",),
        recommendations=("Terminate session 100.",),
    )
    base.update(overrides)
    return ScheduledSummary(**base)


class FakeOrchestrator:
    def __init__(self, summary: ScheduledSummary | None = None, *, before_return=None):
        self.calls: list[dict] = []
        self._summary = summary or _summary()
        self._before_return = before_return

    async def run_triggered_investigation(self, **kwargs):
        self.calls.append(kwargs)
        if self._before_return is not None:
            await self._before_return()
        return self._summary


def _signal(kind: SignalKind = SignalKind.BLOCKING_CHAIN) -> Signal:
    return Signal(
        kind=kind,
        server_id=_SERVER.server_id,
        severity="MEDIUM",
        title="Blocking chain on postgres-dev-02",
        summary="2 session(s) blocked; head blocker is session 100 (idle in transaction).",
        evidence={
            "chains": [
                {
                    "head_session_id": "100",
                    "head_state": "idle in transaction",
                    "blocked_session_ids": ["201", "202"],
                    "blocked_count": 2,
                    "max_blocked_seconds": 120,
                }
            ]
        },
    )


async def _open(client, notifier, kind=SignalKind.BLOCKING_CHAIN):
    manager = IncidentManager(tool_client=client, notifier=notifier, channel_id="C_INC")
    [incident] = await manager.process(
        _SERVER, Detection(signals=[_signal(kind)], evaluated=frozenset({kind}))
    )
    return manager, incident


@pytest.mark.asyncio
async def test_a_new_incident_is_investigated_read_only_with_its_playbook_and_diagnosed():
    """The signal here carries no idle-head evidence, so after the diagnosis
    there is nothing Numi may do itself: it escalates."""
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager, incident = await _open(client, notifier)
    orchestrator = FakeOrchestrator()
    responder = IncidentResponder(orchestrator=orchestrator, tool_client=client, incidents=manager)

    await responder.submit(incident, _SERVER)

    [call] = orchestrator.calls
    assert call["playbook_id"] == "blocking"
    assert call["channel"] == AUTONOMOUS_CHANNEL
    assert call["server_id"] == "postgres-dev-02"
    assert "Head blocker: session 100" in call["problem"]

    stored = client.incidents[incident.incident_id]
    assert stored.state == IncidentState.ESCALATED
    assert stored.investigation_id == "inv_1"
    assert "idle in transaction for 5 minutes" in stored.diagnosis
    events = [e for iid, e in client.events if iid == incident.incident_id]
    assert events == ["DETECTED", "INVESTIGATING", "DIAGNOSED", "NO_AUTOMATIC_REMEDIATION", "ESCALATED"]

    thread, text = notifier.posts[1]
    assert thread == "ts-1"
    assert text.startswith("🔎 **Diagnosis**")
    assert "**Root Cause (Likely):**" in text
    assert "a very long evidence trail" not in text  # the evidence trail stays on the record


@pytest.mark.asyncio
async def test_an_incident_closed_mid_investigation_stays_closed():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager, incident = await _open(client, notifier)

    async def monitor_recovers_it():
        await client.update_incident(
            incident.incident_id, IncidentUpdateRequest(state=IncidentState.RECOVERED)
        )

    responder = IncidentResponder(
        orchestrator=FakeOrchestrator(before_return=monitor_recovers_it),
        tool_client=client,
        incidents=manager,
    )
    await responder.submit(incident, _SERVER)

    stored = client.incidents[incident.incident_id]
    assert stored.state == IncidentState.RECOVERED
    assert stored.diagnosis  # kept for the record
    assert "already cleared" in notifier.posts[-1][1]


@pytest.mark.asyncio
async def test_unreachable_and_blind_incidents_are_not_investigated():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    orchestrator = FakeOrchestrator()
    for kind in (SignalKind.SERVER_UNREACHABLE, SignalKind.MONITORING_BLIND):
        manager, incident = await _open(client, notifier, kind)
        responder = IncidentResponder(orchestrator=orchestrator, tool_client=client, incidents=manager)
        assert responder.submit(incident, _SERVER) is None
    assert orchestrator.calls == []


@pytest.mark.asyncio
async def test_an_interrupted_investigation_is_resumed_and_a_duplicate_submit_is_ignored():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager, incident = await _open(client, notifier)
    await client.update_incident(
        incident.incident_id, IncidentUpdateRequest(state=IncidentState.INVESTIGATING)
    )
    gate = asyncio.Event()

    async def wait():
        await gate.wait()

    orchestrator = FakeOrchestrator(before_return=wait)
    responder = IncidentResponder(orchestrator=orchestrator, tool_client=client, incidents=manager)
    task = responder.submit(incident, _SERVER)
    assert responder.submit(incident, _SERVER) is None  # already being handled
    await asyncio.sleep(0)
    gate.set()
    await task

    assert len(orchestrator.calls) == 1
    assert client.incidents[incident.incident_id].state == IncidentState.ESCALATED
    events = [e for iid, e in client.events if iid == incident.incident_id]
    assert "INVESTIGATION_RESUMED" in events


@pytest.mark.asyncio
async def test_an_already_diagnosed_incident_is_not_investigated_again():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager, incident = await _open(client, notifier)
    await client.update_incident(incident.incident_id, IncidentUpdateRequest(state=IncidentState.DIAGNOSED))
    orchestrator = FakeOrchestrator()
    responder = IncidentResponder(orchestrator=orchestrator, tool_client=client, incidents=manager)
    await responder.submit(incident, _SERVER)
    assert orchestrator.calls == []


def test_a_failed_investigation_says_so_instead_of_pretending():
    text = format_diagnosis(_summary(status="error", error="no diagnostic call succeeded"))
    assert text == "I couldn't complete an investigation: no diagnostic call succeeded."


def test_a_dropped_write_proposal_is_reported_not_hidden():
    text = format_diagnosis(_summary(dropped_proposals=("database.kill_session",)))
    assert "`database.kill_session`" in text
    assert "investigations only read" in text


def test_the_problem_statement_carries_facts_not_instructions():
    incident = IncidentView(
        incident_id="inc_1",
        kind="BLOCKING_CHAIN",
        title="Blocking chain on postgres-dev-02",
        summary="2 sessions blocked.",
        evidence=_signal().evidence,
    )
    text = problem_statement(incident)
    assert text.startswith("Numi's monitor detected: Blocking chain on postgres-dev-02. 2 sessions blocked.")
    assert "Head blocker: session 100, idle in transaction" in text
    assert "unattended" not in text.lower()


def test_the_investigation_is_told_the_one_database_the_evidence_names():
    from numi.agent.autonomy.responder import incident_database
    from numi.common.models.incident import IncidentView

    def view(evidence):
        return IncidentView(incident_id="inc_d", kind="LONG_RUNNING_QUERY", evidence=evidence)

    assert incident_database(view({"queries": [{"database": "sample_app"}, {"database": "sample_app"}]})) == (
        "sample_app"
    )
    assert incident_database(view({"chains": [{"database_name": "TestDatabase"}]})) == "TestDatabase"
    assert incident_database(view({"queries": [{"database": "a"}, {"database": "b"}]})) is None
    assert incident_database(view({"queries": [{"database": None}]})) is None
    assert incident_database(view({})) is None


@pytest.mark.asyncio
async def test_a_triggered_investigation_receives_the_incidents_database():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = IncidentManager(tool_client=client, notifier=notifier, channel_id="C_INC")
    signal = _signal()
    signal.evidence["chains"][0]["database_name"] = "TestDatabase"
    [incident] = await manager.process(
        _SERVER,
        Detection(signals=[signal], evaluated=frozenset({SignalKind.BLOCKING_CHAIN})),
    )
    orchestrator = FakeOrchestrator()
    responder = IncidentResponder(orchestrator=orchestrator, tool_client=client, incidents=manager)

    await responder.submit(incident, _SERVER)

    [call] = orchestrator.calls
    assert call["database"] == "TestDatabase"
