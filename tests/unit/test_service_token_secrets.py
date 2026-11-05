"""One token secret per service called, held only where it's needed: the
service, and the ones that call it."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from numi.common.config import Settings
from numi.common.models.failures import NumiError
from numi.common.service_auth import (
    DASHBOARD_AUDIENCE,
    ServiceTokenIssuer,
    ServiceTokenVerifier,
)

_COMPOSE = yaml.safe_load(Path("docker-compose.yml").read_text(encoding="utf-8"))
_SERVICES = _COMPOSE["services"]


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_a_token_signed_with_one_services_secret_opens_no_other():
    dashboard = _settings(dashboard_token_secret="d" * 32)
    execution = _settings(execution_token_secret="e" * 32)
    # What a compromised dashboard could try: its own secret, the Execution
    # Service's audience. Its Settings has no secret for it at all...
    with pytest.raises(NumiError):
        ServiceTokenIssuer(dashboard.service_token_secret, "numi-internal").issue(
            service_name="dashboard", audience="numi-execution"
        )
    # ... and signing with the one it does have doesn't verify.
    forged = ServiceTokenIssuer("d" * 32, "numi-internal").issue(
        service_name="dashboard", audience="numi-execution"
    )
    verifier = ServiceTokenVerifier(execution.service_token_secret, "numi-internal")
    with pytest.raises(NumiError):
        verifier.verify(forged, expected_audience="numi-execution")


def test_caller_and_callee_agree_on_the_secret():
    caller = _settings(gateway_token_secret="g" * 32)
    callee = _settings(gateway_token_secret="g" * 32, execution_token_secret="e" * 32)
    token = ServiceTokenIssuer(caller.service_token_secret, "numi-internal").issue(
        service_name="agent", audience="numi-gateway"
    )
    identity = ServiceTokenVerifier(callee.service_token_secret, "numi-internal").verify(
        token, expected_audience="numi-gateway"
    )
    assert identity.service_name == "agent"


def test_an_empty_secret_never_signs_or_verifies():
    with pytest.raises(NumiError):
        ServiceTokenIssuer("", "numi-internal").issue(service_name="x", audience="numi-gateway")
    forged = ServiceTokenIssuer("anything", "numi-internal").issue(
        service_name="x", audience="numi-gateway"
    )
    with pytest.raises(NumiError):
        ServiceTokenVerifier("", "numi-internal").verify(forged, expected_audience="numi-gateway")


def test_the_shared_secret_stands_in_for_any_thats_unset():
    settings = _settings(service_jwt_secret="s" * 32, gateway_token_secret="g" * 32)
    assert settings.service_token_secret("numi-gateway") == "g" * 32
    assert settings.service_token_secret(DASHBOARD_AUDIENCE) == "s" * 32


def test_a_service_wont_start_without_the_secrets_it_needs():
    settings = _settings(channels_token_secret="c" * 32)
    settings.validate_startup(token_audiences=("numi-channels",))
    with pytest.raises(RuntimeError, match="numi-agent"):
        settings.validate_startup(token_audiences=("numi-channels", "numi-agent"))


def _tokens(service: str) -> set[str]:
    return {s for s in _SERVICES[service].get("secrets", []) if s.endswith("_token_secret")}


@pytest.mark.parametrize(
    ("service", "expected"),
    [
        ("execution", {"execution_token_secret"}),
        ("dashboard", {"dashboard_token_secret"}),
        ("channels", {"channels_token_secret", "agent_token_secret"}),
        ("agent", {"agent_token_secret", "gateway_token_secret", "channels_token_secret"}),
        ("gateway", {"gateway_token_secret", "dashboard_token_secret", "execution_token_secret"}),
    ],
)
def test_each_service_gets_only_the_token_secrets_it_uses(service, expected):
    assert _tokens(service) == expected


def test_only_the_execution_service_mounts_the_database_logins():
    holders = {
        name
        for name, service in _SERVICES.items()
        if any("secrets/credentials" in volume for volume in service.get("volumes", []))
    }
    assert holders == {"execution"}


def test_the_agent_mounts_no_config():
    assert "volumes" not in _SERVICES["agent"]


def test_no_compose_service_is_handed_the_shared_secret():
    assert all("SERVICE_JWT_SECRET" not in s.get("environment", {}) for s in _SERVICES.values())


@pytest.mark.parametrize(
    ("network", "members"),
    [
        ("database", {"postgres", "migrate", "gateway"}),
        ("cache", {"redis", "gateway", "agent"}),
        ("agent-gateway", {"agent", "gateway"}),
        ("gateway-execution", {"gateway", "execution"}),
        ("channels-agent", {"channels", "agent"}),
        ("dashboard-gateway", {"dashboard", "gateway"}),
    ],
)
def test_who_can_reach_whom(network, members):
    assert _COMPOSE["networks"][network]["internal"] is True
    assert {n for n, s in _SERVICES.items() if network in s["networks"]} == members


def test_an_outbound_network_has_one_member():
    outbound = [n for n in _COMPOSE["networks"] if n.endswith("-outbound")]
    assert outbound
    for network in outbound:
        assert len([s for s in _SERVICES.values() if network in s["networks"]]) == 1


def test_postgres_and_redis_have_no_way_out():
    assert _SERVICES["postgres"]["networks"] == ["database"]
    assert _SERVICES["redis"]["networks"] == ["cache"]
