"""job_schedules and job_runs: the dashboard's Jobs page

Revision ID: 0009
Revises: 0008
Create Date: 2026-10-07

The Agent declares its scheduled jobs (daily report, weekly review,
maintenance reviews, housekeeping, ...) and records each run's start and
finish, so the dashboard can show what is scheduled, when it last ran and
how it went. New tables only; nothing existing changes. Same
existence-checked shape as 0006-0008.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "job_schedules" not in tables:
        op.create_table(
            "job_schedules",
            sa.Column("job_id", sa.String(), primary_key=True),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("category", sa.String(), nullable=False, server_default=""),
            sa.Column("schedule", sa.String(), nullable=False, server_default=""),
            sa.Column("trigger", sa.JSON(), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("how_to_enable", sa.String(), nullable=False, server_default=""),
            sa.Column("details", sa.JSON(), nullable=True),
            sa.Column("service", sa.String(), nullable=False, server_default="agent"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
    if "job_runs" not in tables:
        op.create_table(
            "job_runs",
            sa.Column("run_id", sa.String(), primary_key=True),
            sa.Column("job_id", sa.String(), nullable=False),
            sa.Column("target", sa.String(), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("detail", sa.Text(), nullable=False, server_default=""),
            sa.Column("duration_ms", sa.Integer(), nullable=True),
        )
        op.create_index("ix_job_runs_job_started", "job_runs", ["job_id", "started_at"])


def downgrade() -> None:
    op.drop_index("ix_job_runs_job_started", table_name="job_runs")
    op.drop_table("job_runs")
    op.drop_table("job_schedules")
