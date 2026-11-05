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


def test_every_port_is_published_on_loopback_and_only_channels_and_the_dashboard_can_be_opened():
    """On a VM with a public IP, Docker's published ports bypass the host
    firewall: a bare "8001:8001" would be open to the internet. Channels and
    the dashboard open only through their own setting, loopback by default
    (and the dashboard then requires a login: see test_config)."""
    openable = {
        "channels": "${CHANNELS_BIND_ADDRESS:-127.0.0.1}:8003:8003",
        "dashboard": "${DASHBOARD_BIND_ADDRESS:-127.0.0.1}:8004:8004",
    }
    for name, service in _COMPOSE["services"].items():
        for port in service.get("ports", []):
            if name in openable:
                assert port == openable[name]
            else:
                assert re.fullmatch(r"127\.0\.0\.1:\d+:\d+", str(port)), (name, port)


def test_the_control_database_and_redis_are_not_published():
    """Only the other services reach them, on the stack's own network."""
    for name in ("postgres", "redis"):
        assert "ports" not in _COMPOSE["services"][name], name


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


def test_your_config_is_yours_and_each_example_ships():
    ignored = (_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    not_in_image = (_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for name in ("servers", "identity", "credentials"):
        assert f"config/{name}.yaml" in ignored and f"config/{name}.yaml" in not_in_image, name
        assert (_ROOT / "config" / f"{name}.example.yaml").is_file(), name
    assert ".env" in ignored and ".env" in not_in_image


def test_the_docker_host_alias_needs_nothing_set():
    extra = _COMPOSE["services"]["execution"]["extra_hosts"]
    assert extra == ["host.docker.internal:${NUMI_DOCKER_HOST_IP:-${WINDOWS_HOST_IP:-host-gateway}}"]


def test_every_service_is_hardened():
    """Nothing written outside /tmp and its own data, no special privileges."""
    for name, service in _COMPOSE["services"].items():
        assert service.get("read_only") is True, name
        assert service.get("cap_drop") == ["ALL"], name
        assert "no-new-privileges:true" in service.get("security_opt", []), name
        assert "/tmp" in service.get("tmpfs", []), name
