"""The Agent boots and shuts down with every optional feature switched on,
the way the stack runs it.

Found live 2026-09-29: the weekly-review scheduler read an attribute the
real runtime doesn't have. Every existing boot test started the Agent with
the monitor off, so nothing ran that code before the deployed Agent
crash-looped. This test runs the real `create_app` lifespan with the
monitor, incident channel, daily digest, alert trigger, weekly review and
Redis-backed chat state all enabled — nothing it talks to is reachable,
which a boot must survive too."""

from __future__ import annotations

from fastapi.testclient import TestClient

from numi.agent.api.app import create_app
from numi.common.config import Settings

UNREACHABLE = "http://127.0.0.1:9"


def _deployed_like_settings(**overrides) -> Settings:
    values = {
        "service_jwt_secret": "s",
        "service_jwt_issuer": "numi-internal",
        "gateway_base_url": UNREACHABLE,
        "channels_base_url": UNREACHABLE,
        "monitor_servers": "pg-dev,mssql-dev,pg-prod,pg-slow",
        "monitor_slow_servers": "pg-slow:300",
        "incident_slack_channel": "C_INCIDENTS",
        "daily_report_slack_channel": "C_DIGEST",
        "alert_webhook_slack_channel": "C_ALERTS",
        "context_backend": "redis",
        "redis_url": "redis://127.0.0.1:9/0",
    }
    return Settings(_env_file=None, **{**values, **overrides})


def test_the_agent_boots_and_stops_cleanly_with_every_feature_on():
    app = create_app(_deployed_like_settings())
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert app.state.monitor.enabled


def test_the_agent_boots_with_the_incident_channel_only_from_the_digest_setting():
    app = create_app(_deployed_like_settings(incident_slack_channel="", weekly_review_day="fri"))
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
