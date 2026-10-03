"""The responder's act → verify → report path, and a DBA's decision on an
incident's approval card (agent.autonomy.responder / remediations)."""

from __future__ import annotations

import pytest

from numi.agent.autonomy.detectors import Detection, Signal, SignalKind
from numi.agent.autonomy.incidents import IncidentManager
from numi.agent.autonomy.probes import MonitoredServer
from numi.agent.autonomy.remediations import propose
from numi.agent.autonomy.responder import IncidentResponder
from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.incident import IncidentState, IncidentUpdateRequest, IncidentView
from numi.common.models.tool import ToolCallResponse, ToolCallStatus
from tests.unit.test_autonomy_incidents import FakeIncidentClient, FakeNotifier
from tests.unit.test_autonomy_responder import FakeOrchestrator

DEV = MonitoredServer("postgres-dev-02", "postgresql", "development", 120)
PROD = MonitoredServer("analytics-postgres-prod", "postgresql", "production", 120)


def _chain(state: str = "idle in transaction", idle: bool = True) -> dict:
    return {
        "head_session_id": "100",
        "head_state": state,
        "head_is_idle": idle,
        "database_name": "TestDatabase",
        "blocked_session_ids": ["201", "202"],
        "blocked_count": 2,
        "max_blocked_seconds": 120,
    }


def _signal(server: MonitoredServer, chain: dict | None = None) -> Signal:
    return Signal(
        kind=SignalKind.BLOCKING_CHAIN,
        server_id=server.server_id,
        severity="MEDIUM",
        title=f"Blocking chain on {server.server_id}",
        summary="2 sessions blocked.",
        evidence={"chains": [chain or _chain()]},
    )


def _executed(rows=None) -> ToolCallResponse:
    return ToolCallResponse(status=ToolCallStatus.EXECUTED, result={"rows": rows or []}, message="Completed.")


class ActingClient(FakeIncidentClient):
    """Incident store plus a scripted Gateway: `actions` answers each write
    in turn; blocking reads return `blocking_rows`."""

    def __init__(self, actions: list[ToolCallResponse], blocking_rows: list[dict] | None = None):
        super().__init__()
        self.actions = list(actions)
        self.blocking_rows = blocking_rows or []
        self.writes: list = []
        self.outcomes: list[dict] = []
        self.decisions: list[tuple] = []
        self.approve_status = "APPROVED"

    async def submit(self, request):
        if request.tool_id == "database.get_blocking_sessions":
            return _executed(self.blocking_rows)
        self.writes.append(request)
        return self.actions.pop(0)

    async def record_autonomy_outcome(self, **kwargs):
        self.outcomes.append(kwargs)

    async def approve(self, approval_id, channel, channel_account_id):
        self.decisions.append(("approve", approval_id, channel, channel_account_id))
        return {"approval_id": approval_id, "status": self.approve_status}

    async def reject(self, approval_id, channel, channel_account_id):
        self.decisions.append(("reject", approval_id, channel, channel_account_id))
        return {"approval_id": approval_id, "status": "REJECTED"}


async def _responder(client, server, chain=None):
    notifier = FakeNotifier()
    manager = IncidentManager(tool_client=client, notifier=notifier, channel_id="C_INC")
    [incident] = await manager.process(
        server,
        Detection(signals=[_signal(server, chain)], evaluated=frozenset({SignalKind.BLOCKING_CHAIN})),
    )
    responder = IncidentResponder(orchestrator=FakeOrchestrator(), tool_client=client, incidents=manager)
    responder.verify_settle_seconds = responder.verify_interval_seconds = 0
    responder.servers = {server.server_id: server}
    return responder, incident, notifier


def _events(client, incident):
    return [e for iid, e in client.events if iid == incident.incident_id]


# --- the catalog ----------------------------------------------------------------


def test_the_catalog_only_proposes_ending_an_idle_head_that_blocked_for_a_minute():
    idle = IncidentView(incident_id="inc_1", kind="BLOCKING_CHAIN", evidence={"chains": [_chain()]})
    action = propose(idle, DEV)
    assert action.tool_id == "database.kill_session"
    assert action.target == {
        "environment": "development",
        "instance": "postgres-dev-02",
        "database": "TestDatabase",
        "session_id": "100",
    }
    assert action.arguments["session_id"] == "100"
    assert action.step == "kill-100"

    active = IncidentView(
        incident_id="inc_2", kind="BLOCKING_CHAIN", evidence={"chains": [_chain("active", False)]}
    )
    brief = IncidentView(
        incident_id="inc_3",
        kind="BLOCKING_CHAIN",
        evidence={"chains": [{**_chain(), "max_blocked_seconds": 20}]},
    )
    special = IncidentView(
        incident_id="inc_4",
        kind="BLOCKING_CHAIN",
        evidence={"chains": [{**_chain(), "head_session_id": "-2"}]},
    )
    saturation = IncidentView(incident_id="inc_5", kind="CONNECTION_SATURATION", evidence={})
    assert propose(active, DEV) is None
    assert propose(brief, DEV) is None
    assert propose(special, DEV) is None
    assert propose(saturation, DEV) is None


# --- unattended (level 3) ----------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unattended_kill_is_verified_resolved_and_reported_to_the_breaker():
    client = ActingClient([_executed()], blocking_rows=[])
    responder, incident, notifier = await _responder(client, DEV)

    await responder.submit(incident, DEV)

    [write] = client.writes
    assert write.tool_id == "database.kill_session"
    assert write.channel == AUTONOMOUS_CHANNEL
    assert write.request_id == f"{incident.incident_id}:kill-100"
    assert write.target["session_id"] == "100"
    assert write.approval_id is None

    stored = client.incidents[incident.incident_id]
    assert stored.state == IncidentState.RESOLVED
    assert stored.resolved_at is not None
    assert _events(client, incident)[-3:] == ["REMEDIATION_PROPOSED", "ACTION_EXECUTED", "VERIFIED"]
    assert [o["outcome"] for o in client.outcomes] == ["VERIFIED"]
    texts = [t for _, t in notifier.posts]
    assert any("Numi acted on its own" in t for t in texts)
    assert texts[-1].startswith("✅ **Resolved**")
    assert "session 100 is no longer blocking anyone" in texts[-1]


@pytest.mark.asyncio
async def test_a_kill_that_did_not_clear_the_chain_escalates_and_counts_against_the_breaker():
    still_blocked = [
        {"blocked_session_id": 201, "blocking_session_id": 100, "blocking_state": "idle in transaction"}
    ]
    client = ActingClient([_executed()], blocking_rows=still_blocked)
    responder, incident, notifier = await _responder(client, DEV)

    await responder.submit(incident, DEV)

    assert client.incidents[incident.incident_id].state == IncidentState.ESCALATED
    assert [o["outcome"] for o in client.outcomes] == ["UNRESOLVED"]
    assert "Still not fixed" in notifier.posts[-1][1]


@pytest.mark.asyncio
async def test_a_refused_action_escalates_with_the_gateways_reason():
    refused = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="AUTONOMY_NOT_PERMITTED",
        message="Numi won't end session 100 on its own: it is 'active', not idle.",
    )
    client = ActingClient([refused])
    responder, incident, notifier = await _responder(client, DEV)

    await responder.submit(incident, DEV)

    assert client.incidents[incident.incident_id].state == IncidentState.ESCALATED
    assert "ACTION_REFUSED" in _events(client, incident)
    assert "it is 'active', not idle" in notifier.posts[-1][1]
    assert client.outcomes == []


@pytest.mark.asyncio
async def test_an_active_head_is_never_submitted_at_all():
    client = ActingClient([])
    responder, incident, notifier = await _responder(client, DEV, chain=_chain("active", False))
    await responder.submit(incident, DEV)
    assert client.writes == []
    assert client.incidents[incident.incident_id].state == IncidentState.ESCALATED
    assert "not an idle transaction" in notifier.posts[-1][1]


# --- approval (level 2) ---------------------------------------------------------------


def _approval_required() -> ToolCallResponse:
    return ToolCallResponse(
        status=ToolCallStatus.APPROVAL_REQUIRED,
        approval_id="appr_1",
        risk={"risk_level": "CRITICAL", "blast_radius": "one session"},
        message="This action requires DBA approval before it will run.",
    )


@pytest.mark.asyncio
async def test_production_posts_a_card_and_an_approval_runs_it_then_verifies():
    client = ActingClient([_approval_required(), _executed()], blocking_rows=[])
    responder, incident, notifier = await _responder(client, PROD)

    await responder.submit(incident, PROD)
    waiting = client.incidents[incident.incident_id]
    assert waiting.state == IncidentState.AWAITING_APPROVAL
    assert waiting.approval_id == "appr_1"
    [card] = notifier.cards
    assert card.approval_id == "appr_1"
    assert card.tool_id == "database.kill_session"
    assert "session 100" in card.target_summary

    reply = await responder.handle_approval(
        waiting, approval_id="appr_1", decision="approve", channel="slack", channel_account_id="U1"
    )
    for task in list(responder._running.values()):
        await task

    assert reply.status == "ok" and "Approved" in reply.text
    assert client.decisions == [("approve", "appr_1", "slack", "U1")]
    resubmitted = client.writes[-1]
    assert resubmitted.approval_id == "appr_1"
    assert resubmitted.channel == AUTONOMOUS_CHANNEL  # the principal runs it; the DBA approved it
    assert resubmitted.request_id == client.writes[0].request_id
    assert client.incidents[incident.incident_id].state == IncidentState.RESOLVED
    assert client.outcomes == []  # a human approved it: not an unattended action


@pytest.mark.asyncio
async def test_a_rejection_escalates_and_nothing_runs():
    client = ActingClient([_approval_required()])
    responder, incident, _ = await _responder(client, PROD)
    await responder.submit(incident, PROD)

    reply = await responder.handle_approval(
        client.incidents[incident.incident_id],
        approval_id="appr_1",
        decision="reject",
        channel="slack",
        channel_account_id="U1",
    )
    assert "Rejected" in reply.text
    assert len(client.writes) == 1  # only the original request
    assert client.incidents[incident.incident_id].state == IncidentState.ESCALATED


@pytest.mark.asyncio
async def test_a_card_for_an_incident_that_moved_on_is_superseded_and_runs_nothing():
    client = ActingClient([_approval_required()])
    responder, incident, _ = await _responder(client, PROD)
    await responder.submit(incident, PROD)
    await client.update_incident(incident.incident_id, IncidentUpdateRequest(state=IncidentState.RECOVERED))

    reply = await responder.handle_approval(
        incident, approval_id="appr_1", decision="approve", channel="slack", channel_account_id="U1"
    )
    assert reply.approval_superseded is True
    assert client.decisions == []
    assert len(client.writes) == 1


@pytest.mark.asyncio
async def test_a_first_of_two_approvals_leaves_the_card_open():
    client = ActingClient([_approval_required()])
    client.approve_status = "AWAITING_SECOND_APPROVAL"
    responder, incident, _ = await _responder(client, PROD)
    await responder.submit(incident, PROD)
    reply = await responder.handle_approval(
        client.incidents[incident.incident_id],
        approval_id="appr_1",
        decision="approve",
        channel="slack",
        channel_account_id="U1",
    )
    assert reply.approval_still_pending is True
    assert client.incidents[incident.incident_id].state == IncidentState.AWAITING_APPROVAL


# --- restart mid-action --------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_restart_mid_action_verifies_and_never_reruns_the_write():
    client = ActingClient([], blocking_rows=[])
    responder, incident, _ = await _responder(client, DEV)
    action = propose(
        IncidentView(
            incident_id=incident.incident_id, kind="BLOCKING_CHAIN", evidence={"chains": [_chain()]}
        ),
        DEV,
    )
    await client.update_incident(
        incident.incident_id,
        IncidentUpdateRequest(
            state=IncidentState.REMEDIATING,
            candidate_action=action.to_dict(),
            action_request_ids=[f"{incident.incident_id}:kill-100"],
        ),
    )

    await responder.submit(client.incidents[incident.incident_id], DEV)

    assert client.writes == []
    assert "RESUMED_AFTER_RESTART" in _events(client, incident)
    assert client.incidents[incident.incident_id].state == IncidentState.RESOLVED
    assert [o["outcome"] for o in client.outcomes] == ["VERIFIED"]


def test_a_timer_wait_head_is_proposed_for_a_kill_only_in_development():
    from numi.agent.autonomy.remediations import why_no_remediation

    chain = {**_chain("active", False), "head_wait": "PgSleep", "head_is_timer_wait": True}
    incident = IncidentView(incident_id="inc_t", kind="BLOCKING_CHAIN", evidence={"chains": [chain]})

    action = propose(incident, DEV)
    assert action is not None and action.session_id == "100"
    assert "only waiting on a timer (PgSleep)" in action.description

    assert propose(incident, PROD) is None
    assert "only ends those on its own in development" in why_no_remediation(incident)


def test_performance_incidents_are_never_acted_on_and_say_why():
    from numi.agent.autonomy.remediations import why_no_remediation

    query = {"session_id": "61", "database": "AdventureWorks2019", "duration_seconds": 5000}
    for kind, evidence, reason in (
        ("LONG_RUNNING_QUERY", {"queries": [query], "count": 1}, "never ends running queries on its own"),
        ("CPU_PRESSURE", {"host_cpu_percent": 99}, "a DBA decides"),
        ("MEMORY_PRESSURE", {"memory_grants_pending": 4}, "a DBA decides"),
    ):
        incident = IncidentView(incident_id="inc_p", kind=kind, evidence=evidence)
        assert propose(incident, DEV) is None
        assert reason in why_no_remediation(incident)


# --- reconsidering an escalation ------------------------------------------------


async def _escalated_without_action(chain):
    """An incident escalated because its head was not (yet) idle; Numi never tried anything."""
    client = ActingClient([_executed()], blocking_rows=[])
    responder, incident, notifier = await _responder(client, DEV, chain=_chain("active", False))
    await responder.submit(incident, DEV)
    assert client.incidents[incident.incident_id].state == IncidentState.ESCALATED
    assert client.writes == []
    # The next sighting updates the evidence, as the monitor does.
    await client.update_incident(incident.incident_id, IncidentUpdateRequest(evidence={"chains": [chain]}))
    return client, responder, incident, notifier


@pytest.mark.asyncio
async def test_an_escalation_is_reconsidered_once_a_safe_action_becomes_possible():
    client, responder, incident, notifier = await _escalated_without_action(_chain())

    assert await responder.reconsider(client.incidents[incident.incident_id], DEV) is True
    for task in list(responder._running.values()):
        await task

    assert [w.tool_id for w in client.writes] == ["database.kill_session"]
    assert client.incidents[incident.incident_id].state == IncidentState.RESOLVED
    assert "RECONSIDERED" in _events(client, incident)
    assert any("Reconsidered" in t for _, t in notifier.posts)


@pytest.mark.asyncio
async def test_an_escalation_with_still_no_safe_action_is_left_alone():
    client, responder, incident, _ = await _escalated_without_action(_chain("active", False))
    assert await responder.reconsider(client.incidents[incident.incident_id], DEV) is False
    assert client.writes == []


@pytest.mark.asyncio
async def test_an_escalation_after_a_tried_action_is_never_retried():
    refused = ToolCallResponse(
        status=ToolCallStatus.DENIED, failure_code="AUTONOMY_NOT_PERMITTED", message="switched off"
    )
    client = ActingClient([refused])
    responder, incident, _ = await _responder(client, DEV)
    await responder.submit(incident, DEV)
    escalated = client.incidents[incident.incident_id]
    assert escalated.state == IncidentState.ESCALATED and escalated.action_request_ids

    assert await responder.reconsider(escalated, DEV) is False
    assert len(client.writes) == 1


@pytest.mark.asyncio
async def test_a_refusal_for_unreadable_evidence_is_retried_once():
    """Found live: one SQL Server re-check timed out and the Gateway refused
    (nothing ran). A second attempt a little later is safe."""
    unreadable = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="DEPENDENCY_UNAVAILABLE",
        message="its own re-check of blocking failed (ReadTimeout)",
    )
    client = ActingClient([unreadable, _executed()], blocking_rows=[])
    responder, incident, _ = await _responder(client, DEV)
    responder.transient_retry_delay_seconds = 0

    await responder.submit(incident, DEV)

    assert len(client.writes) == 2
    assert client.writes[0].request_id == client.writes[1].request_id
    assert "ACTION_RETRY" in _events(client, incident)
    assert client.incidents[incident.incident_id].state == IncidentState.RESOLVED


@pytest.mark.asyncio
async def test_a_policy_refusal_is_not_retried():
    refused = ToolCallResponse(
        status=ToolCallStatus.DENIED, failure_code="AUTONOMY_NOT_PERMITTED", message="not idle"
    )
    client = ActingClient([refused])
    responder, incident, _ = await _responder(client, DEV)
    responder.transient_retry_delay_seconds = 0
    await responder.submit(incident, DEV)
    assert len(client.writes) == 1
    assert client.incidents[incident.incident_id].state == IncidentState.ESCALATED
