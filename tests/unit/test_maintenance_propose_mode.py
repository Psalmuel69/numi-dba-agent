"""Numi suggests maintenance; a DBA schedules it from chat (MAINTENANCE_MODE
"propose", the default). Numi never runs it on its own in that mode."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from numi.agent.autonomy.incidents import IncidentManager
from numi.agent.autonomy.maintenance import NOT_NEEDED, PENDING, TOO_LARGE, MaintenanceManager, build_plan
from numi.agent.reply import AgentReply, ApprovalCard
from numi.channels.slack.blocks import render_reply_blocks
from numi.channels.teams.cards import render_reply_card
from numi.common.config import Settings
from numi.common.models.incident import IncidentState
from tests.unit.test_autonomy_incidents import FakeNotifier
from tests.unit.test_autonomy_maintenance import DEV, PROD, MaintenanceClient, _frag, _stale


def _manager(client, mode="propose"):
    notifier = FakeNotifier()
    incidents = IncidentManager(tool_client=client, notifier=notifier, channel_id="C")
    return MaintenanceManager(tool_client=client, incidents=incidents, mode=mode), notifier


def test_propose_is_the_default_mode():
    assert Settings(_env_file=None).maintenance_mode == "propose"


def test_as_a_suggestion_a_production_rebuild_can_be_scheduled_and_a_huge_one_cannot():
    plan = build_plan(
        PROD, [_frag("lines", "ix_lines", 70), _frag("big", "ix_big", 90, pages=900_000)], propose=True
    )
    assert [i["status"] for i in plan] == [TOO_LARGE, PENDING]


@pytest.mark.asyncio
async def test_the_review_suggests_and_says_how_to_schedule_it():
    client = MaintenanceClient({"Sales": [_stale("orders", 50), _frag("lines", "ix_lines", 70)]}, [])
    manager, notifier = _manager(client)
    task = await manager.review(PROD, ["Sales"])
    assert task.title == "Maintenance suggested on analytics-postgres-prod"
    text = notifier.posts[0][1]
    assert "Maintenance suggested on analytics-postgres-prod" in text
    assert "Numi won't run these on its own" in text
    assert "“schedule statistics updates and index rebuilds on analytics-postgres-prod tonight at 2am" in text
    assert "change ticket CHG-1234" in text
    assert "production needs a change ticket and an approval" in text
    assert all(i["status"] == PENDING for i in task.evidence["items"])


@pytest.mark.asyncio
async def test_nothing_runs_in_the_window_in_propose_mode():
    from numi.agent.autonomy.runtime import AutonomyRuntime

    runtime = AutonomyRuntime(
        settings=Settings(_env_file=None, maintenance_mode="propose"),
        tool_client=SimpleNamespace(),
        notifier=FakeNotifier(),
    )
    ran = []

    async def run_window(server, now):
        ran.append(server)

    async def review(server):
        return None

    runtime.maintenance.run_window = run_window  # type: ignore[method-assign]
    runtime.review_maintenance = review  # type: ignore[method-assign]
    await runtime._maintenance_step(DEV, first_cycle=True)
    assert ran == []
    runtime.maintenance.mode = "auto"
    await runtime._maintenance_step(DEV, first_cycle=True)
    assert ran == [DEV]


@pytest.mark.asyncio
async def test_the_suggestions_close_once_everything_is_done_or_no_longer_needed():
    client = MaintenanceClient({"Sales": [_stale("orders", 50)]}, [])
    manager, notifier = _manager(client)
    task = await manager.review(DEV, ["Sales"])
    client.candidates["Sales"] = []  # a scheduled run (or a DBA) did it
    await manager.review(DEV, ["Sales"])
    closed = await client.get_incident(task.incident_id)
    assert closed.state == IncidentState.RESOLVED
    assert [i["status"] for i in closed.evidence["items"]] == [NOT_NEEDED]
    assert "Nothing left to suggest on sqlserver-dev-01" in notifier.posts[-1][1]


def test_a_schedule_card_says_what_it_is_and_labels_its_buttons():
    card = ApprovalCard(
        approval_id="msch_01M4EA6V0CMTG29D0A9SEX5BVW",
        tool_id="maintenance schedule",
        target_summary="postgres-dev-02 / TestDatabase",
        reason="Statistics updates: Every day at 02:00 UTC",
        risk_level="development",
        blast_radius="Up to 5 table(s) per run",
        expires_in_seconds=5 * 3600,
        title="CONFIRM MAINTENANCE SCHEDULE",
        approve_label="Confirm",
        reject_label="Cancel",
    )
    blocks = render_reply_blocks(AgentReply(text="Here it is", approval_card=card))
    section = blocks[-2]["text"]["text"]
    assert section.startswith("*CONFIRM MAINTENANCE SCHEDULE*") and "*Expires in:* 5 hours" in section
    buttons = blocks[-1]["elements"]
    assert [b["text"]["text"] for b in buttons] == ["Confirm", "Cancel"]
    assert {b["value"] for b in buttons} == {card.approval_id}

    teams = render_reply_card(AgentReply(text="Here it is", approval_card=card))
    assert teams["body"][1]["text"] == "CONFIRM MAINTENANCE SCHEDULE"
    assert [a["title"] for a in teams["actions"]] == ["Confirm", "Cancel"]


def test_an_action_card_is_unchanged():
    card = ApprovalCard(
        approval_id="appr_1",
        tool_id="database.kill_session",
        target_summary="x",
        reason="y",
        risk_level="MEDIUM",
        blast_radius="LOW",
    )
    blocks = render_reply_blocks(AgentReply(text="t", approval_card=card))
    assert blocks[-2]["text"]["text"].startswith("*AI DBA ACTION REQUIRES APPROVAL*")
    assert "*Expires in:* 10 minutes" in blocks[-2]["text"]["text"]
    assert [b["text"]["text"] for b in blocks[-1]["elements"]] == ["Approve", "Reject"]


def test_the_help_text_says_maintenance_can_be_scheduled():
    from numi.agent.orchestrator import _HELP_TEXT

    assert "I can schedule maintenance too" in _HELP_TEXT and "/maintenance [review | schedules" in _HELP_TEXT


@pytest.mark.asyncio
async def test_slash_approve_of_a_schedule_goes_to_the_schedule():
    from numi.agent.context_manager import ContextManager
    from numi.agent.llm.registry import LLMRegistry
    from numi.agent.orchestrator import AgentOrchestrator
    from tests.unit.test_incident_thread_context import _LLM, _Tools

    orchestrator = AgentOrchestrator(LLMRegistry.for_testing(_LLM()), _Tools(), ContextManager())
    seen = []

    async def decide(schedule_id, decision, channel, account):
        seen.append((schedule_id, decision, account))
        return AgentReply(text="ok")

    orchestrator.schedules.decide = decide  # type: ignore[method-assign]
    sid = "msch_01M4EA6V0CMTG29D0A9SEX5BVW"
    for verb in ("approve", "reject"):
        await orchestrator.handle_message(
            channel="slack",
            channel_account_id="U1",
            conversation_id="slack:C1:1790000000.000100",
            channel_thread_id="1790000000.000100",
            message=f"/{verb} {sid}",
        )
    assert seen == [(sid, "approve", "U1"), (sid, "reject", "U1")]
