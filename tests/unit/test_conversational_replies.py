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
