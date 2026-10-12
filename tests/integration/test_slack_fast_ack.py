"""Slack wants an answer within 3 seconds, or it delivers the event again.
Both Slack webhooks answer before the Agent is asked anything; the reply is
posted afterwards, from a background task. Checked at the ASGI level, where
the order of "response sent" and "Agent called" can be seen."""

from __future__ import annotations

import json
import time
import urllib.parse

import httpx
import pytest
from fastapi import FastAPI

from numi.channels.api.app import create_app as create_channels_app
from numi.channels.slack.sender import SlackMessageSender
from tests.integration.test_channels_api import _settings, _sign_slack


def _channels(order: list[str], monkeypatch):
    stub_agent = FastAPI()

    @stub_agent.post("/v1/chat")
    async def _chat(body: dict) -> dict:
        order.append("agent")
        return {"text": "Summary: all good."}

    @stub_agent.post("/v1/chat/events")
    async def _event(body: dict) -> dict:
        order.append("agent")
        return {"text": "Action approved.", "status": "ok"}

    async def _post_message(self, channel, text, blocks, thread_ts="", **kwargs):
        order.append("posted")
        return "200.001"

    async def _update_message(self, *args, **kwargs):
        order.append("card updated")

    monkeypatch.setattr(SlackMessageSender, "post_message", _post_message)
    monkeypatch.setattr(SlackMessageSender, "update_message", _update_message)
    settings = _settings()
    return settings, create_channels_app(settings, agent_transport=httpx.ASGITransport(app=stub_agent))


async def _call(app, path: str, body: bytes, headers: dict[str, str], order: list[str]) -> int:
    """One request straight through the ASGI app, noting when the response
    has gone out."""
    status = {}
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = message["status"]
        if message["type"] == "http.response.body" and not message.get("more_body"):
            order.append("response sent")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 1234),
        "server": ("channels", 8003),
    }
    await app(scope, receive, send)
    return status["code"]


def _signed(settings, body: bytes, content_type: str) -> dict[str, str]:
    ts = str(int(time.time()))
    return {
        "content-type": content_type,
        "x-slack-request-timestamp": ts,
        "x-slack-signature": _sign_slack(settings.slack_signing_secret, body, ts),
    }


@pytest.mark.asyncio
async def test_a_message_is_acknowledged_before_the_agent_is_asked(monkeypatch):
    order: list[str] = []
    settings, app = _channels(order, monkeypatch)
    event = {
        "type": "message",
        "user": "U_MOCK_L2",
        "text": "health on postgres-dev-02?",
        "channel": "C1",
        "ts": "1.1",
    }
    body = json.dumps({"type": "event_callback", "event_id": "Ev-fast-ack-1", "event": event}).encode()
    status = await _call(app, "/webhooks/slack", body, _signed(settings, body, "application/json"), order)
    assert status == 200
    assert order == ["response sent", "agent", "posted"]


@pytest.mark.asyncio
async def test_a_button_click_is_acknowledged_before_the_agent_is_asked(monkeypatch):
    order: list[str] = []
    settings, app = _channels(order, monkeypatch)
    payload = {
        "user": {"id": "U_MOCK_L3"},
        "channel": {"id": "C1"},
        "actions": [{"action_id": "numi_approve", "value": "appr_fastack0000000000000000"}],
        "message": {
            "ts": "2.2", "text": "card", "blocks": [{"type": "actions", "block_id": "numi_approval_x"}]
        },
    }
    body = urllib.parse.urlencode({"payload": json.dumps(payload)}).encode()
    headers = _signed(settings, body, "application/x-www-form-urlencoded")
    status = await _call(app, "/webhooks/slack/interactive", body, headers, order)
    assert status == 200
    assert order[:3] == ["response sent", "agent", "posted"]
