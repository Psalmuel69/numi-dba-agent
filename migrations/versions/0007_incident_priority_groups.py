"""incidents.priority, incidents.group_id

Revision ID: 0007
Revises: 0006
Create Date: 2026-09-29

Stage 5 of the monitor: incidents get a priority (P1-P4, from severity,
environment and the server's business impact) and can be correlated into a
group with incidents on related servers. Same existence-checked shape as
0006.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("incidents")}
    if "priority" not in columns:
        op.add_column("incidents", sa.Column("priority", sa.String(), nullable=True))
    if "group_id" not in columns:
        op.add_column("incidents", sa.Column("group_id", sa.String(), nullable=True))
    indexes = {i["name"] for i in inspector.get_indexes("incidents")}
    if "ix_incidents_group_id" not in indexes:
        op.create_index("ix_incidents_group_id", "incidents", ["group_id"])


def downgrade() -> None:
    op.drop_index("ix_incidents_group_id", table_name="incidents")
    op.drop_column("incidents", "group_id")
    op.drop_column("incidents", "priority")
