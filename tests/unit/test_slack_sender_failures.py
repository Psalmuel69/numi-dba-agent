"""Slack can be slow or unreachable. `SlackMessageSender` never raises for
that: it retries once when the message certainly wasn't posted (no
connection, or Slack's 429/5xx) and otherwise reports nothing posted (None),
so a Slack outage can't fail the request that wanted to post. A timeout
after the request was sent isn't retried: Slack may already have posted it."""

from __future__ import annotations

import httpx
import pytest

from numi.channels.slack import sender as sender_module
from numi.channels.slack.sender import SlackMessageSender

_REQUEST = httpx.Request("POST", "https://slack.com/api/chat.postMessage")


def _status(code: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(code, headers=headers or {}, json={"ok": False}, request=_REQUEST)


def _ok() -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "ts": "300.001"}, request=_REQUEST)


@pytest.fixture
def slack(monkeypatch):
    """A scripted Slack: each call takes the next outcome (a response, or an
    exception to raise)."""
    script: list = []
    calls: list[dict] = []
    waits: list[float] = []

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def post(self, path, headers=None, json=None):
            calls.append(json)
            outcome = script.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    async def _sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(sender_module.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(sender_module.asyncio, "sleep", _sleep)
    return script, calls, waits


async def test_a_connection_failure_is_retried_once_and_the_message_still_posts(slack):
    script, calls, waits = slack
    script += [httpx.ConnectTimeout("connect timed out"), _ok()]
    assert await SlackMessageSender("xoxb-test").post_message("C1", "hello", []) == "300.001"
    assert len(calls) == 2 and waits == [1.0]


async def test_slack_unreachable_twice_means_nothing_posted_not_an_exception(slack):
    script, calls, _ = slack
    script += [httpx.ConnectError("refused"), httpx.ConnectTimeout("connect timed out")]
    assert await SlackMessageSender("xoxb-test").post_message("C1", "hello", []) is None
    assert len(calls) == 2


async def test_a_timeout_after_sending_is_not_retried(slack):
    script, calls, _ = slack
    script += [httpx.ReadTimeout("read timed out"), _ok()]
    assert await SlackMessageSender("xoxb-test").post_message("C1", "hello", []) is None
    assert len(calls) == 1  # Slack may have posted it: no duplicate


async def test_rate_limited_waits_as_slack_asks_up_to_a_cap(slack):
    script, calls, waits = slack
    script += [_status(429, {"Retry-After": "30"}), _ok()]
    assert await SlackMessageSender("xoxb-test").post_message("C1", "hello", []) == "300.001"
    assert waits == [5.0]


async def test_a_client_error_is_not_retried(slack):
    script, calls, _ = slack
    script += [_status(400)]
    assert await SlackMessageSender("xoxb-test").post_message("C1", "hello", []) is None
    assert len(calls) == 1


async def test_updating_a_card_never_raises_either(slack):
    script, calls, _ = slack
    script += [httpx.ConnectTimeout("x"), httpx.ConnectTimeout("x")]
    await SlackMessageSender("xoxb-test").update_message("C1", "300.001", "resolved", [])
    assert len(calls) == 2
