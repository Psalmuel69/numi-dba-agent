"""servers.yaml can include or exclude a server from monitoring, give it its
own interval, and leave some of its databases out. The registry still
rejects anything it doesn't know."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from numi.gateway.domain.servers import ServerRegistry

_ENTRY = """
servers:
  - id: mysql-dev-02
    platform: mysql
    environment: development
    host: db.example.internal
    port: 3306
"""


def _registry(tmp_path, *extra: str) -> ServerRegistry:
    path = tmp_path / "servers.yaml"
    path.write_text(_ENTRY + "".join(f"    {line}\n" for line in extra), encoding="utf-8")
    return ServerRegistry(path)


def test_unset_means_follow_the_global_switch(tmp_path):
    [server] = _registry(tmp_path).all()
    assert server.monitor is None
    assert server.monitor_interval_seconds is None and server.monitor_exclude_databases == []


def test_a_server_can_be_included_or_excluded_and_leave_databases_out(tmp_path):
    [server] = _registry(tmp_path, "monitor: true", "monitor_interval_seconds: 300").all()
    assert server.monitor is True and server.monitor_interval_seconds == 300
    [server] = _registry(tmp_path, "monitor: false").all()
    assert server.monitor is False
    [server] = _registry(tmp_path, "monitor_exclude_databases: [LegacyArchive]").all()
    assert server.monitor_exclude_databases == ["LegacyArchive"]


def test_bad_monitor_settings_are_refused(tmp_path):
    with pytest.raises(ValidationError):
        _registry(tmp_path, "monitor: true", "monitor_interval_seconds: 5")
    with pytest.raises(ValidationError):
        _registry(tmp_path, "monitor_every: 300")  # unknown fields stay an error
