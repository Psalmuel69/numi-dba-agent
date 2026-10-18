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

from numi.common.config import DEV_SERVICE_JWT_SECRET, Settings

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")
OUTSIDE_DOCKER = "# --- Only when running the services outside Docker"

# Read by Compose itself (ports, extra_hosts), not by the code.
COMPOSE_ONLY = {"CHANNELS_BIND_ADDRESS", "NUMI_DOCKER_HOST_IP"}
# Still accepted for an older .env, deliberately not documented.
LEGACY = {"WINDOWS_HOST_IP"}
# Where Compose's default differs from the code's on purpose.
DIFFERENT_DEFAULTS = {"CONTEXT_BACKEND"}  # the stack has Redis; tests and bare runs may not


def _compose_vars() -> dict[str, str]:
    code = "\n".join(line for line in COMPOSE.splitlines() if not line.lstrip().startswith("#"))
    return dict(re.findall(r"\$\{([A-Z][A-Z0-9_]*):-([^}$]*)", code))


def _example(section: str = "all") -> set[str]:
    docker_part, _, outside = EXAMPLE.partition(OUTSIDE_DOCKER)
    text = {"docker": docker_part, "outside": outside, "all": EXAMPLE}[section]
    return set(re.findall(r"^([A-Z][A-Z0-9_]*)=", text, re.M))


def test_every_setting_compose_reads_is_documented():
    missing = set(_compose_vars()) - LEGACY - _example("docker")
    assert not missing, f"read by docker-compose.yml but not in .env.example: {sorted(missing)}"


def test_every_documented_docker_setting_reaches_a_container():
    ignored = _example("docker") - set(_compose_vars())
    assert not ignored, (
        f"in .env.example but docker-compose.yml never passes them: {sorted(ignored)} — "
        "pass them to the service that reads them, or move them below "
        f"{OUTSIDE_DOCKER!r}"
    )


def test_every_documented_name_is_a_setting_the_code_reads():
    fields = {f.upper() for f in Settings.model_fields}
    unknown = _example() - fields - COMPOSE_ONLY
    assert not unknown, f"in .env.example but not a setting in numi.common.config: {sorted(unknown)}"


def test_compose_defaults_match_the_code():
    fields = Settings.model_fields
    differ = []
    for var, default in _compose_vars().items():
        field = fields.get(var.lower())
        if field is None or var in DIFFERENT_DEFAULTS:
            continue
        code = field.default
        code_text = str(code).lower() if isinstance(code, bool) else ("" if code is None else str(code))
        if code_text != default:
            differ.append(f"{var}: compose {default!r}, code {code!r}")
    assert not differ, differ


def test_compose_uses_the_secret_placeholder_production_refuses():
    assert _compose_vars()["SERVICE_JWT_SECRET"] == DEV_SERVICE_JWT_SECRET


def test_teams_refuses_everything_until_it_is_set_up():
    assert _compose_vars()["TEAMS_APP_PASSWORD"] == ""


def test_every_setting_the_code_defines_is_used():
    src = ROOT / "src" / "numi"
    code = "\n".join(p.read_text(encoding="utf-8") for p in src.rglob("*.py"))
    unused = [f for f in Settings.model_fields if not re.search(rf"\.{f}\b|[\"']{f}[\"']", code)]
    assert not unused, f"defined in Settings but never read: {unused}"


def test_compose_gives_no_service_an_env_file():
    services = yaml.safe_load(COMPOSE)["services"]
    assert not [name for name, s in services.items() if "env_file" in s]
