"""maintenance_schedules: maintenance DBAs schedule from chat

Revision ID: 0010
Revises: 0009
Create Date: 2026-10-08

Numi now suggests maintenance and DBAs schedule it from chat (statistics
updates and index rebuilds, once or recurring); in production a schedule
carries a change ticket and an approval. The Gateway checks each call made
under a schedule against this table. New table only; nothing existing
changes. Same existence-checked shape as 0006-0009.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "maintenance_schedules" in set(sa.inspect(bind).get_table_names()):
        return
    op.create_table(
        "maintenance_schedules",
        sa.Column("schedule_id", sa.String(), primary_key=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("owner_subject_id", sa.String(), nullable=False),
        sa.Column("owner_display", sa.String(), nullable=False, server_default=""),
        sa.Column("owner_channel", sa.String(), nullable=False),
        sa.Column("owner_channel_account_id", sa.String(), nullable=False),
        sa.Column("conversation_id", sa.String(), nullable=False, server_default=""),
        sa.Column("server_id", sa.String(), nullable=False),
        sa.Column("environment", sa.String(), nullable=False),
        sa.Column("databases", sa.JSON(), nullable=True),
        sa.Column("operations", sa.JSON(), nullable=True),
        sa.Column("cadence", sa.JSON(), nullable=True),
        sa.Column("change_ticket", sa.String(), nullable=True),
        sa.Column("max_items", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("run_minutes", sa.Integer(), nullable=False, server_default="60"),
        sa.Column("needs_approval", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("approver_subject_id", sa.String(), nullable=True),
        sa.Column("approver_display", sa.String(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("request_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("warnings", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_occurrence_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_id", sa.String(), nullable=True),
    )
    op.create_index("ix_maintenance_schedules_status", "maintenance_schedules", ["status"])
    op.create_index("ix_maintenance_schedules_server_id", "maintenance_schedules", ["server_id"])


def downgrade() -> None:
    op.drop_index("ix_maintenance_schedules_server_id", table_name="maintenance_schedules")
    op.drop_index("ix_maintenance_schedules_status", table_name="maintenance_schedules")
    op.drop_table("maintenance_schedules")
