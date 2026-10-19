"""An investigation a check stopped ("I couldn't get a response for ... in
time ... Try again in a moment.") stays open, so the DBA can retry. Found
live: the DBA's next question, about a different server, was fed to that old
investigation and answered with its conclusion. A message naming another
server is a new question; anything else still resumes the old one."""

from __future__ import annotations

import pytest

from numi.agent.context_manager import InvestigationState
from numi.agent.planner.actions import IntentExtraction
from numi.agent.reply import AgentReply
from tests.unit.test_environment_clarification import _FakeLLM, _orchestrator

SERVERS = [
    {"id": "sqlserver-dev-01", "environment": "development", "aliases": []},
    {"id": "postgres-dev-02", "environment": "development", "aliases": []},
    {"id": "analytics-postgres-prod", "environment": "production", "aliases": []},
]


def _stopped_on_sqlserver(context):
    """The state the timeout leaves behind: still INVESTIGATING, its server
    and environment on record, nothing pending."""
    state = context.get_or_create("conv1", "slack", "", "U123")
    state.investigation = InvestigationState(
        investigation_id="inv-old", problem="check overall health on sqlserver-dev-01"
    )
    state.database_context.update({"instance": "sqlserver-dev-01", "environment": "development"})
    return state


async def _say(orchestrator, message):
    return await orchestrator.handle_message(
        channel="slack", channel_account_id="U123", conversation_id="conv1",
        channel_thread_id="", message=message,
    )


@pytest.mark.asyncio
async def test_a_question_about_another_server_starts_its_own_investigation():
    llm = _FakeLLM(intent=IntentExtraction(is_dba_task=True, instance_hint="postgres-dev-02"))
    orchestrator, context = _orchestrator(llm, SERVERS)
    state = _stopped_on_sqlserver(context)
    old = state.investigation

    await _say(orchestrator, "is anything blocking on postgres-dev-02 right now?")

    assert old.status == "CONCLUDED_UNRESOLVED"
    assert state.investigation is not old
    assert state.investigation.problem == "is anything blocking on postgres-dev-02 right now?"
    assert state.database_context["instance"] == "postgres-dev-02"


@pytest.mark.asyncio
async def test_a_new_question_on_a_production_server_takes_that_servers_environment():
    llm = _FakeLLM(intent=IntentExtraction(is_dba_task=True, instance_hint="analytics-postgres-prod"))
    orchestrator, context = _orchestrator(llm, SERVERS)
    state = _stopped_on_sqlserver(context)

    await _say(orchestrator, "how is analytics-postgres-prod doing today?")

    assert state.database_context["instance"] == "analytics-postgres-prod"
    assert state.database_context["environment"] == "production"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    ["try again", "please try that again now", "check the deadlocks on sqlserver-dev-01 again"],
)
async def test_a_retry_or_a_follow_up_on_the_same_server_resumes_without_reclassifying(message):
    llm = _FakeLLM()  # extract_intent raises if called: resuming never reclassifies
    orchestrator, context = _orchestrator(llm, SERVERS)
    state = _stopped_on_sqlserver(context)
    old = state.investigation

    await _say(orchestrator, message)

    assert llm.extract_intent_calls == 0
    assert llm.decide_calls == 1  # the old investigation's loop ran on
    assert state.investigation is old


@pytest.mark.asyncio
async def test_a_remediation_awaiting_its_re_check_is_never_abandoned_for_another_server():
    llm = _FakeLLM()  # extract_intent raises if called
    orchestrator, context = _orchestrator(llm, SERVERS)
    resumed = []

    async def continue_investigation(state, investigation, channel, channel_account_id):
        resumed.append(investigation)  # only which investigation gets the message matters here
        return AgentReply(text="resumed")

    orchestrator._continue_investigation = continue_investigation
    state = _stopped_on_sqlserver(context)
    old = state.investigation
    old.pending_verification = {
        "tool_id": "database.kill_session",
        "verification_tools": ["database.get_blocking_chain"],
        "session_id": 9182,
        "reason": "end the idle head blocker",
    }

    await _say(orchestrator, "is anything blocking on postgres-dev-02 right now?")

    assert llm.extract_intent_calls == 0
    assert resumed == [old]
    assert state.investigation is old
