"""A DBA replying in the Slack thread of a monitor incident gets that
incident's context. Found live: "Terminate the blocking session" in an
incident thread was answered with "Which environment should I
investigate?" — the thread was a fresh conversation that knew nothing about
the incident it sat under."""

from __future__ import annotations

import pytest

from numi.agent.context_manager import ContextManager
from numi.agent.llm.registry import LLMRegistry
from numi.agent.orchestrator import AgentOrchestrator
from numi.agent.planner.actions import Conclude, CritiqueVerdict, IntentExtraction
from numi.common.models.incident import IncidentState, IncidentView

_INCIDENT = IncidentView(
    incident_id="inc_1",
    server_id="postgres-dev-02",
    kind="BLOCKING_CHAIN",
    title="Blocking chain on postgres-dev-02",
    summary="2 session(s) in postgres blocked for up to 6 min; head blocker is session 27196 (active).",
    state=IncidentState.ESCALATED,
    evidence={"chains": [{"head_session_id": "27196", "head_state": "active", "database_name": "postgres"}]},
)


class _Tools:
    async def list_servers(self):
        return [
            {"id": "postgres-dev-02", "environment": "development", "platform": "postgresql", "aliases": []},
            {"id": "sqlserver-dev-01", "environment": "development", "platform": "sqlserver", "aliases": []},
        ]

    async def available_tools(self, channel, channel_account_id):
        return []

    async def create_investigation(self, request):
        pass

    async def update_investigation(self, investigation_id, request):
        pass

    async def get_investigation_memory(self, server_id, **kwargs):
        return []

    async def get_cross_server_patterns(self, **kwargs):
        return []

    async def log_decision_event(self, request):
        pass

    async def get_server_catalog(self, server_id):
        return {}


class _LLM:
    provider_name = "fake"
    model = "fake-model"

    async def extract_intent(self, *args, **kwargs):
        # "Terminate the blocking session" names no server, database or environment.
        return IntentExtraction(is_dba_task=True, problem_summary="Terminate the blocking session")

    async def decide_next_action(self, **kwargs):
        return Conclude(summary="noted")

    async def critique_conclusion(self, **kwargs):
        return CritiqueVerdict(sound=True)


def _orchestrator():
    context = ContextManager()
    return AgentOrchestrator(LLMRegistry.for_testing(_LLM()), _Tools(), context), context


async def _ask(orchestrator, message="Terminate the blocking session"):
    return await orchestrator.handle_message(
        channel="slack",
        channel_account_id="U1",
        conversation_id="slack:C1:1790000000.000100",
        channel_thread_id="1790000000.000100",
        message=message,
    )


@pytest.mark.asyncio
async def test_a_reply_in_an_incident_thread_knows_the_server_and_the_head_blocker():
    orchestrator, context = _orchestrator()
    await orchestrator.attach_incident_context(
        conversation_id="slack:C1:1790000000.000100",
        channel="slack",
        channel_thread_id="1790000000.000100",
        channel_account_id="U1",
        incident=_INCIDENT,
    )

    reply = await _ask(orchestrator)

    assert "Which environment" not in reply.text
    state = context.get_or_create("slack:C1:1790000000.000100", "slack", "", "U1")
    assert state.database_context["instance"] == "postgres-dev-02"
    assert state.database_context["environment"] == "development"
    assert state.database_context["database"] == "postgres"
    problem = state.investigation.problem
    assert problem.startswith("Terminate the blocking session")
    assert "incident inc_1 on postgres-dev-02" in problem
    assert "'The blocking session' / 'the head blocker' here means session 27196" in problem


@pytest.mark.asyncio
async def test_without_the_incident_context_it_still_asks_as_before():
    orchestrator, _ = _orchestrator()
    reply = await _ask(orchestrator)
    assert "Which environment" in reply.text


@pytest.mark.asyncio
async def test_a_server_the_dba_already_chose_in_the_thread_is_not_overwritten():
    orchestrator, context = _orchestrator()
    state = context.get_or_create("slack:C1:1790000000.000100", "slack", "1790000000.000100", "U1")
    state.database_context.update({"instance": "sqlserver-dev-01", "environment": "development"})
    await orchestrator.attach_incident_context(
        conversation_id="slack:C1:1790000000.000100",
        channel="slack",
        channel_thread_id="1790000000.000100",
        channel_account_id="U1",
        incident=_INCIDENT,
    )
    assert state.database_context["instance"] == "sqlserver-dev-01"
    assert "inc_1" in state.incident_context


@pytest.mark.asyncio
async def test_a_closed_incidents_brief_says_to_check_the_current_state_first():
    orchestrator, context = _orchestrator()
    await orchestrator.attach_incident_context(
        conversation_id="c",
        channel="slack",
        channel_thread_id="t",
        channel_account_id="U1",
        incident=_INCIDENT.model_copy(update={"state": IncidentState.RESOLVED}),
    )
    brief = context.get_or_create("c", "slack", "t", "U1").incident_context
    assert "(currently RESOLVED)" in brief
    assert "already closed" in brief


class _ParaphrasingLLM(_LLM):
    """Paraphrases the way a real model did live, dropping the SQL itself."""

    async def extract_intent(self, *args, **kwargs):
        return IntentExtraction(
            is_dba_task=True,
            problem_summary=(
                "Query performance issue on postgres-dev-02 for retrieving orders by customer_id."
            ),
            instance_hint="postgres-dev-02",
            environment_hint="development",
        )


@pytest.mark.asyncio
async def test_the_exact_query_a_dba_names_reaches_the_investigation():
    """Found live on mysql-dev-01: with a heavy report running at the time,
    the investigation examined that report instead of the named query, which
    the intent summary had paraphrased away."""
    context = ContextManager()
    orchestrator = AgentOrchestrator(LLMRegistry.for_testing(_ParaphrasingLLM()), _Tools(), context)

    await _ask(
        orchestrator,
        "on postgres-dev-02, this query is slow: SELECT * FROM orders WHERE customer_id = 4242. why?",
    )

    state = context.get_or_create("slack:C1:1790000000.000100", "slack", "", "U1")
    problem = state.investigation.problem
    assert problem.startswith("Query performance issue on postgres-dev-02")
    assert "The query the DBA named: SELECT * FROM orders WHERE customer_id = 4242" in problem
