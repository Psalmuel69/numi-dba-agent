"""Canonical database target model (spec §10).

This is the *only* shape a "where should this run" value is allowed to take
anywhere in the system. The LLM never invents a connection string or host —
it fills in fields of this model, and the Gateway resolves/validates every
field against the database inventory (spec §11) before anything downstream
sees it.
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Environment(str, Enum):
    DEVELOPMENT = "development"
    UAT = "uat"
    PRODUCTION = "production"


class Platform(str, Enum):
    SQLSERVER = "sqlserver"
    POSTGRESQL = "postgresql"
    MYSQL = "mysql"
    MARIADB = "mariadb"


class DatabaseTarget(BaseModel):
    """A partially- or fully-specified pointer into the database inventory.

    Fields are optional individually because different tools require
    different levels of specificity (spec §10) — but every field that *is*
    supplied must resolve to a real inventory entry; free-text hostnames or
    connection strings are never accepted.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    environment: Environment
    platform: Platform | None = None
    cluster: str | None = None
    instance: str | None = None
    database: str | None = None
    schema_name: str | None = Field(default=None, alias="schema")
    object_name: str | None = Field(default=None, alias="object")

    # Operation-specific scoping identifiers. These are *not* free network
    # addresses — they are validated by the Gateway against live server state
    # returned from prior read-only tool calls, never taken as ground truth
    # from the LLM alone for write operations.
    session_id: str | None = None
    query_id: str | None = None

    @classmethod
    def from_stored(cls, stored: dict) -> DatabaseTarget:
        """A target back from `model_dump()` (an approval's). The dump writes
        field names and validation takes only the aliases, on purpose: what
        an LLM proposes must use "schema"/"object"."""
        return cls.model_validate({cls.model_fields[k].alias or k: v for k, v in stored.items()})

    @model_validator(mode="after")
    def _require_instance_scope(self) -> DatabaseTarget:
        # At minimum every target must identify an environment; the Gateway's
        # target-validation stage enforces the operation-specific minimum
        # field set (see gateway.domain.target_validation).
        return self


