"""ToolClient (spec §6, §18, §36).

The Agent's *only* route to a tool call is through this client, which talks
exclusively to the Gateway over HTTP with a signed service token. There is
no other network path out of the Agent process toward a database, the
Execution Service, or the Gateway's internals.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx

from numi.common.models.decision_event import DecisionEventCreateRequest
from numi.common.models.incident import (
    IncidentCreateRequest,
    IncidentEventCreateRequest,
    IncidentEventView,
    IncidentStateConflict,
    IncidentUpdateRequest,
    IncidentView,
    MetricBaseline,
    MetricSample,
    MetricSampleBatch,
    MetricTrend,
)
from numi.common.models.investigation import (
    InvestigationCreateRequest,
    InvestigationEventCreateRequest,
    InvestigationMemoryEntry,
    InvestigationUpdateRequest,
)
from numi.common.models.jobs import JobDeclarations, JobRunStart
from numi.common.models.maintenance_schedule import MaintenanceScheduleCreate, ScheduleDecision
from numi.common.models.tool import ToolCallRequest, ToolCallResponse, ToolDefinition
from numi.common.observability import get_logger
from numi.common.service_auth import ServiceTokenIssuer

logger = get_logger(__name__)

# A bound on the Agent's own wait for one tool-call round trip (Gateway,
# Execution Service and the real database). An overloaded database can
# make even a trivial read exceed it; the caller
# (`orchestrator._submit_and_relay`) turns the timeout into a clear reply,
# and the bound keeps a playbook's several steps from compounding into
# minutes. Mirrors `GeminiLLMProvider._REQUEST_TIMEOUT_SECONDS` on the other
# side of the pipeline.
_SUBMIT_TIMEOUT_SECONDS = 15.0
# Approve/reject: a decision re-resolves the approver and re-validates the
# target server-side, and was measured live at 2.5s+ on a busy stack.
_DECISION_TIMEOUT_SECONDS = 30.0


class ToolClient:
    def __init__(
        self,
        base_url: str,
        issuer: ServiceTokenIssuer,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._base_url = base_url
        self._issuer = issuer
        self._transport = transport
        # tool_id -> the Gateway's own `max_execution_time` for it, learned
        # from every `available_tools()` response (see `_submit_timeout`).
        self._tool_time_limits: dict[str, int] = {}

    def _submit_timeout(self, tool_id: str) -> float:
        """How long to wait for one tool call: never less than
        `_SUBMIT_TIMEOUT_SECONDS`, and never less than the Gateway's own
        execution limit for that tool plus a little transport headroom, so a
        call that succeeds within its limit (e.g. get_tables taking 16 s of
        its 30 s) isn't abandoned."""
        limit = self._tool_time_limits.get(tool_id)
        return max(_SUBMIT_TIMEOUT_SECONDS, limit + 5.0) if limit else _SUBMIT_TIMEOUT_SECONDS

    def _headers(self) -> dict[str, str]:
        token = self._issuer.issue(service_name="agent", audience="numi-gateway")
        return {"X-Service-Token": token}

    async def available_tools(
        self, channel: str, channel_account_id: str
    ) -> list[ToolDefinition]:
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.get(
                "/v1/tools",
                params={"channel": channel, "channel_account_id": channel_account_id},
                headers=self._headers(),
            )
            response.raise_for_status()
            tools = [ToolDefinition.model_validate(t) for t in response.json()]
            self._tool_time_limits.update({t.tool_id: t.max_execution_time for t in tools})
            return tools

    async def list_servers(self) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.get("/v1/catalog/servers", headers=self._headers())
            response.raise_for_status()
            return response.json()

    async def get_server_catalog(self, server_id: str) -> dict[str, Any]:
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.get(
                f"/v1/catalog/servers/{server_id}", headers=self._headers()
            )
            if response.status_code == 404:
                return {}
            response.raise_for_status()
            return response.json()

    async def refresh_catalog(
        self, channel: str, channel_account_id: str, server_id: str | None = None
    ) -> dict[str, Any]:
        path = "/v1/catalog/refresh" + (f"/{server_id}" if server_id else "")
        async with httpx.AsyncClient(
            base_url=self._base_url, transport=self._transport, timeout=300
        ) as client:
            response = await client.post(
                path,
                json={"channel": channel, "channel_account_id": channel_account_id},
                headers=self._headers(),
            )
            if response.status_code >= 400:
                return {"status": "ERROR", "detail": response.json().get("detail", "error")}
            return response.json()

    async def submit(self, request: ToolCallRequest) -> ToolCallResponse:
        async with httpx.AsyncClient(
            base_url=self._base_url,
            transport=self._transport,
            timeout=self._submit_timeout(request.tool_id),
        ) as client:
            response = await client.post(
                "/v1/tool-calls", json=request.model_dump(mode="json"), headers=self._headers()
            )
            response.raise_for_status()
            return ToolCallResponse.model_validate(response.json())

    async def approve(self, approval_id: str, channel: str, channel_account_id: str) -> dict[str, Any]:
        return await self._decide(approval_id, "approve", channel, channel_account_id)

    async def reject(self, approval_id: str, channel: str, channel_account_id: str) -> dict[str, Any]:
        return await self._decide(approval_id, "reject", channel, channel_account_id)

    async def _decide(
        self, approval_id: str, decision: str, channel: str, channel_account_id: str
    ) -> dict[str, Any]:
        """Approve/reject with a real timeout (not httpx's 5 s default, which a
        slow Gateway approve can exceed after recording the approval).
        Transport failures come back as an ERROR result, not an exception, and
        a 409 for a decision that already happened reports the approval's
        actual state, so a repeated click after a lost response carries on.
        The Gateway still re-checks the action hash, expiry and single use
        when the action is submitted."""
        expected = {"approve": "APPROVED", "reject": "REJECTED"}[decision]
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url, transport=self._transport, timeout=_DECISION_TIMEOUT_SECONDS
            ) as client:
                response = await client.post(
                    f"/v1/approvals/{approval_id}/{decision}",
                    json={"channel": channel, "channel_account_id": channel_account_id},
                    headers=self._headers(),
                )
                if response.status_code == 409:
                    current = await client.get(
                        f"/v1/approvals/{approval_id}", headers=self._headers()
                    )
                    if current.status_code == 200 and current.json().get("status") == expected:
                        return {"approval_id": approval_id, "status": expected, "already": True}
                if response.status_code >= 400:
                    return {"status": "ERROR", "detail": response.json().get("detail", "error")}
                return response.json()
        except httpx.HTTPError as exc:
            logger.warning(
                "approval_decision_transport_failed",
                approval_id=approval_id,
                decision=decision,
                error_type=type(exc).__name__,
            )
            return {
                "status": "ERROR",
                "detail": (
                    "the Gateway didn't answer in time. Your decision may still have been "
                    "recorded; press the button again to carry on."
                ),
            }

    # -- Investigation persistence/recall -----------------------------------
    # All four below are best-effort by construction: memory is an
    # enhancement to an investigation, never a dependency of it, so a
    # Gateway hiccup here must never surface to the caller as an exception
    # — verified-live precedent for this posture is `alert_trigger.py`'s
    # treatment of its cooldown backend the same way.

    async def create_investigation(self, request: InvestigationCreateRequest) -> None:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.post(
                    "/v1/investigations",
                    json=request.model_dump(mode="json"),
                    headers=self._headers(),
                )
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 — never block an investigation on this
            logger.warning(
                "create_investigation_failed",
                investigation_id=request.investigation_id,
                error=str(exc),
            )

    async def update_investigation(
        self, investigation_id: str, request: InvestigationUpdateRequest
    ) -> None:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.patch(
                    f"/v1/investigations/{investigation_id}",
                    json=request.model_dump(mode="json"),
                    headers=self._headers(),
                )
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "update_investigation_failed", investigation_id=investigation_id, error=str(exc)
            )

    async def append_investigation_event(
        self, investigation_id: str, request: InvestigationEventCreateRequest
    ) -> None:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.post(
                    f"/v1/investigations/{investigation_id}/events",
                    json=request.model_dump(mode="json"),
                    headers=self._headers(),
                )
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "append_investigation_event_failed",
                investigation_id=investigation_id,
                error=str(exc),
            )

    async def get_investigation_memory(
        self, server_id: str, *, exclude_investigation_id: str | None = None, limit: int = 3
    ) -> list[InvestigationMemoryEntry]:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.get(
                    f"/v1/investigations/memory/{server_id}",
                    params={
                        k: v
                        for k, v in {
                            "exclude_investigation_id": exclude_investigation_id,
                            "limit": limit,
                        }.items()
                        if v is not None
                    },
                    headers=self._headers(),
                )
                response.raise_for_status()
                return [InvestigationMemoryEntry.model_validate(e) for e in response.json()]
        except Exception as exc:  # noqa: BLE001 — a lookup failure means "no memory,"
            # not "the investigation can't start."
            logger.warning("get_investigation_memory_failed", server_id=server_id, error=str(exc))
            return []

    async def get_cross_server_patterns(
        self,
        *,
        playbook_id: str,
        environment: str | None = None,
        exclude_server_id: str | None = None,
        limit: int = 5,
    ) -> list[InvestigationMemoryEntry]:
        """Best-effort, same posture as `get_investigation_memory` — a
        lookup failure means "no cross-server pattern," never "the
        investigation can't proceed."""
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.get(
                    "/v1/investigations/correlate",
                    params={
                        k: v
                        for k, v in {
                            "playbook_id": playbook_id,
                            "environment": environment,
                            "exclude_server_id": exclude_server_id,
                            "limit": limit,
                        }.items()
                        if v is not None
                    },
                    headers=self._headers(),
                )
                response.raise_for_status()
                return [InvestigationMemoryEntry.model_validate(e) for e in response.json()]
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "get_cross_server_patterns_failed", playbook_id=playbook_id, error=str(exc)
            )
            return []

    async def log_decision_event(self, request: DecisionEventCreateRequest) -> None:
        """Best-effort, same posture as the four methods above — pure
        telemetry, never worth blocking or failing the caller over. On
        total failure this logs locally so the signal isn't silently lost
        even from local logs (the one place this differs from the others:
        there is no other record of this event at all if both the Gateway
        call and this log line were to vanish)."""
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.post(
                    "/v1/decision-events",
                    json=request.model_dump(mode="json"),
                    headers=self._headers(),
                )
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "log_decision_event_failed", event_type=request.event_type, error=str(exc)
            )

    # -- Incidents (the monitor, agent.autonomy) ----------------------------
    # Unlike investigation memory above, the core incident calls RAISE on
    # failure: an incident that was never stored must not be announced in
    # Slack (nobody could look it up, and the next cycle would announce it
    # again). The monitor's own loop catches and logs, and retries on the
    # next cycle. Samples and baselines stay best-effort — they only feed
    # the spike detector.

    async def list_incidents(
        self,
        *,
        open_only: bool = False,
        server_id: str | None = None,
        fingerprint: str | None = None,
        approval_id: str | None = None,
        slack_thread_ts: str | None = None,
        group_id: str | None = None,
        since_minutes: int | None = None,
        limit: int = 50,
    ) -> list[IncidentView]:
        params = {
            k: v
            for k, v in {
                "open_only": "true" if open_only else None,
                "server_id": server_id,
                "fingerprint": fingerprint,
                "approval_id": approval_id,
                "slack_thread_ts": slack_thread_ts,
                "group_id": group_id,
                "since_minutes": since_minutes,
                "limit": limit,
            }.items()
            if v is not None
        }
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.get("/v1/incidents", params=params, headers=self._headers())
            response.raise_for_status()
            return [IncidentView.model_validate(i) for i in response.json()]

    async def get_incident(self, incident_id: str) -> IncidentView | None:
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.get(f"/v1/incidents/{incident_id}", headers=self._headers())
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return IncidentView.model_validate(response.json())

    async def create_incident(self, request: IncidentCreateRequest) -> IncidentView:
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.post(
                "/v1/incidents", json=request.model_dump(mode="json"), headers=self._headers()
            )
            response.raise_for_status()
            return IncidentView.model_validate(response.json())

    async def update_incident(
        self, incident_id: str, request: IncidentUpdateRequest
    ) -> IncidentView | None:
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.patch(
                f"/v1/incidents/{incident_id}",
                json=request.model_dump(mode="json", exclude_none=True),
                headers=self._headers(),
            )
            if response.status_code == 404:
                return None
            if response.status_code == 409:
                raise IncidentStateConflict(response.json().get("detail", "state conflict"))
            response.raise_for_status()
            return IncidentView.model_validate(response.json())

    async def append_incident_event(
        self, incident_id: str, request: IncidentEventCreateRequest
    ) -> None:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.post(
                    f"/v1/incidents/{incident_id}/events",
                    json=request.model_dump(mode="json"),
                    headers=self._headers(),
                )
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 — the timeline is a record, not a control path
            logger.warning(
                "append_incident_event_failed",
                incident_id=incident_id,
                event_type=request.event_type,
                error=str(exc),
            )

    async def incident_events(self, incident_id: str) -> list[IncidentEventView]:
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.get(
                f"/v1/incidents/{incident_id}/events", headers=self._headers()
            )
            response.raise_for_status()
            return [IncidentEventView.model_validate(e) for e in response.json()]

    async def add_metric_samples(self, samples: list[MetricSample]) -> None:
        if not samples:
            return
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.post(
                    "/v1/metric-samples",
                    json=MetricSampleBatch(samples=samples).model_dump(mode="json"),
                    headers=self._headers(),
                )
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            logger.warning("add_metric_samples_failed", count=len(samples), error=str(exc))

    async def metric_baseline(
        self, server_id: str, metric: str, *, window_hours: int = 24
    ) -> MetricBaseline | None:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.get(
                    "/v1/metric-samples/baseline",
                    params={"server_id": server_id, "metric": metric, "window_hours": window_hours},
                    headers=self._headers(),
                )
                response.raise_for_status()
                return MetricBaseline.model_validate(response.json())
        except Exception as exc:  # noqa: BLE001 — no baseline just means no spike detection
            logger.warning(
                "metric_baseline_failed", server_id=server_id, metric=metric, error=str(exc)
            )
            return None

    async def metric_trend(
        self, server_id: str, metric: str, *, window_hours: int = 168
    ) -> MetricTrend | None:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.get(
                    "/v1/metric-samples/trend",
                    params={"server_id": server_id, "metric": metric, "window_hours": window_hours},
                    headers=self._headers(),
                )
                response.raise_for_status()
                return MetricTrend.model_validate(response.json())
        except Exception as exc:  # noqa: BLE001 — no trend just means no projection
            logger.warning("metric_trend_failed", server_id=server_id, metric=metric, error=str(exc))
            return None

    async def prune_metric_samples(self, *, older_than_days: int = 14) -> int | None:
        """How many samples were removed, or None if the call failed."""
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.post(
                    "/v1/metric-samples/prune",
                    params={"older_than_days": older_than_days},
                    headers=self._headers(),
                )
                response.raise_for_status()
                deleted = response.json().get("deleted")
                return int(deleted) if isinstance(deleted, int) else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("prune_metric_samples_failed", error=str(exc))
            return None

    # -- Scheduled jobs (the dashboard's Jobs page). Never fatal: a job runs
    #    whether or not its record could be written. ----------------------

    async def declare_jobs(self, declarations: JobDeclarations) -> bool:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.put(
                    "/v1/jobs", json=declarations.model_dump(mode="json"), headers=self._headers()
                )
                response.raise_for_status()
                return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("declare_jobs_failed", error=str(exc))
            return False

    async def start_job_run(self, job_id: str, target: str | None = None) -> str | None:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.post(
                    f"/v1/jobs/{job_id}/runs",
                    json=JobRunStart(target=target).model_dump(mode="json"),
                    headers=self._headers(),
                )
                response.raise_for_status()
                return str(response.json()["run_id"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("start_job_run_failed", job_id=job_id, error=str(exc))
            return None

    async def finish_job_run(self, run_id: str, status: str, detail: str = "") -> None:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.patch(
                    f"/v1/jobs/runs/{run_id}",
                    json={"status": status, "detail": detail[:2000]},
                    headers=self._headers(),
                )
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            logger.warning("finish_job_run_failed", run_id=run_id, error=str(exc))

    async def last_job_success(self, job_id: str, target: str | None = None) -> dt.datetime | None:
        """When `job_id` last succeeded (for `target`), or None if never or unknown."""
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.get(
                    f"/v1/jobs/{job_id}/runs/last",
                    params={"target": target} if target else None,
                    headers=self._headers(),
                )
                response.raise_for_status()
                finished = response.json().get("finished_at")
                return dt.datetime.fromisoformat(finished) if finished else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("last_job_success_failed", job_id=job_id, error=str(exc))
            return None

    # -- Autonomy (the Gateway's policy view and the breaker's inputs) -------

    async def record_autonomy_outcome(
        self, *, request_id: str, server_id: str, tool_id: str, outcome: str, incident_id: str
    ) -> None:
        """Best-effort: a lost report can only leave the breaker *less*
        restrictive, so it's logged loudly rather than retried forever."""
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.post(
                    "/v1/autonomy/outcomes",
                    json={
                        "request_id": request_id,
                        "server_id": server_id,
                        "tool_id": tool_id,
                        "outcome": outcome,
                        "incident_id": incident_id,
                    },
                    headers=self._headers(),
                )
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "record_autonomy_outcome_failed",
                request_id=request_id,
                outcome=outcome,
                error=str(exc),
            )

    async def autonomy_review(self, *, days: int = 7) -> dict[str, Any]:
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.get(
                "/v1/autonomy/review", params={"days": days}, headers=self._headers(), timeout=60
            )
            response.raise_for_status()
            return response.json()

    async def autonomy_status(self, *, window_days: int = 7) -> dict[str, Any]:
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.get(
                "/v1/autonomy/status", params={"window_days": window_days}, headers=self._headers()
            )
            response.raise_for_status()
            return response.json()

    # -- Maintenance schedules a DBA asks for in chat (the Gateway decides
    #    everything; see gateway.domain.maintenance_schedules). ------------

    async def create_maintenance_schedule(self, request: MaintenanceScheduleCreate) -> dict[str, Any]:
        """The schedule's view, or {"error": ..., "missing": [...]} when the
        Gateway refused it (`missing`: what the DBA can supply to fix it)."""
        return await self._schedule_call("POST", "/v1/maintenance-schedules", request.model_dump(mode="json"))

    async def list_maintenance_schedules(
        self, *, statuses: list[str] | None = None, server_id: str | None = None
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if statuses:
            params["status"] = statuses
        if server_id:
            params["server_id"] = server_id
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.get("/v1/maintenance-schedules", params=params, headers=self._headers())
            response.raise_for_status()
            return list(response.json().get("items") or [])

    async def get_maintenance_schedule(self, schedule_id: str) -> dict[str, Any]:
        return await self._schedule_call("GET", f"/v1/maintenance-schedules/{schedule_id}", None)

    async def decide_maintenance_schedule(
        self, schedule_id: str, decision: str, channel: str, channel_account_id: str
    ) -> dict[str, Any]:
        body = ScheduleDecision(
            channel=channel,
            channel_account_id=channel_account_id,
            decision=decision,  # type: ignore[arg-type]
        )
        return await self._schedule_call(
            "POST", f"/v1/maintenance-schedules/{schedule_id}/decision", body.model_dump(mode="json")
        )

    async def due_maintenance_runs(self) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.get("/v1/maintenance-schedules/due", headers=self._headers())
            response.raise_for_status()
            return list(response.json().get("items") or [])

    async def claim_maintenance_run(self, schedule_id: str, occurrence_start: str) -> str | None:
        """The run's job run id, or None when it was already started (or
        closed) — then it isn't run again."""
        async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
            response = await client.post(
                f"/v1/maintenance-schedules/{schedule_id}/runs",
                json={"occurrence_start": occurrence_start},
                headers=self._headers(),
            )
            if response.status_code == 409:
                return None
            response.raise_for_status()
            return str(response.json()["run_id"])

    async def _schedule_call(self, method: str, path: str, body: dict | None) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport) as client:
                response = await client.request(method, path, json=body, headers=self._headers(), timeout=60)
        except Exception as exc:  # noqa: BLE001 — the DBA gets a plain answer
            logger.warning("maintenance_schedule_call_failed", path=path, error=str(exc))
            return {"error": "I couldn't reach the Gateway just now. Try again in a moment.", "missing": []}
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code >= 400:
            detail = data.get("detail") if isinstance(data, dict) else None
            return {
                "error": detail
                if isinstance(detail, str)
                else f"The Gateway refused it ({response.status_code}).",
                "code": data.get("code") if isinstance(data, dict) else None,
                "missing": list(data.get("missing") or []) if isinstance(data, dict) else [],
            }
        return data
