"""docker-compose.yml, .env.example and the code's settings agree.

Compose gives each service an explicit list of settings (no env_file), so a
setting in .env only reaches a container if Compose passes it. These checks
fail when the three drift apart: a documented setting that Docker ignores,
a Compose setting nobody documented, a documented name the code doesn't
read, or a setting the code defines and never uses."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from numi.common.config import Settings

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")

# Read by Compose itself (ports, extra_hosts), not by the code.
COMPOSE_ONLY = {"CHANNELS_BIND_ADDRESS", "NUMI_DOCKER_HOST_IP"}
# Still accepted for an older .env, deliberately not documented.
LEGACY = {"WINDOWS_HOST_IP"}


def _compose_vars() -> dict[str, str]:
    """{name: default}; a required one (`${NAME:?message}`) has no default."""
    code = "\n".join(line for line in COMPOSE.splitlines() if not line.lstrip().startswith("#"))
    found = dict(re.findall(r"\$\{([A-Z][A-Z0-9_]*):-([^}$]*)", code))
    found.update(dict.fromkeys(re.findall(r"\$\{([A-Z][A-Z0-9_]*):\?", code)))
    return found


def _example() -> set[str]:
    return set(re.findall(r"^([A-Z][A-Z0-9_]*)=", EXAMPLE, re.M))


def test_every_setting_compose_reads_is_documented():
    missing = set(_compose_vars()) - LEGACY - _example()
    assert not missing, f"read by docker-compose.yml but not in .env.example: {sorted(missing)}"


def test_every_documented_setting_reaches_a_container():
    ignored = _example() - set(_compose_vars())
    assert not ignored, f"in .env.example but docker-compose.yml never passes them: {sorted(ignored)}"


def test_every_documented_name_is_a_setting_the_code_reads():
    fields = {f.upper() for f in Settings.model_fields}
    unknown = _example() - fields - COMPOSE_ONLY
    assert not unknown, f"in .env.example but not a setting in numi.common.config: {sorted(unknown)}"


def test_compose_defaults_match_the_code():
    fields = Settings.model_fields
    differ = []
    for var, default in _compose_vars().items():
        field = fields.get(var.lower())
        if field is None or default is None:
            continue
        code = field.default
        code_text = str(code).lower() if isinstance(code, bool) else ("" if code is None else str(code))
        if code_text != default:
            differ.append(f"{var}: compose {default!r}, code {code!r}")
    assert not differ, differ


def test_the_stack_will_not_start_without_a_service_secret():
    """No placeholder anywhere: the token secrets are files only
    scripts/generate_secrets.sh creates, and each service refuses to start
    without its own (Settings.validate_startup)."""
    for name in ("gateway", "execution", "agent", "channels", "dashboard"):
        assert yaml.safe_load(COMPOSE)["secrets"][f"{name}_token_secret"]
        assert Settings.model_fields[f"{name}_token_secret"].default == ""
    assert Settings.model_fields["service_jwt_secret"].default == ""
    assert "SERVICE_JWT_SECRET" not in _compose_vars()


def test_every_setting_the_code_defines_is_used():
    src = ROOT / "src" / "numi"
    code = "\n".join(p.read_text(encoding="utf-8") for p in src.rglob("*.py"))
    unused = [f for f in Settings.model_fields if not re.search(rf"\.{f}\b|[\"']{f}[\"']", code)]
    assert not unused, f"defined in Settings but never read: {unused}"


def test_compose_gives_no_service_an_env_file():
    services = yaml.safe_load(COMPOSE)["services"]
    assert not [name for name, s in services.items() if "env_file" in s]


def test_ai_keys_and_database_logins_reach_only_the_service_that_uses_them():
    services = yaml.safe_load(COMPOSE)["services"]
    with_ai_key = [n for n, s in services.items() if "OPENAI_API_KEY" in (s.get("environment") or {})]
    with_secrets = [n for n, s in services.items() if "SECRETS_PROVIDER" in (s.get("environment") or {})]
    assert with_ai_key == ["agent"] and with_secrets == ["execution"]
