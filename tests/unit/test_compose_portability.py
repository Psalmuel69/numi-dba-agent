"""The stack runs on any Docker host (a cloud VM, Docker Desktop, WSL2):
nothing in docker-compose.yml or the Dockerfile may tie it to one machine,
and nothing is reachable from other machines unless .env says so."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE_TEXT = (_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
_COMPOSE = yaml.safe_load(_COMPOSE_TEXT)


def test_every_port_is_published_on_loopback_and_only_channels_can_be_opened():
    """On a VM with a public IP, Docker's published ports bypass the host
    firewall: a bare "8001:8001" would be open to the internet."""
    for name, service in _COMPOSE["services"].items():
        for port in service.get("ports", []):
            if name == "channels":
                assert port == "${CHANNELS_BIND_ADDRESS:-127.0.0.1}:8003:8003"
            else:
                assert re.fullmatch(r"127\.0\.0\.1:\d+:\d+", str(port)), (name, port)


def test_compose_never_reads_a_setting_env_example_sets_for_running_outside_docker():
    """.env.example points CONTROL_DB_URL, REDIS_URL, the config paths and
    the service URLs at localhost and ./config for services started by
    hand. If compose interpolated one of those names, a copied .env would
    silently point every container at itself."""
    example = (_ROOT / ".env.example").read_text(encoding="utf-8")
    _, marker, section = example.partition("# --- Only when running the services outside Docker")
    assert marker, "the .env.example section for running outside Docker moved"
    outside = set(re.findall(r"^([A-Z_]+)=", section, re.M))
    assert {"CONTROL_DB_URL", "REDIS_URL", "SERVERS_CONFIG_PATH"} <= outside
    read = set(re.findall(r"\$\{([A-Z_]+)", _COMPOSE_TEXT))
    assert not read & outside, sorted(read & outside)


def test_nothing_names_a_host_path_or_one_machines_address():
    for text in (_COMPOSE_TEXT, (_ROOT / "Dockerfile").read_text(encoding="utf-8")):
        assert "/mnt/" not in text and ":\\" not in text and "C:/" not in text
        # Loopback and "every interface" are the same everywhere; any other
        # address belongs to one network.
        addresses = set(re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text)) - {"127.0.0.1", "0.0.0.0"}
        assert not addresses, sorted(addresses)


def test_the_image_builds_for_the_hosts_own_architecture():
    dockerfile = (_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "arch=$(dpkg --print-architecture)" in dockerfile
    assert "amd64" not in dockerfile.replace("amd64 and arm64", "")


def test_your_servers_are_yours_and_the_example_ships():
    ignored = (_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "config/servers.yaml" in ignored and "!config/servers.example.yaml" in ignored
    assert (_ROOT / "config" / "servers.example.yaml").is_file()
    not_in_image = (_ROOT / ".dockerignore").read_text(encoding="utf-8")
    for local in ("config/servers.yaml", "config/dev_credentials.yaml", "config/local_identity.yaml", ".env"):
        assert local in not_in_image.splitlines(), local


def test_the_docker_host_alias_needs_nothing_set():
    extra = _COMPOSE["services"]["execution"]["extra_hosts"]
    assert extra == ["host.docker.internal:${NUMI_DOCKER_HOST_IP:-${WINDOWS_HOST_IP:-host-gateway}}"]


def test_dev_chat_can_be_switched_off_from_env():
    assert _COMPOSE["services"]["channels"]["environment"]["DEV_CHAT_ENABLED"] == "${DEV_CHAT_ENABLED:-true}"
