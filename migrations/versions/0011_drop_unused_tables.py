"""drop the tables nothing reads or writes

Revision ID: 0011
Revises: 0010
Create Date: 2026-10-17

0001 built these from early models that no code ever used: users,
identity_groups, roles and role_bindings (identity and roles come from
config/identity.yaml and the identity provider), tools and tool_versions
(the tool catalog lives in code), conversations and agent_sessions (chat
state lives in the Agent and Redis), tool_requests and tool_executions (the
audit trail records every call), change_requests and knowledge_documents.
They hold no rows. agent_sessions goes before conversations, which it
refers to. Existence-checked, like 0002's clean-up.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

UNUSED_TABLES = (
    "agent_sessions",
    "conversations",
    "role_bindings",
    "roles",
    "identity_groups",
    "users",
    "tool_versions",
    "tools",
    "tool_executions",
    "tool_requests",
    "change_requests",
    "knowledge_documents",
)


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    for table in UNUSED_TABLES:
        if table in existing:
            op.drop_table(table)


def downgrade() -> None:
    # Nothing used these tables and they held no rows, so there's nothing to
    # put back; recreating them empty would only bring back dead schema.
    pass
