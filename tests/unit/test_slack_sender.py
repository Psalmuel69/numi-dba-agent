"""Reproduces a live finding: conversation *context* was correctly
preserved across a threaded Slack reply (see `BotThreadRegistry`), but the
reply itself still posted as a plain, un-threaded channel message — right
context, wrong place in the Slack UI, so the conversation visibly jumped
out of the thread the DBA was having it in. `SlackMessageSender.post_message`
never sent `thread_ts` to Slack's API at all, regardless of what its caller
passed."""

from __future__ import annotations

from typing import Any

import pytest

from numi.channels.slack import sender as sender_module
from numi.channels.slack.sender import SlackMessageSender


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeAsyncClient:
    captured: list[dict[str, Any]] = []

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def post(self, path: str, headers=None, json=None):
        _FakeAsyncClient.captured.append(json)
        return _FakeResponse({"ok": True, "ts": "300.001"})


@pytest.fixture(autouse=True)
def _patch_httpx(monkeypatch):
    _FakeAsyncClient.captured = []
    monkeypatch.setattr(sender_module.httpx, "AsyncClient", _FakeAsyncClient)
    yield


@pytest.mark.asyncio
async def test_a_threaded_reply_carries_thread_ts_to_slack():
    sender = SlackMessageSender("xoxb-test-token")

    await sender.post_message("C123", "reply text", [], thread_ts="100.001")

    assert _FakeAsyncClient.captured[-1]["thread_ts"] == "100.001"


@pytest.mark.asyncio
async def test_an_unthreaded_reply_never_sends_a_thread_ts_key():
    """A reply to a plain, un-threaded message must stay un-threaded --
    Slack treats a present-but-empty `thread_ts` differently from an
    absent one in some clients, so the key must be omitted outright, not
    sent as ""."""
    sender = SlackMessageSender("xoxb-test-token")

    await sender.post_message("C123", "reply text", [])

    assert "thread_ts" not in _FakeAsyncClient.captured[-1]


@pytest.mark.asyncio
async def test_post_message_returns_the_real_posted_ts():
    sender = SlackMessageSender("xoxb-test-token")

    ts = await sender.post_message("C123", "reply text", [])

    assert ts == "300.001"
