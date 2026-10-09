"""A fresh copy of Numi starts with nothing to copy first: until your
config/servers.yaml and config/dev_credentials.yaml exist, the shipped
examples are used (a sample database to try it on)."""

from __future__ import annotations

import pytest

from numi.common.config import Settings
from numi.common.config_files import config_file
from numi.execution.credentials.provider import LocalDevCredentialProvider
from numi.gateway.domain.servers import ServerRegistry

_SERVERS = (
    "servers:\n"
    "  - {id: sample-pg, platform: postgresql, environment: development, host: db, port: 5432}\n"
)


def test_yours_wins_and_the_example_stands_in_until_it_exists(tmp_path):
    example = tmp_path / "servers.example.yaml"
    example.write_text(_SERVERS, encoding="utf-8")
    yours = tmp_path / "servers.yaml"
    assert config_file(yours) == example
    assert [s.id for s in ServerRegistry(yours).all()] == ["sample-pg"]

    yours.write_text(_SERVERS.replace("sample-pg", "my-prod-db"), encoding="utf-8")
    assert config_file(yours) == yours
    assert [s.id for s in ServerRegistry(yours).all()] == ["my-prod-db"]


@pytest.mark.asyncio
async def test_the_sample_logins_are_used_until_yours_exist(tmp_path):
    (tmp_path / "dev_credentials.example.yaml").write_text(
        "credentials:\n  sample-pg: {host: db, port: 5432, username: u, password: p, database: d}\n",
        encoding="utf-8",
    )
    provider = LocalDevCredentialProvider(tmp_path / "dev_credentials.yaml")
    assert (await provider.get_credentials("sample-pg")).username == "u"


def test_with_neither_the_error_names_your_file(tmp_path):
    with pytest.raises(FileNotFoundError, match="servers.yaml"):
        ServerRegistry(tmp_path / "servers.yaml")


def test_the_repo_ships_the_examples():
    assert config_file("config/servers.example.yaml").is_file()
    assert config_file("config/dev_credentials.example.yaml").is_file()


def test_an_empty_dev_chat_setting_means_the_default():
    assert Settings(_env_file=None, dev_chat_enabled="").dev_chat_enabled is True
    assert Settings(_env_file=None, dev_chat_enabled="false").dev_chat_enabled is False
