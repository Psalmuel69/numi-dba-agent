"""An account the identity directory doesn't know, sent straight to the
Agent (Channels refuses such users before the Agent in normal use): the
Gateway's 401 used to escape as a 500. It is the same refusal Channels
gives; a 401 for any other reason (the service token) is still an error."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from numi.agent.api.app import UNRECOGNIZED_ACCOUNT_TEXT, _refusal_for
from numi.common.models.identity import UNVERIFIED_IDENTITY_DETAIL
from tests.stack import build_stack


async def test_a_chat_from_an_account_not_in_the_directory_is_refused_not_a_server_error():
    stack = await build_stack()
    with TestClient(stack.agent_app) as client:
        response = client.post(
            "/v1/chat",
            headers={"X-Service-Token": stack.channels_service_token()},
            json={
                "channel": "slack",
                "channel_account_id": "U_NOT_IN_DIRECTORY",
                "conversation_id": "conv-stranger",
                "message": "check overall health on sqlserver-dev-01",
            },
        )
    assert response.status_code == 200
    assert response.json()["status"] == "denied"
    assert response.json()["text"] == UNRECOGNIZED_ACCOUNT_TEXT


def _gateway_error(status: int, detail: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://gateway:8001/v1/tools")
    response = httpx.Response(status, json={"detail": detail}, request=request)
    return httpx.HTTPStatusError("gateway", request=request, response=response)


def test_only_the_directory_refusal_becomes_a_reply():
    assert _refusal_for(_gateway_error(401, UNVERIFIED_IDENTITY_DETAIL)).status == "denied"
    for status, detail in [(401, "Missing service token."), (401, "Invalid service token."), (500, "boom")]:
        with pytest.raises(httpx.HTTPStatusError):
            _refusal_for(_gateway_error(status, detail))
