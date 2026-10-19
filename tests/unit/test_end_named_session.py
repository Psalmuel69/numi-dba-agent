"""A DBA who names the session to end ("kill session 53 on X") always gets
an approval card for it, never only a recommendation: Numi reads the
sessions once to find it and its database, then proposes the kill itself.
The Gateway still puts it behind approval and re-checks the session before
it runs."""

from __future__ import annotations

import pytest

from numi.agent.orchestrator import _ASKING_WHETHER_RE, _END_NAMED_SESSION_RE
from numi.agent.planner.actions import IntentExtraction
from numi.common.models.tool import ToolCallResponse, ToolCallStatus
from tests.unit.test_live_slack_run_fixes import _investigating, _say
from tests.unit.test_live_slack_run_fixes import _orchestrator as _chat_orchestrator
from tests.unit.test_playbook_step_without_database import _LLM, _orchestrator, _state

_TOOLS = ["database.get_health", "database.get_sessions", "database.kill_session"]


class _Gateway:
    def __init__(self, sessions):
        self.sessions = sessions
        self.requests = []

    async def submit(self, request):
        self.requests.append(request)
        if request.tool_id == "database.get_sessions":
            return ToolCallResponse(
                status=ToolCallStatus.EXECUTED, message="Completed.", result={"rows": self.sessions}
            )
        if request.tool_id == "database.kill_session":
            return ToolCallResponse(
                status=ToolCallStatus.APPROVAL_REQUIRED,
                approval_id="appr_named0000000000000000",
                risk={"risk_level": "HIGH"},
                message="This requires DBA approval.",
            )
        return ToolCallResponse(status=ToolCallStatus.EXECUTED, message="Completed.", result={"rows": []})

    async def log_decision_event(self, request):
        pass


def _named(session_id: str, *, read_only: bool = False):
    state, investigation = _state("sqlserver-dev-01", playbook_id=None, read_only=read_only)
    investigation.problem = f"Terminate session {session_id} on sqlserver-dev-01."
    investigation.end_session_id = session_id
    return state, investigation


@pytest.mark.asyncio
async def test_a_named_session_gets_an_approval_card_with_no_model_turn():
    gateway = _Gateway([{"session_id": 52}, {"session_id": 53, "database_name": "AdventureWorks2019"}])
    state, investigation = _named("53")
    llm = _LLM()
    reply = await _orchestrator(gateway)._run_investigation_loop(
        state, investigation, _TOOLS, "test", "dba@x", llm, None
    )
    assert reply.approval_card is not None and reply.approval_card.tool_id == "database.kill_session"
    kill = gateway.requests[-1]
    assert [r.tool_id for r in gateway.requests] == ["database.get_sessions", "database.kill_session"]
    assert kill.arguments["session_id"] == "53" and kill.target["session_id"] == "53"
    assert kill.target["database"] == "AdventureWorks2019"
    assert llm.calls == []
    assert state.pending_approval is not None


@pytest.mark.asyncio
async def test_a_session_that_isnt_connected_is_said_so_and_nothing_is_proposed():
    gateway = _Gateway([{"session_id": 52, "database_name": "master"}])
    state, investigation = _named("53")
    reply = await _orchestrator(gateway)._run_investigation_loop(
        state, investigation, _TOOLS, "test", "dba@x", _LLM(), None
    )
    assert reply.text == (
        "Session 53 isn't connected to sqlserver-dev-01 right now, so there's nothing to end."
    )
    assert [r.tool_id for r in gateway.requests] == ["database.get_sessions"]
    assert investigation.is_concluded


@pytest.mark.asyncio
async def test_an_unattended_run_never_takes_this_path():
    gateway = _Gateway([{"session_id": 53, "database_name": "AdventureWorks2019"}])
    state, investigation = _named("53", read_only=True)
    llm = _LLM()
    await _orchestrator(gateway)._run_investigation_loop(
        state, investigation, _TOOLS, "test", "dba@x", llm, None
    )
    assert "database.kill_session" not in [r.tool_id for r in gateway.requests]
    assert llm.calls  # the model decided, as for any investigation


@pytest.mark.parametrize(
    ("message", "session"),
    [
        ("kill session 53 on sqlserver-dev-01", "53"),
        ("please terminate spid 61", "61"),
        ("end the session 30968 on postgres-dev-02, it's stuck", "30968"),
        ("disconnect pid #4242", "4242"),
    ],
)
def test_instructions_naming_a_session_are_recognized(message, session):
    match = _END_NAMED_SESSION_RE.search(message)
    assert match and match.group(1) == session and not _ASKING_WHETHER_RE.search(message)


@pytest.mark.parametrize(
    "message",
    ["should I kill session 53?", "is it safe to terminate session 53", "why can't I end session 53"],
)
def test_asking_whether_to_end_one_is_a_question(message):
    assert _END_NAMED_SESSION_RE.search(message) and _ASKING_WHETHER_RE.search(message)


def test_a_session_number_alone_or_bulk_wording_is_not_this():
    assert not _END_NAMED_SESSION_RE.search("what is session 53 doing?")
    assert not _END_NAMED_SESSION_RE.search("kill all sessions")


async def _started_with(message: str, summary: str):
    orchestrator = _chat_orchestrator(
        IntentExtraction(
            is_dba_task=True,
            instance_hint="sqlserver-dev-01",
            environment_hint="development",
            problem_summary=summary,
        ),
        servers=[{"id": "sqlserver-dev-01", "environment": "development"}],
    )
    entered = _investigating(orchestrator)
    await _say(orchestrator, message)
    return entered[0][1]


@pytest.mark.asyncio
async def test_the_session_comes_from_the_dbas_words_even_when_the_summary_drops_it():
    investigation = await _started_with(
        "kill session 53 on sqlserver-dev-01", "Terminate a session on sqlserver-dev-01."
    )
    assert investigation.end_session_id == "53"
    assert "The DBA asked to kill session 53." in investigation.problem


@pytest.mark.asyncio
async def test_a_question_about_ending_a_session_starts_an_ordinary_investigation():
    investigation = await _started_with(
        "should I kill session 53 on sqlserver-dev-01?", "Should session 53 be terminated?"
    )
    assert investigation.end_session_id is None


@pytest.mark.asyncio
async def test_a_session_row_without_its_database_is_left_to_the_investigation():
    gateway = _Gateway([{"session_id": 53}])
    state, investigation = _named("53")
    llm = _LLM()
    await _orchestrator(gateway)._run_investigation_loop(
        state, investigation, _TOOLS, "test", "dba@x", llm, None
    )
    assert "database.kill_session" not in [r.tool_id for r in gateway.requests]
    assert llm.calls  # the model takes it from there
