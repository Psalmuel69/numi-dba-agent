"""Numi's scheduled jobs, as the Agent declares them to the Gateway, and
each run's start and finish: what the dashboard's Jobs page shows.

A job's trigger is one of:
- {"cron": {"hour": 6, "minute": 0}} or with "day_of_week": "mon" (UTC);
- {"interval_seconds": 300};
- {"event": "alert"} (runs when something happens, never on a clock).
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

RUN_STATUSES = ("running", "succeeded", "failed", "skipped")
RunStatus = Literal["running", "succeeded", "failed", "skipped"]


class JobDeclaration(BaseModel):
    model_config = ConfigDict(extra="ignore")

    job_id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    category: str = ""
    # Human words for the schedule: "Daily at 06:00 UTC".
    schedule: str = ""
    trigger: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    # How to switch it on, when it is off ("Set DAILY_REPORT_SLACK_CHANNEL").
    how_to_enable: str = ""
    # Job-specific facts, e.g. the servers and intervals the monitor probes.
    details: dict[str, Any] = Field(default_factory=dict)


class JobDeclarations(BaseModel):
    """The Agent's whole set of jobs. Jobs it no longer declares are removed."""

    service: str = "agent"
    jobs: list[JobDeclaration]


class JobRunStart(BaseModel):
    target: str | None = Field(default=None, max_length=200)
    started_at: dt.datetime | None = None


class JobRunFinish(BaseModel):
    status: RunStatus
    detail: str = Field(default="", max_length=2000)
    finished_at: dt.datetime | None = None
