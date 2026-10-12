"""Outgoing Slack message delivery.

Separated from the webhook handler so the handler's job stays limited to
"verify, identify, authorize, forward" (spec §4) — actually posting back to
Slack's Web API is an infrastructure concern with its own retry/error
handling, kept here.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from numi.channels.slack.blocks import to_slack_mrkdwn
from numi.common.observability import get_logger

logger = get_logger(__name__)

_SLACK_API = "https://slack.com/api"
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
# One retry, and only after a failure that certainly posted nothing: no
# connection, or Slack answering 429/5xx. A timeout after the request was
# sent may already have posted it, so it isn't retried (no duplicates).
_ATTEMPTS = 2
_MAX_RETRY_WAIT_SECONDS = 5.0


class SlackMessageSender:
    def __init__(self, bot_token: str):
        self._bot_token = bot_token

    async def post_message(
        self,
        channel: str,
        text: str,
        blocks: list[dict[str, Any]],
        thread_ts: str = "",
        mention: str = "",
    ) -> str | None:
        """Returns the posted message's own `ts`, or `None` if nothing was
        posted (no bot token configured, or Slack rejected it). Callers use it
        to remember "this message belongs to conversation X" (see `app.py`'s
        `BotThreadRegistry`), so a threaded reply TO this message is traced
        back to the conversation that produced it.

        `thread_ts`, when given, nests this message inside that Slack thread
        instead of posting a new top-level message, so the conversation stays
        where the DBA is having it. Callers pass the INCOMING event's own
        `thread_ts` verbatim (never that event's own `ts`): a reply to an
        un-threaded message stays un-threaded, and only a reply to a threaded
        message continues that thread."""
        if not self._bot_token:
            # Local development without a real Slack app configured — log
            # instead of calling a real (and unreachable) API.
            logger.info("slack_message_dev_stub", channel=channel, text=text, thread_ts=thread_ts)
            return None
        # `text` is the notification/preview fallback Slack shows outside
        # the blocks — same Markdown -> mrkdwn conversion as the blocks, so
        # a notification doesn't show `**`/`###` either.
        fallback = to_slack_mrkdwn(text)
        if mention == "here":
            # The one way a message pings the channel: asked for explicitly
            # by the caller, added here after rendering. `to_slack_mrkdwn`
            # removes any broadcast mention that was inside the text itself.
            fallback = f"<!here> {fallback}"
            blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "<!here>"}}, *blocks]
        payload: dict[str, Any] = {"channel": channel, "text": fallback, "blocks": blocks}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        body = await self._call("chat.postMessage", payload)
        if body is None:
            return None
        if not body.get("ok"):
            logger.error("slack_post_message_failed", error=body.get("error"))
            return None
        return body.get("ts")

    async def update_message(
        self, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
    ) -> None:
        """Rewrite an already-posted message in place (`chat.update`), e.g. to
        collapse an approval card's Approve/Reject buttons into a static
        resolved line once one is clicked, so a stale or duplicate decision
        isn't even offered. Requires the message's own `ts`."""
        if not self._bot_token:
            logger.info("slack_message_update_dev_stub", channel=channel, ts=ts, text=text)
            return
        body = await self._call("chat.update", {"channel": channel, "ts": ts, "text": text, "blocks": blocks})
        if body is not None and not body.get("ok"):
            logger.error("slack_update_message_failed", error=body.get("error"))

    async def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """One Slack Web API call: its JSON body, or None (logged) when Slack
        couldn't be reached or answered with an HTTP error. Never raises, so
        a Slack outage can't fail the request that wanted to post."""
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                async with httpx.AsyncClient(base_url=_SLACK_API, timeout=_TIMEOUT) as client:
                    response = await client.post(
                        f"/{method}",
                        headers={"Authorization": f"Bearer {self._bot_token}"},
                        json=payload,
                    )
                    response.raise_for_status()
                    return response.json()
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                failure, wait = type(exc).__name__, 1.0
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status != 429 and status < 500:
                    logger.error("slack_api_rejected", method=method, status=status)
                    return None
                failure, wait = f"HTTP {status}", _retry_after(exc.response)
            except (httpx.HTTPError, ValueError) as exc:
                # Sent, but no usable answer: it may have been posted.
                logger.error("slack_api_unanswered", method=method, error_type=type(exc).__name__)
                return None
            if attempt < _ATTEMPTS:
                logger.warning("slack_api_retrying", method=method, failure=failure, wait_seconds=wait)
                await asyncio.sleep(wait)
        logger.error("slack_api_unreachable", method=method, failure=failure, attempts=_ATTEMPTS)
        return None


def _retry_after(response: httpx.Response) -> float:
    try:
        return min(max(float(response.headers.get("Retry-After", 1)), 0.0), _MAX_RETRY_WAIT_SECONDS)
    except ValueError:
        return 1.0
