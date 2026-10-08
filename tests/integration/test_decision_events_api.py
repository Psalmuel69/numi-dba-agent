"""`POST /v1/decision-events` and its kill switch,
`DECISION_EVENT_LOGGING_ENABLED`, through the Gateway HTTP API. Off, the
Agent's call is still accepted (it's best-effort telemetry) but nothing is
stored, so the summary stays empty."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.stack import build_stack

EVENT = {
    "event_type": "conclusion_rejected_self_critique",
    "conversation_id": "conv_1",
    "provider": "openai",
    "model": "gpt-4o",
    "payload": {"issue": "no evidence for this"},
}


@pytest.mark.parametrize(
    ("enabled", "expected_status", "expected_counts"),
    [
        (True, "ok", {"conclusion_rejected_self_critique": 1}),
        (False, "disabled", {}),
    ],
)
async def test_decision_event_logging_switch(enabled, expected_status, expected_counts):
    stack = await build_stack(decision_event_logging_enabled=enabled)
    headers = {"X-Service-Token": stack.agent_service_token()}
    with TestClient(stack.gateway_app) as client:
        created = client.post("/v1/decision-events", headers=headers, json=EVENT)
        assert created.status_code == 200
        assert created.json() == {"status": expected_status}

        summary = client.get("/v1/decision-events/summary", headers=headers)
        assert summary.status_code == 200
        assert summary.json()["counts"] == expected_counts
