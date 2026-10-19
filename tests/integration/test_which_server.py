"""When a request matches several servers, Numi asks which one; answering
with a server's name carries the investigation on there. Through the full
stack (agent -> gateway -> execution, canned engine), on the example
server list."""

from __future__ import annotations

import pytest

from tests.integration.test_agent_orchestrator import _build_orchestrator


async def _chat(orchestrator, message: str):
    return await orchestrator.handle_message(
        channel="test",
        channel_account_id="dba_l2@example.com",
        conversation_id="which-server",
        channel_thread_id="",
        message=message,
    )


@pytest.mark.asyncio
async def test_naming_a_server_answers_which_server_did_you_mean():
    orchestrator = await _build_orchestrator()

    asked = await _chat(orchestrator, "Check blocking on the production PostgreSQL cluster.")
    assert asked.status == "clarification"
    assert "analytics-postgres-prod" in asked.text and "corebanking-sqlserver-prod" in asked.text

    answered = await _chat(orchestrator, "analytics-postgres-prod")
    assert answered.status == "ok", answered
    assert answered.text.startswith("Summary:")
