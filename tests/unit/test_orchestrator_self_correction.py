"""A DENIED response whose failure_code means "the call was shaped wrong"
(spec §35/§39) gives the LLM a concrete chance to fix it within the same
investigation, instead of ending the turn on a mistake the model can
correct once the Gateway's rejection is fed back."""

from __future__ import annotations

import pytest

from numi.agent.context_manager import ContextManager, ConversationState, InvestigationState, PendingApproval
from numi.agent.orchestrator import AgentOrchestrator
from numi.agent.planner.actions import ProposeToolCall
from numi.common.models.tool import OperationType, ToolCallResponse, ToolCallStatus
from tests.stack import offline_llm


class _FakeToolClient:
    def __init__(self, response: ToolCallResponse):
        self.response = response
        self.submit_count = 0

    async def submit(self, request):
        self.submit_count += 1
        return self.response


def _orchestrator(tool_client) -> AgentOrchestrator:
    return AgentOrchestrator(
        llm_registry=offline_llm(),  # unused by _submit_and_relay directly
        tool_client=tool_client,
        context=None,  # unused by _submit_and_relay directly
    )


def _state_and_investigation():
    state = ConversationState(
        conversation_id="conv1", channel="test", channel_thread_id="", channel_account_id="dba_l2@example.com"
    )
    investigation = InvestigationState(investigation_id="inv1", problem="refresh stats", turn_count=0)
    return state, investigation


def _action() -> ProposeToolCall:
    return ProposeToolCall(
        tool_id="database.update_statistics",
        arguments={},
        target={},
        reason="Refreshing stale statistics.",
    )


@pytest.mark.asyncio
async def test_a_self_correctable_denial_continues_the_investigation():
    response = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="INVALID_TARGET",
        message="Missing required target field(s) for this operation: schema_name, object_name.",
    )
    client = _FakeToolClient(response)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()

    reply = await orchestrator._submit_and_relay(
        state, investigation, _action(), "test", "dba_l2@example.com"
    )

    assert reply is None  # loop continues, no reply sent to the DBA yet
    assert investigation.transcript[-1]["result"]["failure_code"] == "INVALID_TARGET"
    assert "INVALID_TARGET" in investigation.evidence[-1]


@pytest.mark.asyncio
async def test_an_ambiguous_target_denial_asks_for_clarification_immediately():
    """Unlike the generic self-correctable case above, 'multiple servers
    match' isn't a malformed argument the model can fix by retrying: only
    the DBA can answer it. The turn ends on the first hit and relays the
    Gateway's own candidate list as a clarifying question, rather than
    retrying diagnostics against the same ambiguous target."""
    response = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="INVALID_TARGET",
        message=(
            "Multiple servers match this target — please say which one: "
            "sqlserver-dev-01 (development), postgres-dev-02 (development)."
        ),
    )
    client = _FakeToolClient(response)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()

    reply = await orchestrator._submit_and_relay(
        state, investigation, _action(), "test", "dba_l2@example.com"
    )

    assert client.submit_count == 1  # no retry with a different tool_id
    assert reply is not None
    assert reply.status == "clarification"
    assert reply.text == response.message
    assert investigation.status == "AWAITING_CLARIFICATION"
    assert investigation.clarification_count == 1


@pytest.mark.asyncio
async def test_repeated_ambiguous_target_denials_still_hit_the_clarification_cap():
    response = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="INVALID_TARGET",
        message="Multiple servers match this target — please say which one: a, b.",
    )
    client = _FakeToolClient(response)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()
    investigation.clarification_count = 4  # at _MAX_CLARIFICATION_TURNS

    reply = await orchestrator._submit_and_relay(
        state, investigation, _action(), "test", "dba_l2@example.com"
    )

    assert reply is not None
    assert reply.status != "clarification"
    assert "restate what you'd like me to check" in reply.text


@pytest.mark.asyncio
async def test_a_permissions_denial_still_ends_the_turn_immediately():
    """UNAUTHORIZED (or POLICY_DENIED, TOOL_NOT_AVAILABLE, ...) is a fact no
    retry with different arguments changes — must not burn the turn budget
    retrying something that can only ever fail the same way."""
    response = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="UNAUTHORIZED",
        message="Role DBA_L1 cannot call database.update_statistics.",
    )
    client = _FakeToolClient(response)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()

    reply = await orchestrator._submit_and_relay(
        state, investigation, _action(), "test", "dba_l1@example.com"
    )

    assert reply is not None
    assert reply.status == "denied"
    assert investigation.transcript == []


@pytest.mark.asyncio
async def test_a_self_correctable_denial_at_the_turn_budget_is_recorded_for_the_final_conclusion():
    """At the turn cap a self-correctable failure doesn't end the
    investigation as "denied": it is recorded, and the loop's own cap stops
    it and asks the model to conclude from what it gathered (no retry loop:
    see the loop-level test below)."""
    response = ToolCallResponse(
        status=ToolCallStatus.DENIED, failure_code="INVALID_TARGET", message="Missing target fields."
    )
    client = _FakeToolClient(response)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()
    investigation.turn_count = 6  # at the cap

    reply = await orchestrator._submit_and_relay(
        state, investigation, _action(), "test", "dba_l2@example.com"
    )

    assert reply is None
    assert investigation.transcript[-1]["result"]["failure_code"] == "INVALID_TARGET"
    assert "no attempts left" in investigation.evidence[-1]


@pytest.mark.asyncio
async def test_a_self_correctable_denial_past_the_turn_budget_never_shows_the_raw_detail():
    """tool_call_handler.py's INVALID_ARGUMENTS message is the raw Pydantic
    ValidationError (field names, "extra_forbidden", a pydantic.dev URL),
    meant as feedback for the LLM. When the turn budget runs out on such a
    failure, the DBA must never see it."""
    raw_pydantic_dump = (
        "[{'type': 'extra_forbidden', 'loc': ('database_name',), "
        "'msg': 'Extra inputs are not permitted', 'input': 'postgres', "
        "'url': 'https://errors.pydantic.dev/2.13/v/extra_forbidden'}]"
    )
    response = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="INVALID_ARGUMENTS",
        message=f"Invalid arguments for 'database.get_blocking_sessions': {raw_pydantic_dump}",
    )
    client = _FakeToolClient(response)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()
    investigation.turn_count = 6  # at the cap

    reply = await orchestrator._submit_and_relay(
        state, investigation, _action(), "test", "dba_l2@example.com"
    )

    assert reply is None  # the investigation concludes from what it has (see above)
    # What a DBA can see (the evidence list) names the tool, never the raw detail.
    dba_facing = investigation.evidence[-1]
    assert "extra_forbidden" not in dba_facing
    assert "pydantic.dev" not in dba_facing
    assert "database.update_statistics" in dba_facing


@pytest.mark.asyncio
async def test_a_failed_status_is_logged_as_a_failed_step_not_mislabeled_as_executed():
    """FAILED (an adapter-level failure, spec §8's execution layer, not a
    Gateway policy decision) is recorded as a failed step, never logged as
    EXECUTED, and the investigation carries on. Playbooks make this likelier
    (they call diagnostics an engine or topology may not implement)."""
    response = ToolCallResponse(status=ToolCallStatus.FAILED, message="adapter connection timeout")
    client = _FakeToolClient(response)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()

    reply = await orchestrator._submit_and_relay(
        state, investigation, _action(), "test", "dba_l2@example.com"
    )

    assert reply is None  # the loop continues — a single failed diagnostic doesn't end the investigation
    assert investigation.transcript[-1]["result"]["error"] == "adapter connection timeout"
    assert "failed" in investigation.evidence[-1].lower()
    assert "adapter connection timeout" in investigation.evidence[-1]


@pytest.mark.asyncio
async def test_a_write_tools_actual_outcome_is_surfaced_not_just_a_generic_completed():
    """The Gateway's EXECUTED `message` is always "Completed.": a kill on a
    session that was already gone says so too, with the real answer
    (`terminated: False`) in `result.affected`. That outcome must reach the
    evidence. Read tools never fill `affected` (they use `rows`/`row_count`),
    so it's a no-op for them."""
    response = ToolCallResponse(
        status=ToolCallStatus.EXECUTED,
        message="Completed.",
        result={"affected": {"terminated": False, "session_id": "13400"}},
    )
    client = _FakeToolClient(response)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()

    await orchestrator._submit_and_relay(state, investigation, _action(), "test", "dba_l2@example.com")

    assert investigation.evidence[-1] == (
        "database.update_statistics: Completed. (terminated=False, session_id=13400)"
    )


@pytest.mark.asyncio
async def test_a_read_tools_evidence_line_is_unchanged_by_the_affected_summary():
    response = ToolCallResponse(
        status=ToolCallStatus.EXECUTED,
        message="Completed.",
        result={"rows": [{"a": 1}], "row_count": 1},
    )
    client = _FakeToolClient(response)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()

    await orchestrator._submit_and_relay(state, investigation, _action(), "test", "dba_l2@example.com")

    assert investigation.evidence[-1] == "database.update_statistics: Completed."


class _TimingOutToolClient:
    """The Agent's own HTTP call to the Gateway can time out
    (httpcore.ReadTimeout) before any ToolCallResponse comes back, e.g. on an
    overloaded database. Distinct from ToolCallStatus.FAILED, which means a
    response DID come back."""

    def __init__(self, exc: Exception):
        self._exc = exc
        self.submit_count = 0

    async def submit(self, request):
        self.submit_count += 1
        raise self._exc


@pytest.mark.asyncio
async def test_a_submit_timeout_degrades_to_a_clear_message_not_an_unhandled_500():
    """Must degrade like the LLM path does, never a raw 500 out of the
    FastAPI handler: a clear message, the turn ends, the investigation stays
    resumable."""
    client = _TimingOutToolClient(TimeoutError("timed out"))
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()

    reply = await orchestrator._submit_and_relay(
        state, investigation, _action(), "test", "dba_l2@example.com"
    )

    assert reply is not None
    assert reply.status == "error"
    assert "database.update_statistics" in reply.text
    assert "did not respond in time" in investigation.evidence[-1]
    assert investigation.transcript[-1]["result"]["error"] == "timed out"


@pytest.mark.asyncio
async def test_a_submit_timeout_does_not_burn_the_rest_of_the_turn_budget():
    """A network-level failure ends the turn immediately (unlike a
    self-correctable DENIED) — retrying more steps against a target that
    just failed to respond at all is unlikely to do anything but compound
    the latency, which is exactly what the production-speed work elsewhere
    in this codebase exists to prevent."""
    client = _TimingOutToolClient(TimeoutError("timed out"))
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()

    await orchestrator._submit_and_relay(state, investigation, _action(), "test", "dba_l2@example.com")

    assert client.submit_count == 1  # no retry loop hidden in here


@pytest.mark.asyncio
async def test_an_approved_actions_resubmit_timeout_tells_the_dba_what_to_check():
    """The trickier half of the same gap: by the time the resubmit call
    times out, the Gateway has *already* recorded the approval — silently
    500ing here would leave the DBA not knowing whether their approved
    action actually ran. Must point at the audit trail instead."""

    class _ApprovesThenTimesOut:
        async def approve(self, approval_id, channel, channel_account_id):
            return {"status": "APPROVED"}

        async def submit(self, request):
            raise TimeoutError("timed out")

    context = ContextManager()
    state = context.get_or_create("conv1", "test", "", "dba_l2@example.com")
    state.pending_approval = PendingApproval(
        approval_id="appr1", tool_id="database.kill_session", summary="Kill it.",
        request={"tool_id": "database.kill_session", "arguments": {}, "target": {}, "reason": "x",
                 "conversation_id": "conv1", "request_id": "req1", "channel": "test",
                 "channel_account_id": "dba_l2@example.com"},
    )
    orchestrator = AgentOrchestrator(
        llm_registry=offline_llm(), tool_client=_ApprovesThenTimesOut(), context=context
    )

    reply = await orchestrator.handle_approval_decision(
        conversation_id="conv1", decision="approve", channel="test", channel_account_id="dba_l2@example.com"
    )

    assert reply.status == "error"
    assert "appr1" in reply.text
    assert "audit trail" in reply.text.lower()
    assert state.pending_approval is None  # cleared — re-approving isn't meaningful either way


@pytest.mark.asyncio
async def test_a_remembered_database_the_gateway_says_doesnt_exist_is_forgotten():
    """A bad remembered database ("analytics", really the server's alias) is
    merged into every call's target, and the model can override a target key
    but not remove one: once the Gateway says it doesn't exist, it must be
    forgotten."""
    response = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="INVALID_TARGET",
        message=(
            "Database 'analytics' was not found on analytics-postgres-prod. "
            "Discovered databases: postgres, sample_analytics"
        ),
    )
    orchestrator = _orchestrator(_FakeToolClient(response))
    state, investigation = _state_and_investigation()
    state.database_context.update(
        {"instance": "analytics-postgres-prod", "environment": "production", "database": "analytics"}
    )

    reply = await orchestrator._submit_and_relay(
        state, investigation, _action(), "test", "dba_l2@example.com"
    )

    assert reply is None  # still self-correctable — the loop continues
    assert "database" not in state.database_context
    assert state.database_context["instance"] == "analytics-postgres-prod"


@pytest.mark.asyncio
async def test_an_unrelated_invalid_target_keeps_the_remembered_database():
    response = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="INVALID_TARGET",
        message="Missing required target field(s) for this operation: schema_name, object_name.",
    )
    orchestrator = _orchestrator(_FakeToolClient(response))
    state, investigation = _state_and_investigation()
    state.database_context.update({"instance": "postgres-local", "database": "sales"})

    await orchestrator._submit_and_relay(state, investigation, _action(), "test", "dba_l2@example.com")

    assert state.database_context["database"] == "sales"


class _RecordingToolClient(_FakeToolClient):
    def __init__(self, response, servers):
        super().__init__(response)
        self._servers = servers
        self.requests: list = []

    async def list_servers(self):
        return self._servers

    async def submit(self, request):
        self.requests.append(request)
        return await super().submit(request)


_EXECUTED = ToolCallResponse(status=ToolCallStatus.EXECUTED, message="Completed.", result={"rows": []})
_REGISTRY = [{"id": "postgres-dev-02", "aliases": []}, {"id": "kika-prod", "aliases": ["kika"]}]


@pytest.mark.asyncio
async def test_an_invented_unregistered_instance_never_overrides_the_resolved_one():
    """Live: the summary lost the server name ("...on the specified
    PostgreSQL server"), the model invented an instance, and the call was
    rejected "no registered server matches the given target"."""
    client = _RecordingToolClient(_EXECUTED, _REGISTRY)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()
    state.database_context.update({"instance": "postgres-dev-02", "environment": "development"})
    action = ProposeToolCall(
        tool_id="database.get_top_queries", arguments={},
        target={"instance": "the specified PostgreSQL server"}, reason="Top queries.",
    )

    await orchestrator._submit_and_relay(state, investigation, action, "test", "dba_l2@example.com")

    assert client.requests[0].target["instance"] == "postgres-dev-02"


@pytest.mark.asyncio
async def test_a_different_registered_server_the_model_names_is_still_honored():
    client = _RecordingToolClient(_EXECUTED, _REGISTRY)
    orchestrator = _orchestrator(client)
    state, investigation = _state_and_investigation()
    state.database_context.update({"instance": "postgres-dev-02", "environment": "development"})
    action = ProposeToolCall(
        tool_id="database.get_health", arguments={}, target={"instance": "kika"}, reason="Health.",
    )

    await orchestrator._submit_and_relay(state, investigation, action, "test", "dba_l2@example.com")

    assert client.requests[0].target["instance"] == "kika"


def test_the_model_is_told_the_resolved_target():
    _, investigation = _state_and_investigation()
    text = AgentOrchestrator._problem_statement_for_llm(
        investigation, {"instance": "postgres-dev-02", "environment": "development"}
    )
    assert "instance=postgres-dev-02, environment=development" in text
    assert AgentOrchestrator._problem_statement_for_llm(investigation) == investigation.problem


_WHICH_DATABASE = ToolCallResponse(
    status=ToolCallStatus.DENIED,
    failure_code="INVALID_TARGET",
    message="Which database on postgres-dev-02? Discovered: AdventureWorks2019, DemoDB, TestDatabase",
)


def _top_queries() -> ProposeToolCall:
    return ProposeToolCall(tool_id="database.get_top_queries", arguments={}, target={}, reason="Top queries.")


@pytest.mark.asyncio
async def test_which_database_is_asked_of_the_dba_when_nothing_else_has_run_yet():
    """Live: "top queries on postgres-dev-02" hit "Which database?" and the
    model recorded observations until its turns ran out instead of asking."""
    orchestrator = _orchestrator(_FakeToolClient(_WHICH_DATABASE))
    state, investigation = _state_and_investigation()

    reply = await orchestrator._submit_and_relay(state, investigation, _top_queries(), "test", "dba@x")

    assert reply is not None and reply.status == "clarification"
    assert reply.text.startswith("Which database on postgres-dev-02?")
    assert "AdventureWorks2019, DemoDB, TestDatabase" in reply.text
    assert investigation.status == "AWAITING_CLARIFICATION"


@pytest.mark.asyncio
async def test_which_database_after_other_checks_succeeded_keeps_going():
    """Existing behavior once there IS something to report: carry on and
    name the skipped check in the conclusion rather than stop to ask."""
    orchestrator = _orchestrator(_FakeToolClient(_WHICH_DATABASE))
    state, investigation = _state_and_investigation()
    investigation.actions.append({"tool_id": "database.get_health", "result": {"rows": []}})

    reply = await orchestrator._submit_and_relay(state, investigation, _top_queries(), "test", "dba@x")

    assert reply is None


@pytest.mark.asyncio
async def test_an_unattended_run_never_asks_which_database():
    orchestrator = _orchestrator(_FakeToolClient(_WHICH_DATABASE))
    state, investigation = _state_and_investigation()
    investigation.read_only = True
    tool_types = {"database.get_top_queries": OperationType.READ}

    reply = await orchestrator._submit_and_relay(
        state, investigation, _top_queries(), "test", "dba@x", tool_operation_types=tool_types
    )

    assert reply is None
