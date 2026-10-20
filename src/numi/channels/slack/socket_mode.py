"""Slack Socket Mode: Channels connects out to Slack over a WebSocket and
receives on it the same events and button clicks the webhooks would, so
Slack needs no public URL (no domain, tunnel or open port). On when
SLACK_APP_TOKEN is set: an app-level token (`xapp-...`) with the
`connections:write` scope.

The connection is the authentication: Slack hands a connection URL only to
the app-level token's holder, so there is no request signature to check.
Every message from Slack is acknowledged at once (Slack redelivers what it
hasn't heard back about within 3 seconds), then handed to Channels' own
handlers in the background. Slack asks for a reconnect every few hours
("disconnect"); a failed or dropped connection is retried with backoff, so
a Slack outage or a bad token never stops Channels.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from websockets.asyncio.client import connect as websocket_connect

from numi.common.observability import get_logger

logger = get_logger(__name__)

CONNECTIONS_OPEN_URL = "https://slack.com/api/apps.connections.open"

# (payload, retry_attempt): an Events API payload or an interactive one, as
# the webhooks receive them.
Handler = Callable[[dict[str, Any], int], Awaitable[None]]


class SlackSocketMode:
    def __init__(
        self,
        app_token: str,
        *,
        on_event: Handler,
        on_interactive: Handler,
        http_transport: httpx.AsyncBaseTransport | None = None,
        connect: Callable[[str], Any] = websocket_connect,
        max_backoff_seconds: float = 60.0,
    ):
        self._app_token = app_token
        self._handlers = {"events_api": on_event, "interactive": on_interactive}
        self._http_transport = http_transport
        self._connect = connect
        self._max_backoff_seconds = max_backoff_seconds
        self._tasks: set[asyncio.Task] = set()

    async def handle(self, message: dict[str, Any]) -> dict[str, str] | None:
        """One message off the socket: starts its handler in the background
        and returns the acknowledgement to send back (None when Slack expects
        none)."""
        envelope_id = message.get("envelope_id")
        if not envelope_id:
            return None
        handler = self._handlers.get(message.get("type", ""))
        if handler is not None:
            payload = message.get("payload") or {}
            retry_attempt = int(message.get("retry_attempt") or 0)
            task = asyncio.create_task(self._run_handler(handler, payload, retry_attempt))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return {"envelope_id": envelope_id}

    async def run(self) -> None:
        """Connect, read and reconnect, until cancelled."""
        failures = 0
        while True:
            try:
                url = await self._open_connection()
                async with self._connect(url) as socket:
                    failures = 0
                    async for raw in socket:
                        message = json.loads(raw)
                        kind = message.get("type")
                        if kind == "hello":
                            logger.info("slack_socket_connected")
                        elif kind == "disconnect":
                            logger.info("slack_socket_reconnect_requested", reason=message.get("reason"))
                            break
                        else:
                            ack = await self.handle(message)
                            if ack is not None:
                                await socket.send(json.dumps(ack))
                delay = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — a failed connection is retried, never fatal
                failures += 1
                delay = min(self._max_backoff_seconds, 2.0**failures)
                logger.warning(
                    "slack_socket_failed",
                    error_type=type(exc).__name__,
                    error=str(exc),
                    retry_in_seconds=delay,
                )
            await asyncio.sleep(delay)

    async def aclose(self) -> None:
        """Cancel the handlers still running (at shutdown)."""
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _open_connection(self) -> str:
        async with httpx.AsyncClient(transport=self._http_transport, timeout=15.0) as client:
            response = await client.post(
                CONNECTIONS_OPEN_URL, headers={"Authorization": f"Bearer {self._app_token}"}
            )
        body = response.json()
        if not body.get("ok") or not body.get("url"):
            raise RuntimeError(f"apps.connections.open: {body.get('error') or response.status_code}")
        return body["url"]

    async def _run_handler(self, handler: Handler, payload: dict[str, Any], retry_attempt: int) -> None:
        try:
            await handler(payload, retry_attempt)
        except Exception:
            logger.error("slack_socket_handler_failed", exc_info=True)
