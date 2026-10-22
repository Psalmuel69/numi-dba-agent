"""Closing incidents: by hand from Slack (`/incident <id> close`, or plain
words like "close this" in the incident's thread), and on their own when
a can't-reach incident's server is no longer watched. Found live: a "Numi
can't check analytics-postgres-prod" incident stayed open for days after
the server was dropped from servers.yaml, since only a check of that
server could ever clear it."""

from __future__ import annotations

import datetime as dt

import pytest

from numi.agent.autonomy.commands import close_incident_command
from numi.agent.autonomy.incidents import IncidentManager
from numi.agent.context_manager import ContextManager
from numi.agent.llm.registry import LLMRegistry
from numi.agent.orchestrator import AgentOrchestrator, _close_incident_request
from numi.common.models.incident import IncidentState, IncidentView
from tests.unit.test_autonomy_incidents import FakeIncidentClient, FakeNotifier
from tests.unit.test_autonomy_runtime import FakeMonitorClient, _runtime
from tests.unit.test_environment_clarification import _FakeLLM


def _incident(
    incident_id="inc_1",
    *,
    server_id="analytics-postgres-prod",
    kind="MONITORING_BLIND",
    state=IncidentState.DETECTED,
    thread="ts-old",
) -> IncidentView:
    return IncidentView(
        incident_id=incident_id,
        server_id=server_id,
        kind=kind,
        fingerprint=f"{server_id}:{kind}",
        title=f"Numi can't check {server_id}",
        severity="MEDIUM",
        status="OPEN",
        state=state,
        slack_thread_ts=thread,
        detected_at=dt.datetime(2026, 10, 20, tzinfo=dt.UTC),
    )


def _client(*incidents: IncidentView) -> FakeIncidentClient:
    client = FakeIncidentClient()
    client.incidents = {i.incident_id: i for i in incidents}
    return client


# --- closing one by hand ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_dba_closes_an_open_incident_and_it_is_recorded():
    client = _client(_incident())
    text = await close_incident_command(client, "inc_1", "U123", note="server retired")
    closed = client.incidents["inc_1"]
    assert closed.state == IncidentState.RECOVERED and closed.resolved_at is not None
    assert ("inc_1", "CLOSED_BY_USER") in client.events
    assert "Closed `inc_1`" in text


@pytest.mark.asyncio
async def test_closing_leaves_alone_what_is_closed_missing_or_being_acted_on():
    client = _client(
        _incident("inc_done", state=IncidentState.RECOVERED),
        _incident("inc_busy", state=IncidentState.REMEDIATING),
    )
    assert "already closed" in await close_incident_command(client, "inc_done", "U1")
    assert "No incident" in await close_incident_command(client, "inc_nope", "U1")
    assert "acting on" in await close_incident_command(client, "inc_busy", "U1")
    assert client.incidents["inc_busy"].state == IncidentState.REMEDIATING
    assert client.events == []


@pytest.mark.parametrize(
    "message, expected",
    [
        ("close incident inc_01ABC", ("inc_01ABC", False)),
        ("Resolve `inc_01ABC`", ("inc_01ABC", False)),
        ("please close the alert inc_01ABC.", ("inc_01ABC", False)),
        ("mark inc_01ABC as resolved", ("inc_01ABC", False)),
        ("close this incident", ("", False)),
        ("close this", ("", True)),
        ("mark it closed please", ("", True)),
        ("close the blocking session", None),
        ("resolve the replication lag on kika-prod", None),
        ("why did you close it?", None),
    ],
)
def test_plain_words_for_closing_an_incident(message, expected):
    assert _close_incident_request(message) == expected


def _orchestrator(client) -> tuple[AgentOrchestrator, ContextManager]:
    context = ContextManager()
    # _FakeLLM raises if asked for intent: closing never goes to the LLM.
    orchestrator = AgentOrchestrator(
        llm_registry=LLMRegistry.for_testing(_FakeLLM()), tool_client=client, context=context
    )
    return orchestrator, context


async def _say(orchestrator, message, thread="ts-old"):
    return await orchestrator.handle_message(
        channel="slack", channel_account_id="U123", conversation_id="conv1",
        channel_thread_id=thread, message=message,
    )


@pytest.mark.asyncio
async def test_close_this_in_an_incident_thread_closes_that_incident():
    client = _client(_incident())
    orchestrator, _ = _orchestrator(client)
    await orchestrator.attach_incident_context(
        conversation_id="conv1", channel="slack", channel_thread_id="ts-old",
        channel_account_id="U123", incident=client.incidents["inc_1"],
    )
    reply = await _say(orchestrator, "close this <@U0BOTID>")
    assert "Closed `inc_1`" in reply.text
    assert client.incidents["inc_1"].state == IncidentState.RECOVERED


@pytest.mark.asyncio
async def test_the_slash_form_closes_by_id_anywhere_with_a_note():
    client = _client(_incident())
    orchestrator, _ = _orchestrator(client)
    reply = await _say(orchestrator, "/incident inc_1 close server was retired", thread="")
    assert "Closed `inc_1`" in reply.text
    assert client.incidents["inc_1"].state == IncidentState.RECOVERED


@pytest.mark.asyncio
async def test_close_the_incident_outside_a_thread_asks_which_one():
    client = _client(_incident())
    orchestrator, _ = _orchestrator(client)
    reply = await _say(orchestrator, "close the incident", thread="")
    assert "Which incident?" in reply.text
    assert client.incidents["inc_1"].state == IncidentState.DETECTED


# --- closing on their own when a server is no longer watched -------------------------


@pytest.mark.asyncio
async def test_cant_reach_incidents_on_unwatched_servers_are_closed_in_their_thread():
    client = _client(
        _incident("inc_blind"),
        _incident("inc_down", kind="SERVER_UNREACHABLE"),
        _incident("inc_watched", server_id="kika-prod"),
        _incident("inc_blocking", kind="BLOCKING_CHAIN"),
        _incident("inc_busy", state=IncidentState.VERIFYING),
    )
    notifier = FakeNotifier()
    manager = IncidentManager(tool_client=client, notifier=notifier, channel_id="C_INC")

    closed = await manager.close_unwatched({"kika-prod"})

    assert closed == ["inc_blind", "inc_down"]
    assert {i for i, v in client.incidents.items() if v.is_open} == {
        "inc_watched", "inc_blocking", "inc_busy"
    }
    assert ("inc_blind", "CLOSED_UNWATCHED") in client.events
    assert notifier.posts[0][0] == "ts-old"
    assert "no longer watches analytics-postgres-prod" in notifier.posts[0][1]
    assert await manager.close_unwatched({"kika-prod"}) == []  # nothing left to close


@pytest.mark.asyncio
async def test_a_watch_list_refresh_closes_them_too():
    client = FakeMonitorClient({})
    client.incidents = {"inc_blind": _incident("inc_blind")}
    runtime = _runtime(client)
    runtime._server_loop = lambda server, offset: _noop()  # no real probing here

    await runtime.refresh_servers([{"id": "postgres-dev-02", "platform": "postgresql"}])

    assert client.incidents["inc_blind"].state == IncidentState.RECOVERED
    await runtime.stop()


async def _noop():
    return None
