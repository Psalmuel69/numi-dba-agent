"""Your own config files: a missing one stops startup, naming the example
to copy, rather than running on example values."""

from __future__ import annotations

import pytest

from numi.common.config_files import config_file
from numi.common.identity import FileIdentityProvider
from numi.execution.credentials.provider import FileCredentialProvider
from numi.gateway.domain.servers import ServerRegistry


def test_a_missing_file_names_the_example_to_copy(tmp_path):
    with pytest.raises(FileNotFoundError, match="Copy servers.example.yaml to servers.yaml"):
        ServerRegistry(tmp_path / "servers.yaml")
    with pytest.raises(FileNotFoundError, match="Copy identity.example.yaml to identity.yaml"):
        FileIdentityProvider(tmp_path / "identity.yaml")
    with pytest.raises(FileNotFoundError, match="Copy credentials.example.yaml to credentials.yaml"):
        FileCredentialProvider(tmp_path / "credentials.yaml")


def test_the_example_is_never_used_in_its_place(tmp_path):
    (tmp_path / "servers.example.yaml").write_text("servers: []\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        config_file(tmp_path / "servers.yaml")


def test_the_repo_ships_the_examples_and_each_loads():
    assert ServerRegistry("config/servers.example.yaml").all()
    FileIdentityProvider("config/identity.example.yaml")
    FileCredentialProvider("config/credentials.example.yaml")
