"""Startup checks (spec §63) and LLM provider/model resolution."""

from __future__ import annotations

import pytest

from numi.common.config import Settings

_SECRET = "s" * 32


def _settings(**overrides) -> Settings:
    return Settings(**overrides)


# --------------------------------------------------------------------------- #
# Startup checks
# --------------------------------------------------------------------------- #


def test_no_secret_and_no_ai_key_refuses_to_start():
    with pytest.raises(RuntimeError) as exc:
        _settings().validate_startup(needs_llm=True)
    message = str(exc.value)
    assert "SERVICE_JWT_SECRET" in message
    assert "No AI provider is configured" in message


def test_a_short_secret_refuses_to_start():
    with pytest.raises(RuntimeError, match="at least 32 characters"):
        _settings(service_jwt_secret="too-short").validate_startup()


def test_only_the_agent_needs_an_ai_key():
    _settings(service_jwt_secret=_SECRET).validate_startup()  # should not raise
    with pytest.raises(RuntimeError, match="No AI provider"):
        _settings(service_jwt_secret=_SECRET).validate_startup(needs_llm=True)


def test_a_secret_and_a_key_start():
    _settings(service_jwt_secret=_SECRET, anthropic_api_key="sk-ant").validate_startup(needs_llm=True)


def test_a_forced_provider_without_its_key_refuses_to_start():
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY is not set"):
        _settings(
            service_jwt_secret=_SECRET, anthropic_api_key="sk-ant", llm_provider="openai"
        ).validate_startup(needs_llm=True)


def test_an_unknown_provider_refuses_to_start():
    with pytest.raises(RuntimeError, match="is not one of"):
        _settings(
            service_jwt_secret=_SECRET, anthropic_api_key="sk-ant", llm_provider="mock"
        ).validate_startup(needs_llm=True)


@pytest.mark.parametrize("field, value", [("identity_provider", "mock"), ("secrets_provider", "local_dev")])
def test_the_old_development_providers_are_gone(field, value):
    with pytest.raises(ValueError):
        _settings(**{field: value})


_LOGIN = {"dashboard_username": "dba-team", "dashboard_password": "a-long-password"}
_PUBLISHED = {
    "dashboard_bind_address": "0.0.0.0",
    "dashboard_allowed_hosts": "localhost,127.0.0.1,192.0.2.10",
}


def test_a_local_dashboard_needs_no_login():
    _settings(service_jwt_secret=_SECRET).validate_startup(dashboard=True)  # should not raise


def test_a_published_dashboard_with_a_login_and_its_address_starts():
    _settings(service_jwt_secret=_SECRET, **_PUBLISHED, **_LOGIN).validate_startup(dashboard=True)


@pytest.mark.parametrize(
    "overrides, expected",
    [
        (_PUBLISHED, "set DASHBOARD_USERNAME and DASHBOARD_PASSWORD"),
        ({**_PUBLISHED, **_LOGIN, "dashboard_allowed_hosts": "localhost,127.0.0.1"}, "add the server's IP"),
        ({**_LOGIN, "dashboard_password": "short"}, "at least 12 characters"),
        ({"dashboard_username": "dba-team"}, "both DASHBOARD_USERNAME and DASHBOARD_PASSWORD"),
    ],
)
def test_a_dashboard_open_beyond_this_machine_or_half_configured_refuses_to_start(overrides, expected):
    with pytest.raises(RuntimeError, match=expected):
        _settings(service_jwt_secret=_SECRET, **overrides).validate_startup(dashboard=True)


def test_a_bot_token_where_the_socket_mode_app_token_belongs_refuses_to_start():
    with pytest.raises(RuntimeError, match="app-level token"):
        _settings(service_jwt_secret=_SECRET, slack_app_token="xoxb-123").validate_startup()
    _settings(service_jwt_secret=_SECRET, slack_app_token="xapp-1-A0-123").validate_startup()


def test_only_the_dashboard_checks_its_access():
    _settings(service_jwt_secret=_SECRET, **_PUBLISHED).validate_startup()  # should not raise


# --------------------------------------------------------------------------- #
# LLM provider/model resolution
# --------------------------------------------------------------------------- #


def test_no_keys_resolves_to_nothing():
    assert _settings().effective_default_llm() == ("", "")
    assert _settings().configured_llm_providers() == []


def test_first_configured_provider_is_auto_selected_in_preference_order():
    s = _settings(openai_api_key="sk-openai", gemini_api_key="g-key")
    assert s.configured_llm_providers() == ["openai", "gemini"]
    assert s.effective_default_llm()[0] == "openai"


def test_anthropic_wins_when_multiple_configured():
    s = _settings(anthropic_api_key="a", openai_api_key="b")
    assert s.effective_default_llm()[0] == "anthropic"


def test_explicit_llm_provider_locks_selection():
    s = _settings(anthropic_api_key="a", openai_api_key="b", llm_provider="openai")
    assert s.llm_selection_locked() is True
    assert s.effective_default_llm()[0] == "openai"


def test_auto_or_empty_provider_does_not_lock():
    assert _settings(anthropic_api_key="a", llm_provider="").llm_selection_locked() is False
    assert _settings(anthropic_api_key="a", llm_provider="auto").llm_selection_locked() is False
