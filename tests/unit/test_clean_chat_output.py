"""Chat gets the result only; the working is recorded for the dashboard.
User request: "chat should only return the final conclusion" — the
playbook, every tool called and its outcome, and each rejected draft go on
the investigation's timeline (the dashboard's Investigations page)."""

from __future__ import annotations

import pytest

from numi.agent.orchestrator import _informative_evidence
from numi.agent.planner.actions import Conclude
from numi.common.models.tool import ToolCallResponse, ToolCallStatus
from tests.unit.test_orchestrator_playbooks import (
    _ALL_READ_TOOL_IDS,
    _FakeLLM,
    _FakeToolClient,
    _orchestrator,
    _state_and_investigation,
)


@pytest.mark.asyncio
async def test_a_rejected_draft_is_recorded_not_shown():
    state, investigation = _state_and_investigation(playbook_id=None)
    tool_client = _FakeToolClient()
    bad = Conclude(summary="Driven by OrderLinesArchive.", likely_root_cause="Scans on it.")
    good = Conclude(summary="Driven by heavy CPU load.", recommendation="Review the top queries.")
    llm = _FakeLLM(actions=[bad, good])
    orchestrator = _orchestrator(tool_client)

    reply = await orchestrator._run_investigation_loop(
        state, investigation, _ALL_READ_TOOL_IDS, "test", "dba_l2@example.com", llm, None
    )

    assert reply.text == "Summary: Driven by heavy CPU load.\nRecommended Action: Review the top queries."
    assert "draft" not in reply.text.lower() and "Evidence" not in reply.text
    [draft] = [p for kind, p in tool_client.events if kind == "DRAFT_REJECTED"]
    assert draft["check"] == "grounding"
    assert draft["summary"] == "Driven by OrderLinesArchive."
    assert "OrderLinesArchive" in draft["reason"]
    [final] = [p for kind, p in tool_client.events if kind == "CONCLUDED"]
    assert final["summary"] == "Driven by heavy CPU load."
    assert final["recommendation"] == "Review the top queries."


@pytest.mark.asyncio
async def test_each_tool_call_is_recorded_with_its_outcome():
    state, investigation = _state_and_investigation(playbook_id=None)
    tool_client = _FakeToolClient(
        responses=[
            ToolCallResponse(
                status=ToolCallStatus.FAILED,
                failure_code="DATABASE_UNAVAILABLE",
                message="Could not connect to the database server (connection refused).",
            )
        ]
    )
    from numi.agent.planner.actions import ProposeToolCall

    llm = _FakeLLM(
        actions=[
            ProposeToolCall(tool_id="database.get_health", arguments={}, target={}, reason="Check it"),
            Conclude(summary="The server is down."),
        ]
    )
    orchestrator = _orchestrator(tool_client)
    await orchestrator._run_investigation_loop(
        state, investigation, _ALL_READ_TOOL_IDS, "test", "dba_l2@example.com", llm, None
    )
    [call] = [p for kind, p in tool_client.events if kind == "TOOL_CALLED"]
    assert call["tool_id"] == "database.get_health" and call["status"] == "FAILED"
    assert call["failure_code"] == "DATABASE_UNAVAILABLE" and "connection refused" in call["message"]
    assert call["reason"] == "Check it" and call["duration_ms"] >= 0


@pytest.mark.asyncio
async def test_the_re_check_after_an_approved_action_is_marked_as_one():
    from numi.common.models.tool import ToolCallRequest

    executed = ToolCallResponse(status=ToolCallStatus.EXECUTED, message="Completed.", result={"rows": []})
    tool_client = _FakeToolClient(responses=[executed])
    orchestrator = _orchestrator(tool_client)
    request = ToolCallRequest(
        tool_id="database.get_blocking_sessions",
        arguments={},
        target={"environment": "development", "instance": "postgres-local"},
        reason="Re-check",
        conversation_id="conv_1",
        investigation_id="inv_1",
        request_id="req_1",
        channel="test",
        channel_account_id="dba_l2@example.com",
    )
    await orchestrator._submit(request, recheck=True)
    await orchestrator._submit(request)
    assert [p["recheck"] for kind, p in tool_client.events if kind == "TOOL_CALLED"] == [True, False]


@pytest.mark.asyncio
async def test_no_conclusion_says_so_without_listing_every_check():
    state, investigation = _state_and_investigation(playbook_id=None)
    investigation.evidence = [
        "database.get_health: Completed.",
        "database.get_top_queries: The pg_stat_statements extension is not installed.",
        "(a draft conclusion was rejected on review — not supported)",
        "database.get_sessions failed: Could not connect to the database server.",
    ]
    tool_client = _FakeToolClient()
    orchestrator = _orchestrator(tool_client)

    reply = await orchestrator._no_root_cause_reply(investigation)

    assert reply.text.startswith("I couldn't reach a confirmed root cause")
    assert "- The pg_stat_statements extension is not installed." in reply.text
    assert "- Could not connect to the database server." in reply.text
    assert "Completed" not in reply.text and "draft" not in reply.text
    assert "Investigations page" in reply.text
    assert [kind for kind, _ in tool_client.events] == ["ENDED_WITHOUT_CONCLUSION"]


@pytest.mark.asyncio
async def test_the_dbas_own_words_are_recorded_for_the_investigations_page():
    """The investigation works from the model's paraphrase; the page shows
    what the DBA actually asked."""
    from numi.agent.context_manager import ContextManager
    from numi.agent.llm.registry import LLMRegistry
    from numi.agent.orchestrator import AgentOrchestrator
    from numi.agent.planner.actions import IntentExtraction
    from tests.unit.test_incident_thread_context import _INCIDENT, _LLM, _Tools

    class _Recording(_Tools):
        def __init__(self):
            self.events = []

        async def append_investigation_event(self, investigation_id, request):
            self.events.append((request.event_type, request.payload))

    class _Paraphrasing(_LLM):
        async def extract_intent(self, *args, **kwargs):
            return IntentExtraction(is_dba_task=True, problem_summary="Terminate the blocking session")

    tools = _Recording()
    orchestrator = AgentOrchestrator(LLMRegistry.for_testing(_Paraphrasing()), tools, ContextManager())
    thread = {"conversation_id": "slack:C1:1790000000.000100", "channel_thread_id": "1790000000.000100"}
    await orchestrator.attach_incident_context(
        channel="slack", channel_account_id="U1", incident=_INCIDENT, **thread
    )
    asked = "can you get rid of whatever is blocking everyone?"
    await orchestrator.handle_message(channel="slack", channel_account_id="U1", message=asked, **thread)

    assert [p for kind, p in tools.events if kind == "ASKED"] == [{"message": asked}]


def test_the_conclusion_prompt_asks_for_the_result_not_the_checks():
    from numi.agent.llm.base import _ACTION_SYSTEM

    assert "at most 3 short sentences" in _ACTION_SYSTEM
    assert "Don't narrate which checks you ran" in _ACTION_SYSTEM


def test_informative_evidence_keeps_what_a_dba_would_want():
    assert _informative_evidence(
        [
            "database.get_health: Completed.",
            "database.get_storage (approved): Completed. (analyzed=True)",
            "database.get_backup_status is not available here: MySQL has no backup catalog.",
            "database.get_blocking_sessions re-check: session 55 no longer appears.",
        ]
    ) == [
        "Completed. (analyzed=True)",
        "MySQL has no backup catalog.",
        "session 55 no longer appears.",
    ]


@pytest.mark.asyncio
async def test_recording_never_breaks_an_investigation():
    """A tool client with no event endpoint (or one that fails) changes
    nothing about the reply."""

    class _NoEvents(_FakeToolClient):
        async def append_investigation_event(self, investigation_id, request):
            raise RuntimeError("gateway down")

    state, investigation = _state_and_investigation(playbook_id="slow_queries")
    reply = await _orchestrator(_NoEvents())._run_investigation_loop(
        state,
        investigation,
        _ALL_READ_TOOL_IDS,
        "test",
        "dba_l2@example.com",
        _FakeLLM(actions=[Conclude(summary="Root cause identified.")]),
        None,
    )
    assert reply.status == "ok" and reply.text == "Summary: Root cause identified."
