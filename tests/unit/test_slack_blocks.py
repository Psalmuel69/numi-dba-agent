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
from numi.channels.slack.blocks import (
    _SECTION_TEXT_LIMIT,
    render_reply_blocks,
    resolve_approval_blocks,
    to_slack_mrkdwn,
)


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


# --- Markdown -> Slack mrkdwn ----------------------------------------------
# Live finding: the comprehensive health summary arrived as ordinary Markdown
# ("### Comprehensive Health Check Summary", "- **Availability:** ...") and
# Slack showed the `###` and `**` literally.


def test_double_star_bold_becomes_slack_bold():
    assert to_slack_mrkdwn("- **Availability:** Server is up") == "- *Availability:* Server is up"


def test_a_markdown_heading_becomes_a_bold_line():
    text = "### Comprehensive Health Check Summary\n- **Logs:** fine"
    assert to_slack_mrkdwn(text) == "*Comprehensive Health Check Summary*\n- *Logs:* fine"


def test_bold_inside_a_heading_does_not_double_up():
    assert to_slack_mrkdwn("## **Summary**") == "*Summary*"


def test_star_bullets_become_bullet_characters_but_dashes_are_left_alone():
    assert to_slack_mrkdwn("* one\n  + two\n- three") == "• one\n  • two\n- three"


def test_markdown_links_become_slack_links():
    assert (
        to_slack_mrkdwn("see [the runbook](https://example.com/r)")
        == "see <https://example.com/r|the runbook>"
    )


def test_code_spans_and_blocks_are_left_exactly_as_written():
    text = "run `SELECT **x** FROM t` then\n```\n### not a heading\n**not bold**\n```"
    assert to_slack_mrkdwn(text) == text


def test_text_that_is_already_slack_mrkdwn_passes_through_unchanged():
    text = "*AI DBA ACTION REQUIRES APPROVAL*\n*Risk:* CRITICAL\n_italic_"
    assert to_slack_mrkdwn(text) == text


def test_rendered_reply_blocks_carry_the_converted_text():
    blocks = render_reply_blocks(AgentReply(text="### Summary\n- **Backups:** none recorded"))
    assert blocks[0]["text"]["text"] == "*Summary*\n- *Backups:* none recorded"


def test_a_superseded_card_is_collapsed_without_claiming_a_decision():
    """A stale card's click decided nothing (see AgentReply.approval_superseded)
    — it must never be relabelled "Approved by ..."."""
    card_blocks = [{"type": "actions", "block_id": "numi_approval_appr_old", "elements": []}]

    rebuilt = resolve_approval_blocks(card_blocks, "appr_old", "superseded", "A. Approver")

    text = rebuilt[0]["elements"][0]["text"]
    assert "Superseded" in text and "nothing was run" in text
    assert "Approved" not in text and "A. Approver" not in text


def test_a_heading_written_right_after_a_label_is_converted_too():
    """Live: "Summary: ### Availability" left a literal `###` in Slack."""
    assert to_slack_mrkdwn("Summary: ### Availability\nThe server is up.") == (
        "Summary: *Availability*\nThe server is up."
    )
