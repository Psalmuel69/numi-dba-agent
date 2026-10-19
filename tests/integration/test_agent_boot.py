"""The Agent boots and shuts down with every optional feature switched on,
the way the stack runs it: the real `create_app` lifespan with the monitor,
incident channel, daily digest, alert trigger, weekly review and
Redis-backed chat state all enabled (a boot test with the monitor off would
never run the code those start). Nothing it talks to is reachable, which a
boot must survive too."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from numi.agent.api.app import create_app
from numi.common.config import Settings, get_settings

UNREACHABLE = "http://127.0.0.1:9"


def _deployed_like_settings(**overrides) -> Settings:
    values = {
        "service_jwt_secret": "s" * 32,
        "service_jwt_issuer": "numi-internal",
        "gateway_base_url": UNREACHABLE,
        "channels_base_url": UNREACHABLE,
        "monitor_servers": "pg-dev,mssql-dev,pg-prod,pg-slow",
        "monitor_slow_servers": "pg-slow:300",
        "incident_slack_channel": "C_INCIDENTS",
        "daily_report_slack_channel": "C_DIGEST",
        "alert_webhook_slack_channel": "C_ALERTS",
        "redis_url": "redis://127.0.0.1:9/0",
    }
    return Settings(**{**values, **overrides})


def test_the_agent_boots_and_stops_cleanly_with_every_feature_on():
    app = create_app(_deployed_like_settings())
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert app.state.monitor.enabled


def test_the_agent_boots_with_the_incident_channel_only_from_the_digest_setting():
    app = create_app(_deployed_like_settings(incident_slack_channel="", weekly_review_day="fri"))
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize(
    "env, problem",
    [
        ({}, "SERVICE_JWT_SECRET"),
        ({"SERVICE_JWT_SECRET": "s" * 32}, "No AI provider is configured"),
    ],
)
def test_started_from_the_environment_it_refuses_to_start_without_a_secret_or_an_ai_key(
    monkeypatch, env, problem
):
    keys = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY")
    for name in ("SERVICE_JWT_SECRET", *keys):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match=problem):
            create_app()
    finally:
        get_settings.cache_clear()
