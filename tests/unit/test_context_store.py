"""Stage 5 / M5.4: chat conversations survive an Agent restart
(agent.context_store)."""

from __future__ import annotations

import pytest

from numi.agent.context_manager import ContextManager, PendingApproval
from numi.agent.context_store import (
    KEY_PREFIX,
    TTL_SECONDS,
    RedisContextManager,
    build_context_manager,
    state_from_json,
    state_to_json,
)
from numi.agent.llm.fallback import FallbackEvent
from numi.agent.llm.registry import LLMRegistry
from numi.agent.orchestrator import AgentOrchestrator
from numi.common.config import Settings
from numi.common.models.tool import ToolCallResponse, ToolCallStatus


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.fail = False

    async def get(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        if self.fail:
            raise ConnectionError("redis down")
        self.data[key], self.ttls[key] = value, ex


def _conversation(context: ContextManager):
    state = context.get_or_create("conv1", "slack", "1727.0001", "U123")
    state.database_context = {"environment": "development", "instance": "sqlserver-dev-01"}
    state.llm_provider, state.incident_context = "openai", "Blocking chain on sqlserver-dev-01"
    investigation = context.start_investigation(state, "why is it slow")
    investigation.evidence.append("database.get_blocking_sessions: 3 rows")
    investigation.transcript.append(
        {"tool_id": "database.get_blocking_sessions", "result": {"rows": [{"a": 1}]}}
    )
    investigation.pending_verification = {"tool_id": "database.kill_session", "session_id": 55}
    investigation.playbook_id, investigation.turn_count = "blocking", 3
    state.pending_approval = PendingApproval(
        approval_id="appr_1",
        tool_id="database.update_statistics",
        summary="Refresh stats.",
        request={
            "tool_id": "database.update_statistics",
            "arguments": {"schema_name": "dbo", "table": "orders", "reason": "stale"},
            "target": {"environment": "development", "instance": "sqlserver-dev-01"},
            "reason": "stale",
            "conversation_id": "conv1",
            "request_id": "req1",
            "channel": "slack",
            "channel_account_id": "U123",
        },
    )
    state.llm_fallback_notices.append(FallbackEvent(used_provider="gemini", failed_providers=["openai"]))
    return state


def test_a_conversation_round_trips_without_its_per_message_scratch_space():
    state = _conversation(ContextManager())
    restored = state_from_json(state_to_json(state))

    assert restored.database_context == state.database_context
    assert restored.pending_approval == state.pending_approval
    assert restored.investigation == state.investigation
    assert restored.llm_provider == "openai" and restored.incident_context == state.incident_context
    assert restored.updated_at == state.updated_at
    assert restored.llm_fallback_notices == []


def test_an_unknown_format_or_field_is_handled():
    with pytest.raises(ValueError):
        state_from_json('{"v": 99, "state": {}}')
    state = _conversation(ContextManager())
    raw = state_to_json(state).replace('"llm_provider"', '"field_from_a_later_version": 1, "llm_provider"')
    assert state_from_json(raw).llm_provider == "openai"


@pytest.mark.asyncio
async def test_a_new_process_reads_the_conversation_back():
    redis = FakeRedis()
    before = RedisContextManager(redis)
    _conversation(before)
    await before.save("conv1")
    assert redis.ttls[KEY_PREFIX + "conv1"] == TTL_SECONDS

    after = RedisContextManager(redis)  # the restarted Agent
    await after.load("conv1")
    state = after.get_or_create("conv1", "slack", "1727.0001", "U123")
    assert state.pending_approval.approval_id == "appr_1"
    assert state.investigation.turn_count == 3


@pytest.mark.asyncio
async def test_this_processs_copy_wins_over_redis():
    redis = FakeRedis()
    context = RedisContextManager(redis)
    state = _conversation(context)
    await context.save("conv1")
    state.pending_approval = None  # decided since; not saved yet
    await context.load("conv1")
    assert context.get_or_create("conv1", "slack", "", "U123").pending_approval is None


@pytest.mark.asyncio
async def test_redis_down_or_garbage_never_fails_a_request_and_starts_fresh():
    redis = FakeRedis()
    redis.data[KEY_PREFIX + "conv1"] = "{not json"
    context = RedisContextManager(redis)
    await context.load("conv1")
    assert context.get_or_create("conv1", "slack", "", "U123").pending_approval is None

    redis.fail = True
    await context.save("conv1")
    await RedisContextManager(redis).load("conv1")


def test_the_backend_is_chosen_by_settings():
    assert type(build_context_manager(Settings(context_backend="memory"))) is ContextManager
    assert isinstance(
        build_context_manager(Settings(context_backend="redis", redis_url="redis://localhost:1/0")),
        RedisContextManager,
    )


class _ApprovingClient:
    def __init__(self):
        self.approved: list[str] = []
        self.submitted = []

    async def approve(self, approval_id, channel, channel_account_id):
        self.approved.append(approval_id)
        return {"status": "APPROVED"}

    async def submit(self, request):
        self.submitted.append(request)
        return ToolCallResponse(status=ToolCallStatus.EXECUTED, result={"rows": []}, message="Completed.")


@pytest.mark.asyncio
async def test_a_chat_approval_card_still_works_after_a_restart():
    redis = FakeRedis()
    before = RedisContextManager(redis)
    state = before.get_or_create("conv1", "slack", "1727.0001", "U123")
    state.pending_approval = _conversation(ContextManager()).pending_approval
    await before.save("conv1")

    client = _ApprovingClient()
    after = RedisContextManager(redis)
    orchestrator = AgentOrchestrator(
        llm_registry=LLMRegistry.for_testing(None), tool_client=client, context=after
    )
    await after.load("conv1")  # what the API layer does before the click
    reply = await orchestrator.handle_approval_decision(
        conversation_id="conv1",
        decision="approve",
        channel="slack",
        channel_account_id="U123",
        approval_id="appr_1",
    )
    await after.save("conv1")

    assert client.approved == ["appr_1"]
    assert client.submitted[0].approval_id == "appr_1"
    assert client.submitted[0].tool_id == "database.update_statistics"
    assert "completed successfully" in reply.text
    # Decided: a second restart doesn't bring the card back.
    again = RedisContextManager(redis)
    await again.load("conv1")
    assert again.get_or_create("conv1", "slack", "", "U123").pending_approval is None
