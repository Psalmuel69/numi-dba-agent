"""Slack Socket Mode through Channels: a message and an Approve click that
arrive over the socket take exactly the path the webhooks do (the same
deduplication, DBA check, Agent call and reply), and need no signature,
since the connection is Slack's authentication."""

from __future__ import annotations

import asyncio

import httpx

from numi.channels.api.app import create_app as create_channels_app
from numi.channels.slack.sender import SlackMessageSender
from numi.common.config import Settings
from tests.integration.test_channels_api import _build_full_stack, _settings


async def _deliver(socket, kind: str, envelope_id: str, payload: dict) -> dict:
    ack = await socket.handle({"type": kind, "envelope_id": envelope_id, "payload": payload})
    await asyncio.gather(*socket._tasks)
    return ack


def test_a_message_and_its_approve_click_over_the_socket_run_the_real_approval_end_to_end(monkeypatch):
    # No signing secret at all: the socket needs none.
    settings = Settings(
        control_db_url="sqlite+aiosqlite:///:memory:",
        service_jwt_secret="test-secret",
        service_jwt_issuer="numi-internal",
        slack_app_token="xapp-test",
    )
    _gateway_app, channels_app = _build_full_stack(settings)
    posted: list[tuple[str, str, list[dict]]] = []

    async def capture(self, channel, text, blocks, thread_ts=""):
        posted.append((channel, text, blocks))

    monkeypatch.setattr(SlackMessageSender, "post_message", capture)
    socket = channels_app.state.slack_socket

    async def scenario():
        message = {
            "type": "event_callback",
            "event_id": "EvSocket1",
            "event": {
                "type": "message",
                "user": "U_MOCK_L2",
                "text": "Check blocking on CoreBanking production.",
                "channel": "C_SOCKET",
                "ts": "500.001",
            },
        }
        assert await _deliver(socket, "events_api", "env-1", message) == {"envelope_id": "env-1"}
        blocks = posted[0][2]
        approval_id = next(b for b in blocks if b["type"] == "actions")["elements"][0]["value"]
        click = {
            "type": "block_actions",
            "user": {"id": "U_MOCK_L2"},
            "channel": {"id": "C_SOCKET"},
            "container": {"type": "message", "message_ts": "500.777", "channel_id": "C_SOCKET"},
            "actions": [{"action_id": "numi_approve", "value": approval_id}],
        }
        assert await _deliver(socket, "interactive", "env-2", click) == {"envelope_id": "env-2"}

    asyncio.run(scenario())
    assert len(posted) == 2
    assert "Action approved" in posted[1][1]


def test_over_the_socket_a_retry_is_handled_once_and_a_non_dba_never_reaches_the_agent(monkeypatch):
    agent_calls: list[str] = []

    def agent(request: httpx.Request) -> httpx.Response:
        agent_calls.append(request.url.path)
        return httpx.Response(200, json={"text": "ran", "status": "ok"})

    posted: list[str] = []

    async def capture(self, channel, text, blocks, thread_ts="", mention=""):
        posted.append(text)

    monkeypatch.setattr(SlackMessageSender, "post_message", capture)
    channels_app = create_channels_app(
        _settings(slack_app_token="xapp-test"), agent_transport=httpx.MockTransport(agent)
    )
    socket = channels_app.state.slack_socket

    def message(event_id: str, user: str) -> dict:
        return {
            "type": "event_callback",
            "event_id": event_id,
            "event": {"type": "message", "user": user, "text": "status", "channel": "C1", "ts": "1.1"},
        }

    async def scenario():
        await _deliver(socket, "events_api", "a", message("EvA", "U_MOCK_L2"))
        await _deliver(socket, "events_api", "b", message("EvA", "U_MOCK_L2"))  # Slack's retry
        await _deliver(socket, "events_api", "c", message("EvB", "U_MOCK_NONDBA"))
        await _deliver(socket, "interactive", "d", {
            "type": "block_actions", "user": {"id": "U_MOCK_NONDBA"}, "channel": {"id": "C1"},
            "actions": [{"action_id": "numi_approve", "value": "apr_x"}],
        })

    asyncio.run(scenario())
    assert agent_calls == ["/v1/chat"]
    assert posted == ["ran", "Sorry, this account isn't recognized as a DBA team member."]


def test_without_an_app_token_there_is_no_socket():
    assert create_channels_app(_settings()).state.slack_socket is None
