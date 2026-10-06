"""audit_events tamper evidence: seq, prev_hash, row_hash; audit_chain_head

Revision ID: 0008
Revises: 0007
Create Date: 2026-10-04

The operations dashboard's Audit Explorer shows whether the audit trail is
intact. Rows are sealed into a hash chain by the Gateway shortly after they
are written (gateway.domain.audit_chain); the write path itself is
unchanged, so these columns start empty and existing rows are sealed by the
first pass. Same existence-checked shape as 0006/0007.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("audit_events")}
    if "seq" not in columns:
        op.add_column("audit_events", sa.Column("seq", sa.BigInteger(), nullable=True))
    if "prev_hash" not in columns:
        op.add_column("audit_events", sa.Column("prev_hash", sa.String(length=64), nullable=True))
    if "row_hash" not in columns:
        op.add_column("audit_events", sa.Column("row_hash", sa.String(length=64), nullable=True))
    indexes = {i["name"] for i in inspector.get_indexes("audit_events")}
    if "ux_audit_events_seq" not in indexes:
        op.create_index("ux_audit_events_seq", "audit_events", ["seq"], unique=True)
    if "audit_chain_head" not in inspector.get_table_names():
        op.create_table(
            "audit_chain_head",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("seq", sa.BigInteger(), nullable=False),
            sa.Column("head_hash", sa.String(length=64), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    op.drop_table("audit_chain_head")
    op.drop_index("ux_audit_events_seq", table_name="audit_events")
    op.drop_column("audit_events", "row_hash")
    op.drop_column("audit_events", "prev_hash")
    op.drop_column("audit_events", "seq")
