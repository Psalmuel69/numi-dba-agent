"""Reproduces a live finding: /playbooks' listing grew to 3,819 characters
as more playbooks were added, `render_reply_blocks` put the entire reply
text into one Slack `section` block with no length check, and Slack rejects
an ENTIRE message (`invalid_blocks`) the moment any one block's text
exceeds 3000 characters — not a truncation, not a partial post, nothing in
the channel at all. `slack_post_message_failed`/`invalid_blocks` showed up
in the logs; the DBA saw no reply and no error, indistinguishable from the
command silently doing nothing."""

from __future__ import annotations

from numi.agent.reply import AgentReply, ApprovalCard
from numi.channels.slack.blocks import _SECTION_TEXT_LIMIT, render_reply_blocks


def test_short_text_still_produces_exactly_one_section_block():
    reply = AgentReply(text="Registered servers:\n- postgres-dev-02")
    blocks = render_reply_blocks(reply)
    assert len(blocks) == 1
    assert blocks[0]["text"]["text"] == reply.text


def test_the_exact_live_reproduction_a_3819_character_reply_never_produces_an_oversized_block():
    lines = [f"- playbook_{i}: a fixed diagnostic sequence for scenario {i}" for i in range(60)]
    text = "I automatically follow one of these fixed diagnostic sequences:\n" + "\n".join(lines)
    assert len(text) > 3000, "test setup should reproduce a genuinely oversized reply"

    blocks = render_reply_blocks(AgentReply(text=text))

    assert len(blocks) > 1, "an oversized reply must split across multiple blocks"
    for block in blocks:
        assert len(block["text"]["text"]) <= _SECTION_TEXT_LIMIT
    # No content lost in the split — rejoining every chunk with the line
    # break each split consumed reconstructs the original text exactly.
    assert "\n".join(b["text"]["text"] for b in blocks) == text


def test_a_split_never_lands_mid_line_when_a_clean_break_is_available():
    lines = [f"line {i}: {'x' * 50}" for i in range(100)]
    text = "\n".join(lines)

    blocks = render_reply_blocks(AgentReply(text=text))

    rejoined = "\n".join(b["text"]["text"] for b in blocks)
    assert rejoined == text
    for block in blocks:
        for line in block["text"]["text"].split("\n"):
            assert line in lines


def test_a_single_line_longer_than_the_limit_is_hard_split_rather_than_left_oversized():
    text = "x" * 5000
    blocks = render_reply_blocks(AgentReply(text=text))
    assert len(blocks) == 2
    assert all(len(b["text"]["text"]) <= _SECTION_TEXT_LIMIT for b in blocks)
    assert blocks[0]["text"]["text"] + blocks[1]["text"]["text"] == text


def test_approval_card_blocks_still_come_after_a_chunked_text():
    lines = [f"- playbook_{i}: a longer diagnostic sequence description {i}" for i in range(120)]
    text = "\n".join(lines)
    assert len(text) > _SECTION_TEXT_LIMIT

    reply = AgentReply(
        text=text,
        status="approval_required",
        approval_card=ApprovalCard(
            approval_id="appr1",
            tool_id="database.kill_session",
            target_summary="postgres-dev-02",
            reason="Clearing the blocking chain.",
            risk_level="HIGH",
            blast_radius="SINGLE_OBJECT",
        ),
    )

    blocks = render_reply_blocks(reply)

    # divider + approval-details section + actions block still present, in
    # order, after the (now possibly multi-block) chunked reply text.
    assert blocks[-3]["type"] == "divider"
    assert blocks[-2]["type"] == "section"
    assert blocks[-1]["type"] == "actions"
    assert blocks[-1]["block_id"] == "numi_approval_appr1"
    # Every text block before the divider is within Slack's limit.
    for block in blocks[:-3]:
        assert len(block["text"]["text"]) <= _SECTION_TEXT_LIMIT
