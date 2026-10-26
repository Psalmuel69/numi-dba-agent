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
from numi.common.observability import get_logger

logger = get_logger(__name__)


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
    roles. An edit to the file is picked up on the next lookup, no restart
    needed; an edit that doesn't load keeps the last good directory.
    """

    def __init__(self, config_path: str | Path):
        self._path = config_file(config_path)
        self._mtime_ns = self._path.stat().st_mtime_ns
        self._load()

    def _load(self) -> None:
        raw = yaml.safe_load(self._path.read_text(encoding="utf-8")) or {}
        roles = GroupRoleMapping(raw["identity"])
        directory = [_DirectoryEntry(entry) for entry in raw.get("directory") or []]
        self._roles, self._directory = roles, directory

    def _reload_if_changed(self) -> None:
        try:
            mtime_ns = self._path.stat().st_mtime_ns
            if mtime_ns == self._mtime_ns:
                return
            self._mtime_ns = mtime_ns
            self._load()
            logger.info("identity_directory_reloaded", entries=len(self._directory))
        except Exception as exc:  # noqa: BLE001 — a half-saved or broken edit: keep the last good one
            logger.warning("identity_directory_reload_failed", error=str(exc))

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
        self._reload_if_changed()
        for entry in self._directory:
            if entry.channel_accounts.get(channel) == external_account_id:
                return self._to_identity(entry)
        return None

    async def refresh(self, subject_id: str) -> VerifiedIdentity | None:
        self._reload_if_changed()
        for entry in self._directory:
            if entry.subject_id == subject_id:
                return self._to_identity(entry)
        return None
