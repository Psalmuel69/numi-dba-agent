"""IDENTITY_PROVIDER=file: the people listed in config/identity.yaml's
`directory`, which is the deployment's own file (never committed)."""

from __future__ import annotations

import pytest

from numi.common.identity import FileIdentityProvider

_IDENTITY_YAML = """
identity:
  groups:
    dba_team: ["Enterprise-DBA"]
  roles:
    DBA_L2:
      groups: ["Enterprise-DBA-L2"]
    DBA_MANAGER:
      groups: ["Enterprise-DBA-Managers"]

directory:
  - subject_id: "ada"
    email: "ada@example.com"
    display_name: "Ada"
    channel_accounts: { slack: "U0ADA" }
    groups: ["Enterprise-DBA", "Enterprise-DBA-Managers"]
    mfa_satisfied: true
  - subject_id: "reports"
    email: "dba-team@example.com"
    display_name: "Scheduled reports"
    channel_accounts: { service: "numi-reports" }
    groups: ["Enterprise-DBA", "Enterprise-DBA-L2"]
"""


@pytest.fixture
def provider(tmp_path) -> FileIdentityProvider:
    path = tmp_path / "identity.yaml"
    path.write_text(_IDENTITY_YAML, encoding="utf-8")
    return FileIdentityProvider(path)


@pytest.mark.asyncio
async def test_a_listed_slack_account_resolves_with_its_roles(provider):
    identity = await provider.resolve_by_external_account("slack", "U0ADA")
    assert identity is not None and identity.email == "ada@example.com"
    assert [r.value for r in identity.dba_roles] == ["DBA_MANAGER"]
    assert identity.mfa_satisfied is True


@pytest.mark.asyncio
async def test_a_service_account_resolves_only_on_the_service_channel(provider):
    identity = await provider.resolve_by_external_account("service", "numi-reports")
    assert identity is not None and [r.value for r in identity.dba_roles] == ["DBA_L2"]
    assert identity.mfa_satisfied is False  # unset means no
    assert await provider.resolve_by_external_account("slack", "numi-reports") is None


@pytest.mark.asyncio
async def test_anyone_not_listed_is_nobody(provider):
    assert await provider.resolve_by_external_account("slack", "U0SOMEONE") is None
    assert await provider.refresh("not-a-subject") is None


@pytest.mark.asyncio
async def test_the_shipped_example_lists_nobody():
    """A copied example lets no one in until you add your people."""
    provider = FileIdentityProvider("config/identity.example.yaml")
    assert provider._directory == []


_NEW_MEMBER = """
  - subject_id: "grace"
    email: "grace@example.com"
    display_name: "Grace"
    channel_accounts: { slack: "U0GRACE" }
    groups: ["Enterprise-DBA", "Enterprise-DBA-L2"]
"""


def _touch_later(path, text):
    import os

    stat = path.stat()
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


@pytest.mark.asyncio
async def test_a_member_added_to_the_file_is_recognized_without_a_restart(tmp_path, provider):
    assert await provider.resolve_by_external_account("slack", "U0GRACE") is None
    _touch_later(tmp_path / "identity.yaml", _IDENTITY_YAML + _NEW_MEMBER)
    grace = await provider.resolve_by_external_account("slack", "U0GRACE")
    assert grace is not None and grace.display_name == "Grace"


@pytest.mark.asyncio
async def test_a_broken_edit_keeps_the_last_good_directory(tmp_path, provider):
    _touch_later(tmp_path / "identity.yaml", "identity: [this is: not valid")
    ada = await provider.resolve_by_external_account("slack", "U0ADA")
    assert ada is not None and ada.display_name == "Ada"
