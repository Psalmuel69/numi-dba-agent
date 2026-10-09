"""Slack Block Kit rendering for Agent replies (spec §16).

Purely presentational — the `action_id`/`value` encoding here carries an
`approval_id` for the button click handler to forward, but clicking a
button is never itself trusted as an approval; see
`channels.api.app`'s interactive-action handler, which re-verifies
everything through the Agent -> Gateway path exactly like any other request.
"""

from __future__ import annotations

import re
from typing import Any

from numi.agent.reply import AgentReply, expires_in_words

# Standard Markdown -> Slack mrkdwn. Verified live: model-written replies
# (e.g. the comprehensive health summary) arrive as ordinary Markdown —
# "### Comprehensive Health Check Summary", "- **Availability:** ..." — and
# Slack showed the `###` and `**` literally, since its own markup is
# `*bold*`, with no headings at all.
_CODE_SPAN_RE = re.compile(r"(```.*?```|`[^`\n]+`)", re.DOTALL)
_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]+(.+?)[ \t#]*$", re.MULTILINE)
# A heading the model wrote right after a label on the same line — verified
# live: "Summary: ### Availability".
_INLINE_HEADING_RE = re.compile(r"(:[ \t]+)#{1,6}[ \t]+(.+?)[ \t#]*$", re.MULTILINE)
_STAR_BULLET_RE = re.compile(r"^([ \t]*)[*+][ \t]+", re.MULTILINE)
_BOLD_STARS_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_BOLD_UNDERSCORES_RE = re.compile(r"__(?=\S)(.+?)(?<=\S)__")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")


# Slack's broadcast mentions: <!here>, <!channel>, <!everyone>, and user
# groups <!subteam^ID>. Stripped from all rendered text, so nothing a model
# writes — or any text echoed from a database — can ping a channel. The
# monitor's P1 @here is added separately (SlackMessageSender.post_message).
_BROADCAST_MENTION_RE = re.compile(r"<!(?:here|channel|everyone|subteam\^[^>]*)(?:\|[^>]*)?>")


def to_slack_mrkdwn(text: str) -> str:
    """Convert the Markdown a model writes into Slack's mrkdwn:
    `**bold**`/`__bold__` -> `*bold*`, `### Heading` -> a bold line,
    `* item` -> `• item`, `[label](url)` -> `<url|label>`. Code spans and
    fenced blocks are left exactly as written, and text that is already
    mrkdwn (Numi's own `*bold*`) passes through unchanged. Broadcast
    mentions are removed everywhere."""
    text = _BROADCAST_MENTION_RE.sub("", text)
    parts = _CODE_SPAN_RE.split(text)
    for i in range(0, len(parts), 2):  # odd indexes are code — untouched
        part = parts[i]
        part = _HEADING_RE.sub(lambda m: "*" + m.group(1).replace("**", "") + "*", part)
        part = _INLINE_HEADING_RE.sub(
            lambda m: m.group(1) + "*" + m.group(2).replace("**", "") + "*", part
        )
        part = _STAR_BULLET_RE.sub(r"\1• ", part)
        part = _BOLD_STARS_RE.sub(r"*\1*", part)
        part = _BOLD_UNDERSCORES_RE.sub(r"*\1*", part)
        part = _LINK_RE.sub(r"<\2|\1>", part)
        parts[i] = part
    return "".join(parts)

# Slack rejects an entire message (invalid_blocks) if any single section
# block's text exceeds this many characters — not just truncates or drops
# that block. Reproduces a live finding: /playbooks' listing grew to 3,819
# characters as more playbooks were added, `render_reply_blocks` put the
# whole thing in one block with no length check, and every /playbooks
# request since then silently failed to post at all — `slack_post_message_
# failed`/`invalid_blocks` in the logs, nothing in the channel, no error
# surfaced to the DBA. A small margin under Slack's own 3000 so a chunk
# boundary landing mid multi-byte character never tips it over.
_SECTION_TEXT_LIMIT = 2900


def _text_blocks(text: str) -> list[dict[str, Any]]:
    """One or more `section` blocks covering `text` in full, none over
    `_SECTION_TEXT_LIMIT`. Splits on line boundaries so a chunk break never
    lands mid-sentence when avoidable; a single line longer than the limit
    (not seen in practice, but not impossible) is hard-split rather than
    left oversized, since an oversized block is exactly the failure this
    exists to prevent."""
    lines = text.split("\n")
    chunks: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= _SECTION_TEXT_LIMIT:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        while len(line) > _SECTION_TEXT_LIMIT:
            chunks.append(line[:_SECTION_TEXT_LIMIT])
            line = line[_SECTION_TEXT_LIMIT:]
        current = line
    if current:
        chunks.append(current)
    return [{"type": "section", "text": {"type": "mrkdwn", "text": chunk}} for chunk in chunks]


def render_reply_blocks(reply: AgentReply) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = _text_blocks(to_slack_mrkdwn(reply.text))
    if reply.approval_card is not None:
        card = reply.approval_card
        blocks.append({"type": "divider"})
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*{card.title}*\n"
                        f"*Operation:* `{card.tool_id}`\n"
                        f"*Target:* {card.target_summary}\n"
                        f"*Reason:* {to_slack_mrkdwn(card.reason)}\n"
                        f"*Risk:* {card.risk_level}\n"
                        f"*Blast radius:* {card.blast_radius}\n"
                        f"*Expires in:* {expires_in_words(card.expires_in_seconds)}"
                    ),
                },
            }
        )
        blocks.append(
            {
                "type": "actions",
                "block_id": f"numi_approval_{card.approval_id}",
                "elements": [
                    {
                        "type": "button",
                        "style": "primary",
                        "text": {"type": "plain_text", "text": card.approve_label},
                        "action_id": "numi_approve",
                        "value": card.approval_id,
                    },
                    {
                        "type": "button",
                        "style": "danger",
                        "text": {"type": "plain_text", "text": card.reject_label},
                        "action_id": "numi_reject",
                        "value": card.approval_id,
                    },
                ],
            }
        )
    return blocks


def resolve_approval_blocks(
    original_blocks: list[dict[str, Any]], approval_id: str, decision: str, decided_by: str
) -> list[dict[str, Any]]:
    """Rebuild a posted approval card's blocks with its `actions` block (the
    Approve/Reject buttons) replaced by a static resolved line — used to
    collapse both buttons the instant either is clicked, via `chat.update`,
    rather than leaving a resolved card sitting there fully clickable
    forever. Slack buttons have no "disabled but still visible" state to
    toggle; swapping the interactive block for a plain one (same pattern
    real Slack apps — GitHub, PagerDuty, ...— use for this) is what actually
    removes them. Matches on `block_id` (`numi_approval_{approval_id}`, set
    when the card was first rendered above) rather than block position or
    type, so it only ever touches the one block that was this specific
    card's own buttons — never a coincidentally-shaped block belonging to
    a different message. `original_blocks` is Slack's own echo of the
    message being acted on (`payload["message"]["blocks"]`), not anything
    reconstructed from the Agent's reply, since the reply for an
    approve/reject *decision* carries no approval_card of its own (it's
    already resolved by the time this handler gets it back)."""
    if decision == "superseded":
        # Nothing was decided on this card — a newer proposal replaced it
        # (see AgentReply.approval_superseded).
        resolved_text = "⚠️ *Superseded* — a newer proposal replaced this card; nothing was run"
    else:
        icon = "✅" if decision == "approve" else "❌"
        label = "Approved" if decision == "approve" else "Rejected"
        resolved_text = f"{icon} *{label}* by {decided_by}"
    resolved_block_id = f"numi_approval_{approval_id}"
    rebuilt: list[dict[str, Any]] = []
    for block in original_blocks:
        if block.get("block_id") == resolved_block_id:
            rebuilt.append(
                {
                    "type": "context",
                    "elements": [{"type": "mrkdwn", "text": resolved_text}],
                }
            )
        else:
            rebuilt.append(block)
    return rebuilt
