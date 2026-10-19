"""IdentityProvider abstraction (spec §3).

`IdentityProvider` is the *only* legitimate source of a `VerifiedIdentity`.
Channel adapters call `resolve_by_external_account` with the raw account id
from Slack; the Agent, Gateway, and Policy Engine never see — and never
trust — a raw channel username again after that point.

Two implementations: `FileIdentityProvider` here (the people listed in
config/identity.yaml) and `OIDCIdentityProvider` (your identity provider's
SCIM directory), selected by `IDENTITY_PROVIDER`.
"""

from __future__ import annotations

import datetime as dt
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

import yaml

from numi.common.config_files import config_file
from numi.common.models.identity import DBARole, VerifiedIdentity


class IdentityProvider(ABC):
    """Resolves a channel account into a verified enterprise identity.

    Implementations MUST NOT accept a display name, a free-text username, or
    any claim asserted by the LLM as input — only a channel-verified account
    identifier (e.g. a Slack user id from a signature-verified webhook, or a
    service account's id from configuration).
    """

    @abstractmethod
    async def resolve_by_external_account(
        self, channel: str, external_account_id: str
    ) -> VerifiedIdentity | None:
        """Return the verified identity for this channel account, or None."""

    @abstractmethod
    async def refresh(self, subject_id: str) -> VerifiedIdentity | None:
        """Re-resolve an identity by subject id (used to re-check group
        membership / MFA state at authorization time, rather than trusting a
        cached identity indefinitely)."""


class GroupRoleMapping:
    """Enterprise group -> `DBARole` mapping, loaded from configuration.

    Extracted so both providers derive roles through *the same* code from
    *the same* config section: which enterprise group grants which DBA role
    is a security-relevant decision that must live entirely in
    `config/identity.yaml` (see docs/SECURITY.md, "Identity"), never in a
    provider's own logic, and certainly never in two divergent copies of it.

    Two independent gates, both required: membership of a `dba_team` group
    makes someone a DBA at all, and a role's own group list grants that
    specific role. Someone in `Enterprise-DBA-L3` but *not* in any
    `dba_team` group gets no roles — so removing a leaver from one group
    revokes everything.
    """

    def __init__(self, identity_cfg: dict[str, Any]) -> None:
        self._dba_team_groups: set[str] = set(identity_cfg["groups"]["dba_team"])
        self._role_group_map: dict[DBARole, set[str]] = {
            DBARole(role_name): set(role_cfg["groups"])
            for role_name, role_cfg in identity_cfg["roles"].items()
        }

    def derive_roles(self, groups: list[str]) -> list[DBARole]:
        group_set = set(groups)
        if not (group_set & self._dba_team_groups):
            return []
        return [
            role
            for role, required_groups in self._role_group_map.items()
            if group_set & required_groups
        ]


class _DirectoryEntry:
    __slots__ = ("subject_id", "email", "display_name", "channel_accounts", "groups", "mfa")

    def __init__(self, raw: dict[str, Any]) -> None:
        self.subject_id: str = raw["subject_id"]
        self.email: str = raw["email"]
        self.display_name: str = raw["display_name"]
        self.channel_accounts: dict[str, str] = raw.get("channel_accounts", {})
        self.groups: list[str] = raw.get("groups", [])
        self.mfa: bool = raw.get("mfa_satisfied", False)


class FileIdentityProvider(IdentityProvider):
    """The people listed in the identity file's `directory`, each with the
    channel accounts (a Slack member id, a scheduled job's `service`
    account) that are them, and the enterprise groups that give their
    roles. Edit the file and restart the Gateway and Channels to change it.
    """

    def __init__(self, config_path: str | Path):
        raw = yaml.safe_load(config_file(config_path).read_text(encoding="utf-8")) or {}
        self._roles = GroupRoleMapping(raw["identity"])
        self._directory: list[_DirectoryEntry] = [
            _DirectoryEntry(entry) for entry in raw.get("directory") or []
        ]

    def _to_identity(self, entry: _DirectoryEntry) -> VerifiedIdentity:
        return VerifiedIdentity(
            subject_id=entry.subject_id,
            email=entry.email,
            display_name=entry.display_name,
            enterprise_groups=list(entry.groups),
            dba_roles=self._roles.derive_roles(entry.groups),
            mfa_satisfied=entry.mfa,
            authenticated_at=dt.datetime.now(dt.UTC).isoformat(),
        )

    async def resolve_by_external_account(
        self, channel: str, external_account_id: str
    ) -> VerifiedIdentity | None:
        for entry in self._directory:
            if entry.channel_accounts.get(channel) == external_account_id:
                return self._to_identity(entry)
        return None

    async def refresh(self, subject_id: str) -> VerifiedIdentity | None:
        for entry in self._directory:
            if entry.subject_id == subject_id:
                return self._to_identity(entry)
        return None
