"""Outgoing Slack message delivery.

Separated from the webhook handler so the handler's job stays limited to
"verify, identify, authorize, forward" (spec §4) — actually posting back to
Slack's Web API is an infrastructure concern with its own retry/error
handling, kept here.
"""

from __future__ import annotations

from typing import Any

import httpx

from numi.channels.slack.blocks import to_slack_mrkdwn
from numi.common.observability import get_logger

logger = get_logger(__name__)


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
        async with httpx.AsyncClient(base_url="https://slack.com/api") as client:
            response = await client.post(
                "/chat.postMessage",
                headers={"Authorization": f"Bearer {self._bot_token}"},
                json=payload,
            )
            response.raise_for_status()
            body = response.json()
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
        async with httpx.AsyncClient(base_url="https://slack.com/api") as client:
            response = await client.post(
                "/chat.update",
                headers={"Authorization": f"Bearer {self._bot_token}"},
                json={"channel": channel, "ts": ts, "text": text, "blocks": blocks},
            )
            response.raise_for_status()
            body = response.json()
            if not body.get("ok"):
                logger.error("slack_update_message_failed", error=body.get("error"))
