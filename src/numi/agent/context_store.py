"""Conversation state that survives an Agent restart (Stage 5 / M5.4).

`ContextManager` keeps conversations in this process only, so every deploy
or restart lost every open chat conversation — including a pending approval
card: a DBA's click afterwards only got "That card isn't pending any more".
`RedisContextManager` keeps the same in-process cache, writes a
conversation to Redis after each request (7-day TTL) and, for a
conversation this process hasn't seen yet, reads it back first.

Nothing restored here becomes an authorization input. A restored pending
approval is only ever resubmitted to the Gateway, which checks the approval
record, its action hash, identity, policy and target from scratch — a
stale or tampered entry can only fail there. Anything that can't be
restored is dropped and the conversation starts fresh: the same fail-closed
choice as before this existed.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from typing import Any

from numi.agent.context_manager import (
    ContextManager,
    ConversationState,
    InvestigationState,
    PendingApproval,
)
from numi.common.config import Settings
from numi.common.observability import get_logger

logger = get_logger(__name__)

KEY_PREFIX = "numi:conversation:"
TTL_SECONDS = 7 * 24 * 3600
FORMAT_VERSION = 1
# Per-message scratch space (see ConversationState.llm_fallback_notices),
# never conversation state.
_TRANSIENT_FIELDS = ("llm_fallback_notices",)


def state_to_json(state: ConversationState) -> str:
    data = dataclasses.asdict(state)
    for name in _TRANSIENT_FIELDS:
        data.pop(name, None)
    data["updated_at"] = state.updated_at.isoformat()
    # default=str: tool results arrive as JSON, so this only ever catches a
    # stray datetime or Decimal, which is fine to read back as text.
    return json.dumps({"v": FORMAT_VERSION, "state": data}, default=str)


def state_from_json(raw: str | bytes) -> ConversationState:
    payload = json.loads(raw)
    if payload.get("v") != FORMAT_VERSION:
        raise ValueError(f"unknown conversation format {payload.get('v')!r}")
    data = dict(payload["state"])
    investigation = _build(InvestigationState, data.pop("investigation", None))
    pending = _build(PendingApproval, data.pop("pending_approval", None))
    updated_at = data.pop("updated_at", None)
    state = _build(ConversationState, data)
    state.investigation, state.pending_approval = investigation, pending
    if updated_at:
        state.updated_at = dt.datetime.fromisoformat(updated_at)
    return state


def _build(cls, data: dict[str, Any] | None):
    """Only the fields the class has today: a field added later gets its
    default, one removed since is ignored."""
    if data is None:
        return None
    names = {f.name for f in dataclasses.fields(cls) if f.init}
    return cls(**{k: v for k, v in data.items() if k in names})


class RedisContextManager(ContextManager):
    def __init__(self, redis_client, ttl_seconds: int = TTL_SECONDS) -> None:
        super().__init__()
        self._redis = redis_client
        self._ttl = ttl_seconds

    async def load(self, conversation_id: str) -> None:
        if not conversation_id or conversation_id in self._conversations:
            return  # this process's copy is the newest there is
        try:
            raw = await self._redis.get(KEY_PREFIX + conversation_id)
        except Exception as exc:  # noqa: BLE001 — Redis down: carry on in memory
            logger.warning("context_load_failed", error_type=type(exc).__name__)
            return
        if raw is None:
            return
        try:
            state = state_from_json(raw)
        except Exception as exc:  # noqa: BLE001 — unreadable: start fresh
            logger.warning(
                "context_restore_failed", conversation_id=conversation_id, error_type=type(exc).__name__
            )
            return
        if state.conversation_id != conversation_id:
            return
        self._conversations.setdefault(conversation_id, state)
        logger.info(
            "context_restored",
            conversation_id=conversation_id,
            pending_approval=state.pending_approval is not None,
            investigation=state.investigation is not None,
        )

    async def save(self, conversation_id: str) -> None:
        state = self._conversations.get(conversation_id)
        if state is None:
            return
        try:
            await self._redis.set(KEY_PREFIX + conversation_id, state_to_json(state), ex=self._ttl)
        except Exception as exc:  # noqa: BLE001 — never fails the reply itself
            logger.warning(
                "context_save_failed", conversation_id=conversation_id, error_type=type(exc).__name__
            )


def build_context_manager(settings: Settings) -> ContextManager:
    if settings.context_backend == "redis":
        import redis.asyncio as redis

        return RedisContextManager(redis.from_url(settings.redis_url))
    return ContextManager()
