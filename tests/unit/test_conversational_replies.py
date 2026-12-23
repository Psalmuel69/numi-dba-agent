"""Small talk and off-topic messages get a natural reply that knows the
conversation, not the same fixed help text every time; the fixed text is
only the fallback when no LLM can answer."""

from __future__ import annotations

import pytest

from numi.agent.orchestrator import _HELP_TEXT
from numi.agent.planner.actions import IntentExtraction
from tests.unit.test_live_slack_run_fixes import _orchestrator, _say


class _ChattyLLM:
    def __init__(self, intent, *, fail=False):
        self.intent = intent
        self.fail = fail
        self.calls = []

    async def extract_intent(self, *args, **kwargs):
        return self.intent

    async def converse(self, *, message, history):
        self.calls.append((message, history))
        if self.fail:
            raise RuntimeError("provider down")
        return "Anytime! Glad the rewrite helped."


def _with(llm):
    from numi.agent.llm.registry import LLMRegistry

    orchestrator = _orchestrator()
    orchestrator._llm_registry = LLMRegistry.for_testing(llm)
    return orchestrator


@pytest.mark.asyncio
async def test_small_talk_gets_a_reply_that_knows_the_conversation():
    llm = _ChattyLLM(IntentExtraction(is_dba_task=False, is_greeting_or_chitchat=True))
    orchestrator = _with(llm)
    await _say(orchestrator, "hi numi")
    reply = await _say(orchestrator, "thanks, that was great")

    assert reply.text == "Anytime! Glad the rewrite helped." and reply.status == "ok"
    message, history = llm.calls[-1]
    assert message == "thanks, that was great" and "hi numi" in history


@pytest.mark.asyncio
async def test_the_fixed_text_is_only_the_fallback():
    llm = _ChattyLLM(IntentExtraction(is_dba_task=False, is_greeting_or_chitchat=True), fail=True)
    reply = await _say(_with(llm), "hello")
    assert reply.text == _HELP_TEXT


@pytest.mark.asyncio
async def test_the_same_question_twice_in_a_row_is_reworded():
    from numi.agent.orchestrator import _ENGINE_QUESTION, _ENGINE_QUESTION_AGAIN

    intent = IntentExtraction(is_dba_task=True, sql_request="write")
    orchestrator = _with(_ChattyLLM(intent))
    first = await _say(orchestrator, "how would I list duplicate emails")
    second = await _say(orchestrator, "how would I find orphaned orders")
    assert (first.text, second.text) == (_ENGINE_QUESTION, _ENGINE_QUESTION_AGAIN)


@pytest.mark.asyncio
async def test_a_maintenance_question_in_any_words_is_answered_not_investigated():
    intent = IntentExtraction(is_dba_task=True, maintenance="list")
    orchestrator = _with(_ChattyLLM(intent))
    seen = []

    async def _list_reply():
        seen.append("list")
        from numi.agent.reply import AgentReply

        return AgentReply(text="**Maintenance schedules** …")

    orchestrator.schedules.list_reply = _list_reply
    reply = await _say(orchestrator, "what's booked to run this week?")
    assert seen == ["list"] and reply.text.startswith("**Maintenance schedules**")


@pytest.mark.asyncio
async def test_maintenance_advice_is_only_for_a_question_not_an_order():
    orchestrator = _with(_ChattyLLM(IntentExtraction(is_dba_task=True, maintenance="advice")))
    state = orchestrator._context.get_or_create("c", "slack", "", "U123")
    intent = IntentExtraction(is_dba_task=True, maintenance="advice")
    assert (
        await orchestrator._maybe_maintenance_from_intent(
            state, intent, "rebuild the indexes on kika-prod now", "slack", "U123"
        )
        is None
    )


class _DiscussingLLM(_ChattyLLM):
    def __init__(self, reply="Not urgent: only one client connection is open.", **intent):
        super().__init__(IntentExtraction(is_dba_task=True, discusses_earlier=True, **intent))
        self.reply = reply

    async def converse(self, *, message, history, discuss=False):
        assert discuss
        self.calls.append((message, history))
        return self.reply


def _after_a_finding(llm):
    from numi.agent.context_manager import remember_turn

    orchestrator = _with(llm)
    state = orchestrator._context.get_or_create("conv1", "slack", "", "U123")
    remember_turn(state, "check connections on kika-prod", "18 of 20 connections are in use.")
    started = []

    async def _investigate(*args):
        from numi.agent.reply import AgentReply

        started.append(args)
        return AgentReply(text="investigating")

    orchestrator._start_fresh_investigation = _investigate
    return orchestrator, started


@pytest.mark.asyncio
async def test_a_question_about_a_finding_is_answered_without_new_checks():
    llm = _DiscussingLLM()
    orchestrator, started = _after_a_finding(llm)
    reply = await _say(orchestrator, "is that something I should worry about?")
    assert reply.text.startswith("Not urgent") and not started
    assert "18 of 20 connections" in llm.calls[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["NEEDS_CHECK", ""])
async def test_a_question_the_findings_cannot_answer_is_investigated(answer):
    orchestrator, started = _after_a_finding(_DiscussingLLM(answer))
    assert (await _say(orchestrator, "is that getting worse?")).text == "investigating" and started


@pytest.mark.asyncio
async def test_an_order_or_a_first_message_is_never_treated_as_discussion():
    llm = _DiscussingLLM()
    orchestrator, started = _after_a_finding(llm)
    await _say(orchestrator, "kill session 53")
    await _say(orchestrator, "is that bad?", conversation_id="brand-new")
    assert len(started) == 2 and not llm.calls


@pytest.mark.asyncio
async def test_a_reply_under_a_posted_report_knows_the_report():
    import httpx

    from numi.agent.scheduled_report import ChannelsDigestPublisher
    from numi.common.service_auth import ServiceTokenIssuer

    llm = _DiscussingLLM()
    orchestrator, _ = _after_a_finding(llm)
    publisher = ChannelsDigestPublisher(
        "http://channels",
        ServiceTokenIssuer("test-secret", "numi-internal"),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True, "ts": "17.1"})),
        remember=orchestrator._context.remember_post,
    )
    await publisher.publish(channel_id="C1", text="1. Fine\n2. orders has no index on customer_id")
    await _say(orchestrator, "tell me more about the second point", conversation_id="slack:C1:17.1")
    assert "orders has no index on customer_id" in llm.calls[0][1]
