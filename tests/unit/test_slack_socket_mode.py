"""Slack Socket Mode's connection (channels.slack.socket_mode), against a
fake Slack: every envelope is acknowledged at once and handled in the
background, Slack's reconnect requests are honoured, and a refused token or
a dropped connection is retried with backoff, never fatal."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from numi.channels.slack import socket_mode
from numi.channels.slack.socket_mode import SlackSocketMode


class _FakeSocket:
    def __init__(self, messages, sent):
        self._messages = [json.dumps(m) for m in messages]
        self._sent = sent

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)

    async def send(self, text):
        self._sent.append(json.loads(text))


def _slack(connections, *, open_ok=True):
    """`connections`: the messages Slack sends on each successive connection."""
    opened, sent = [], []

    def http(request: httpx.Request) -> httpx.Response:
        opened.append(request.headers["authorization"])
        if not open_ok:
            return httpx.Response(200, json={"ok": False, "error": "invalid_auth"})
        return httpx.Response(200, json={"ok": True, "url": f"wss://slack.test/link/{len(opened)}"})

    def connect(url):
        index = int(url.rsplit("/", 1)[1]) - 1
        if index >= len(connections):
            raise asyncio.CancelledError  # end of the scripted conversation
        return _FakeSocket(connections[index], sent)

    return httpx.MockTransport(http), connect, opened, sent


def _envelope(kind, envelope_id, payload, retry_attempt=0):
    return {"type": kind, "envelope_id": envelope_id, "payload": payload, "retry_attempt": retry_attempt}


async def _run(client):
    with pytest.raises(asyncio.CancelledError):
        await client.run()
    await asyncio.gather(*client._tasks)


async def test_every_envelope_is_acknowledged_and_handled_and_a_reconnect_request_is_honoured(monkeypatch):
    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr(socket_mode.asyncio, "sleep", no_sleep)
    events, clicks = [], []

    async def on_event(payload, retry_attempt):
        events.append((payload, retry_attempt))

    async def on_interactive(payload, retry_attempt):
        clicks.append(payload)

    transport, connect, opened, sent = _slack(
        [
            [
                {"type": "hello"},
                _envelope("events_api", "e1", {"type": "event_callback", "event_id": "Ev1"}),
                _envelope("interactive", "e2", {"type": "block_actions"}),
                _envelope("slash_commands", "e3", {"command": "/numi"}),  # acknowledged, not handled
                {"type": "disconnect", "reason": "refresh_requested"},
                _envelope("events_api", "never", {}),  # after the disconnect: not read
            ],
            [_envelope("events_api", "e4", {"type": "event_callback", "event_id": "Ev1"}, retry_attempt=1)],
        ]
    )
    client = SlackSocketMode(
        "xapp-test", on_event=on_event, on_interactive=on_interactive,
        http_transport=transport, connect=connect,
    )
    await _run(client)

    assert opened == ["Bearer xapp-test"] * 3  # the first, the reconnect, then the end of the script
    assert sent == [{"envelope_id": e} for e in ("e1", "e2", "e3", "e4")]
    event = {"type": "event_callback", "event_id": "Ev1"}
    assert events == [(event, 0), (event, 1)]  # the retry carries Slack's attempt number
    assert clicks == [{"type": "block_actions"}]


async def test_a_refused_token_is_retried_with_growing_backoff_never_fatal(monkeypatch):
    delays = []

    async def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(socket_mode.asyncio, "sleep", sleep)

    async def unused(payload, retry_attempt):
        raise AssertionError("no envelope arrives")

    transport, connect, opened, _sent = _slack([], open_ok=False)
    client = SlackSocketMode(
        "xapp-revoked", on_event=unused, on_interactive=unused, http_transport=transport, connect=connect,
        max_backoff_seconds=10,
    )
    await _run(client)
    assert delays == [2.0, 4.0, 8.0, 10.0]
    assert len(opened) == 4


async def test_a_failing_handler_is_logged_and_the_connection_carries_on(monkeypatch):
    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr(socket_mode.asyncio, "sleep", no_sleep)
    handled = []

    async def on_event(payload, retry_attempt):
        handled.append(payload["n"])
        if payload["n"] == 1:
            raise RuntimeError("boom")

    transport, connect, _opened, sent = _slack(
        [[_envelope("events_api", "a", {"n": 1}), _envelope("events_api", "b", {"n": 2})]]
    )
    client = SlackSocketMode(
        "xapp-test", on_event=on_event, on_interactive=on_event, http_transport=transport, connect=connect
    )
    await _run(client)
    assert sent == [{"envelope_id": "a"}, {"envelope_id": "b"}]
    assert handled == [1, 2]
