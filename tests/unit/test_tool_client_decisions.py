"""ToolClient.approve / reject: a real timeout (httpx's 5 s default can be
exceeded by a Gateway approve that has already recorded the approval, and
the approved action would then never run), and a repeated click after a lost
response carries on rather than only saying "already approved"."""

from __future__ import annotations

import httpx
import pytest

from numi.agent.tool_client import ToolClient
from numi.common.service_auth import ServiceTokenIssuer


def _client(handler) -> ToolClient:
    return ToolClient(
        "http://gateway",
        ServiceTokenIssuer("s", "numi-internal"),
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_a_gateway_that_does_not_answer_in_time_is_an_error_result_not_an_exception():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    result = await _client(handler).approve("appr_1", "slack", "U1")
    assert result["status"] == "ERROR"
    assert "press the button again" in result["detail"]


@pytest.mark.asyncio
async def test_a_repeat_click_after_a_lost_response_carries_on_with_the_recorded_approval():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(409, json={"detail": "This approval was already approved."})
        return httpx.Response(200, json={"approval_id": "appr_1", "status": "APPROVED"})

    result = await _client(handler).approve("appr_1", "slack", "U1")
    assert result == {"approval_id": "appr_1", "status": "APPROVED", "already": True}


@pytest.mark.asyncio
async def test_already_decided_the_other_way_is_still_an_error():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(409, json={"detail": "This approval was already rejected."})
        return httpx.Response(200, json={"approval_id": "appr_1", "status": "REJECTED"})

    result = await _client(handler).approve("appr_1", "slack", "U1")
    assert result["status"] == "ERROR"
    assert "already rejected" in result["detail"]


@pytest.mark.asyncio
async def test_a_normal_decision_is_passed_through():
    def handler(request):
        return httpx.Response(200, json={"approval_id": "appr_1", "status": "REJECTED"})

    assert (await _client(handler).reject("appr_1", "slack", "U1"))["status"] == "REJECTED"


# --- the Gateway re-discovers once when a write names an object newer than
# its catalog ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_write_on_an_object_newer_than_the_catalog_rediscovers_once():
    from types import SimpleNamespace

    from numi.common.models.failures import FailureCode, NumiError
    from numi.gateway.domain import tool_call_handler as tch

    tch._FORCED_REFRESHES.clear()
    calls = {"validate": 0, "refresh": 0}

    class _Targets:
        async def validate(self, target, scope):
            calls["validate"] += 1
            if calls["refresh"] == 0:
                raise NumiError(FailureCode.INVALID_TARGET, "Object 't' was not found in s/db.")
            return "ctx"

    class _Discovery:
        async def refresh_server(self, server_id):
            calls["refresh"] += 1

    handler = tch.ToolCallHandler.__new__(tch.ToolCallHandler)
    handler._targets, handler._discovery = _Targets(), _Discovery()
    handler._registry = SimpleNamespace(resolve=lambda target: SimpleNamespace(id="s"))

    assert await handler._validate_target("target", []) == "ctx"
    assert calls == {"validate": 2, "refresh": 1}

    # Within the cooldown, a second miss is not re-crawled.
    calls.update(validate=0, refresh=0)
    with pytest.raises(NumiError, match="was not found"):
        await handler._validate_target("target", [])
    assert calls["refresh"] == 0
    tch._FORCED_REFRESHES.clear()


@pytest.mark.asyncio
async def test_other_target_errors_are_not_retried():
    from types import SimpleNamespace

    from numi.common.models.failures import FailureCode, NumiError
    from numi.gateway.domain import tool_call_handler as tch

    tch._FORCED_REFRESHES.clear()

    class _Targets:
        async def validate(self, target, scope):
            raise NumiError(FailureCode.INVALID_TARGET, "Multiple servers match this target.")

    class _Discovery:
        async def refresh_server(self, server_id):
            raise AssertionError("should not re-discover")

    handler = tch.ToolCallHandler.__new__(tch.ToolCallHandler)
    handler._targets, handler._discovery = _Targets(), _Discovery()
    handler._registry = SimpleNamespace(resolve=lambda target: SimpleNamespace(id="s"))
    with pytest.raises(NumiError, match="Multiple servers"):
        await handler._validate_target("target", [])
