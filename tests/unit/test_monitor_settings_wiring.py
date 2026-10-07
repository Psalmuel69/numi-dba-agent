"""The monitor's settings reach the Agent container. Found live: a new
setting set in .env never arrived, because docker-compose passes the
Agent's environment variable by variable, and the switch was missing from
that list, so the monitor silently stayed off."""

from __future__ import annotations

from pathlib import Path

import yaml

from numi.common.config import Settings

_ROOT = Path(__file__).resolve().parents[2]


def test_every_monitor_setting_is_passed_to_the_agent_container():
    compose = yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    passed = set(compose["services"]["agent"]["environment"])
    wanted = {name.upper() for name in Settings.model_fields if name.startswith("monitor_")}
    assert wanted <= passed, f"missing from docker-compose.yml's agent environment: {sorted(wanted - passed)}"


def test_an_empty_switch_means_unset(monkeypatch):
    # docker-compose turns an unset MONITOR_ENABLED into "".
    for raw, expected in (("", None), ("  ", None), ("true", True), ("false", False)):
        monkeypatch.setenv("MONITOR_ENABLED", raw)
        assert Settings(_env_file=None).monitor_enabled is expected
