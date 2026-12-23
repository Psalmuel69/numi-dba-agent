"""Agent FastAPI app (spec §57).

`POST /v1/chat` is only ever called by a channel adapter that has *already*
verified the sender's enterprise identity and DBA-team membership — but the
Agent (and everything downstream) treats that as convenience, not as a
security boundary: the Gateway independently re-resolves identity from the
same `channel`/`channel_account_id` pair on every tool call regardless
(spec §62).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from numi.agent.alert_trigger import AlertPayload, AlertTriggerRunner
from numi.agent.autonomy.review import schedule_weekly_review
from numi.agent.autonomy.runtime import AutonomyRuntime
from numi.agent.context_store import build_context_manager
from numi.agent.jobs import JobRecorder, declared_jobs
from numi.agent.llm.registry import LLMRegistry
from numi.agent.maintenance_schedules import MaintenanceScheduleRunner
from numi.agent.orchestrator import AgentOrchestrator
from numi.agent.reply import AgentReply
from numi.agent.scheduled_report import (
    ChannelsDigestPublisher,
    DailyDigestRunner,
    schedule_daily_digest,
)
from numi.agent.tool_client import ToolClient
from numi.common.config import Settings, get_settings
from numi.common.models.identity import AUTONOMOUS_CHANNEL, UNVERIFIED_IDENTITY_DETAIL
from numi.common.observability import configure_logging, get_logger
from numi.common.service_auth import ServiceTokenIssuer, ServiceTokenVerifier

logger = get_logger(__name__)

# What Channels answers anyone not in the DBA directory (channels.api.app).
UNRECOGNIZED_ACCOUNT_TEXT = "Sorry, this account isn't recognized as a DBA team member."


def _refusal_for(exc: httpx.HTTPStatusError) -> AgentReply:
    """A refusal when the Gateway didn't recognize the account; anything
    else (a rejected service token, a Gateway error) is re-raised."""
    try:
        unrecognized = exc.response.status_code == 401 and (
            exc.response.json().get("detail") == UNVERIFIED_IDENTITY_DETAIL
        )
    except ValueError:
        unrecognized = False
    if not unrecognized:
        raise exc
    logger.info("chat_refused_unrecognized_account")
    return AgentReply(text=UNRECOGNIZED_ACCOUNT_TEXT, status="denied")


class ChatRequest(BaseModel):
    channel: str
    channel_account_id: str
    conversation_id: str
    channel_thread_id: str = ""
    message: str


class ApprovalEventRequest(BaseModel):
    channel: str
    channel_account_id: str
    conversation_id: str
    approval_id: str
    decision: str  # "approve" | "reject"


class AlertTriggerRequest(BaseModel):
    """What `channels.api.app`'s `/webhooks/alerts` forwards after verifying
    the external monitoring system's signature — see `agent.alert_trigger`."""

    server: str
    metric: str = ""
    current_value: str = ""
    threshold: str = ""
    severity: str = ""
    source: str = ""
    message: str = ""


class AlertTriggerResponse(BaseModel):
    ok: bool
    error: str = ""


def create_app(
    settings: Settings | None = None,
    *,
    gateway_transport=None,
    channels_transport=None,
    llm_registry: LLMRegistry | None = None,
) -> FastAPI:
    if settings is None:  # started by uvicorn --factory; tests pass their own
        settings = get_settings()
        settings.validate_startup(
            needs_llm=True, token_audiences=("numi-agent", "numi-gateway", "numi-channels")
        )
    configure_logging("agent", settings.log_level)

    issuer = ServiceTokenIssuer(settings.service_token_secret, settings.service_jwt_issuer)
    verifier = ServiceTokenVerifier(settings.service_token_secret, settings.service_jwt_issuer)
    tool_client = ToolClient(settings.gateway_base_url, issuer, transport=gateway_transport)
    llm_registry = llm_registry or LLMRegistry(settings)
    context = build_context_manager(settings)
    orchestrator = AgentOrchestrator(llm_registry, tool_client, context)
    logger.info(
        "llm_configured",
        default_provider=settings.effective_default_llm()[0],
        configured=settings.configured_llm_providers(),
        selection_enabled=llm_registry.selection_enabled(),
    )

    # The scheduled daily digest (agent service only — it owns the
    # orchestrator and, unlike `execution`, holds no database credential;
    # unlike `channels`, it is not a webhook front door whose lifecycle is
    # driven by inbound traffic). Constructed unconditionally but *started*
    # only if configured: `schedule_daily_digest` returns None and registers
    # nothing when `daily_report_slack_channel` is unset, which is the
    # default — see `agent.scheduled_report` for why "no channel" is the one
    # and only off switch.
    digest_runner = DailyDigestRunner(
        orchestrator=orchestrator,
        settings=settings,
        publisher=ChannelsDigestPublisher(
            settings.channels_base_url,
            issuer,
            transport=channels_transport,
            remember=context.remember_post,
        ),
    )

    # The alert-triggered investigation (see `agent.alert_trigger`) — same
    # "constructed unconditionally, only ever does anything if configured"
    # shape as the digest above, and for the same reason: `handle_alert`
    # itself refuses to run when `alert_webhook_slack_channel` is unset, so
    # there is nothing here to gate a second time.
    alert_trigger_runner = AlertTriggerRunner(
        orchestrator=orchestrator,
        settings=settings,
        publisher=ChannelsDigestPublisher(
            settings.channels_base_url,
            issuer,
            transport=channels_transport,
            remember=context.remember_post,
        ),
    )

    # The continuous monitor (see `agent.autonomy`): constructed always,
    # started only when MONITOR_SERVERS is set — the digest's shape again.
    monitor = AutonomyRuntime(
        settings=settings,
        tool_client=tool_client,
        notifier=ChannelsDigestPublisher(
            settings.channels_base_url,
            issuer,
            transport=channels_transport,
            remember=context.remember_post,
        ),
        orchestrator=orchestrator,
    )

    # Numi's own scheduled jobs and their runs, for the dashboard's Jobs page
    # (agent.jobs). Recording never changes what a job does.
    jobs = JobRecorder(tool_client, settings)
    monitor.jobs = jobs

    # Maintenance DBAs scheduled in chat (agent.maintenance_schedules): its
    # open runs, claimed once at the Gateway, every minute. Off on in-memory
    # SQLite (tests), like the job recorder.
    schedule_runner = MaintenanceScheduleRunner(
        tool_client=tool_client,
        publisher=ChannelsDigestPublisher(settings.channels_base_url, issuer, transport=channels_transport),
        settings=settings,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # Started here rather than at import time so a test importing this
        # module (or `create_app` being called to inspect routes) never
        # spins up a background job — and so the scheduler's event loop is
        # the one actually serving requests.
        scheduler = schedule_daily_digest(digest_runner, settings, jobs)
        monitor.start()
        if jobs.enabled:
            schedule_runner.start()
        review_scheduler = schedule_weekly_review(monitor, settings)
        declaring = (
            asyncio.create_task(jobs.keep_declared(lambda: declared_jobs(settings, monitor)))
            if jobs.enabled
            else None
        )
        try:
            yield
        finally:
            if declaring is not None:
                declaring.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await declaring
            await monitor.stop()
            await schedule_runner.stop()
            for running in (scheduler, review_scheduler):
                if running is not None:
                    running.shutdown(wait=False)

    app = FastAPI(title="Numi AI DBA Agent", version="0.1.0", lifespan=lifespan)
    app.state.monitor = monitor
    orchestrator.monitor = monitor  # for /maintenance review

    async def require_channel_service_token(x_service_token: str | None = Header(default=None)) -> None:
        if not x_service_token:
            raise HTTPException(status_code=401, detail="Missing service token.")
        try:
            verifier.verify(x_service_token, expected_audience="numi-agent")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=401, detail="Invalid service token.") from exc

    def refuse_reserved_channel(channel: str) -> None:
        # The autonomous channel is Numi's own monitor identity at the
        # Gateway. Nothing arriving as a chat message may claim it.
        if channel == AUTONOMOUS_CHANNEL:
            raise HTTPException(status_code=400, detail="Reserved channel.")

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.post("/v1/chat", response_model=AgentReply, dependencies=[Depends(require_channel_service_token)])
    async def chat(body: ChatRequest) -> AgentReply:
        refuse_reserved_channel(body.channel)
        logger.info("chat_received", channel=body.channel, conversation_id=body.conversation_id)
        await context.load(body.conversation_id)
        try:
            return await _chat(body)
        except httpx.HTTPStatusError as exc:
            return _refusal_for(exc)
        finally:
            await context.save(body.conversation_id)

    async def _chat(body: ChatRequest) -> AgentReply:
        # A reply in one of the monitor's incident threads carries that
        # incident's context (server, database, head blocker).
        try:
            incident = await monitor.incident_for_thread(body.channel_thread_id)
        except Exception as exc:  # noqa: BLE001 — context is a convenience, never a blocker
            logger.warning("incident_thread_lookup_failed", error=str(exc))
            incident = None
        if incident is not None:
            await orchestrator.attach_incident_context(
                conversation_id=body.conversation_id,
                channel=body.channel,
                channel_thread_id=body.channel_thread_id,
                channel_account_id=body.channel_account_id,
                incident=incident,
            )
        return await orchestrator.handle_message(
            channel=body.channel,
            channel_account_id=body.channel_account_id,
            conversation_id=body.conversation_id,
            channel_thread_id=body.channel_thread_id,
            message=body.message,
        )

    @app.post(
        "/v1/chat/events", response_model=AgentReply, dependencies=[Depends(require_channel_service_token)]
    )
    async def chat_events(body: ApprovalEventRequest) -> AgentReply:
        refuse_reserved_channel(body.channel)
        logger.info(
            "approval_event_received", conversation_id=body.conversation_id, decision=body.decision
        )
        try:
            return await _chat_event(body)
        except httpx.HTTPStatusError as exc:
            return _refusal_for(exc)

    async def _chat_event(body: ApprovalEventRequest) -> AgentReply:
        # A maintenance schedule's card: decided at the Gateway by schedule
        # id (agent.maintenance_schedules), whoever clicks and wherever.
        if body.approval_id.startswith("msch_"):
            return await orchestrator.schedules.decide(
                body.approval_id,
                "approve" if body.decision == "approve" else "reject",
                body.channel,
                body.channel_account_id,
            )
        # An incident's card: routed by approval id to the monitor, which
        # asked for it — not to a chat conversation.
        try:
            incident = await monitor.incident_for_approval(body.approval_id)
        except Exception as exc:  # noqa: BLE001 — fall back to the chat path
            logger.warning("incident_approval_lookup_failed", error=str(exc))
            incident = None
        if incident is not None:
            return await monitor.handle_incident_approval(
                incident,
                approval_id=body.approval_id,
                decision=body.decision,
                channel=body.channel,
                channel_account_id=body.channel_account_id,
            )
        # A chat card: its pending approval may predate this process.
        await context.load(body.conversation_id)
        try:
            return await orchestrator.handle_approval_decision(
                conversation_id=body.conversation_id,
                decision=body.decision,
                channel=body.channel,
                channel_account_id=body.channel_account_id,
                approval_id=body.approval_id,
            )
        finally:
            await context.save(body.conversation_id)

    @app.post(
        "/v1/alerts/trigger",
        response_model=AlertTriggerResponse,
        dependencies=[Depends(require_channel_service_token)],
    )
    async def alerts_trigger(body: AlertTriggerRequest) -> AlertTriggerResponse:
        logger.info("alert_trigger_received", server=body.server, metric=body.metric)
        async with jobs.run("alert_investigation", target=body.server[:200] or None) as run:
            outcome = await alert_trigger_runner.handle_alert(
                AlertPayload(
                    server=body.server,
                    metric=body.metric,
                    current_value=body.current_value,
                    threshold=body.threshold,
                    severity=body.severity,
                    source=body.source,
                    message=body.message,
                )
            )
            if getattr(outcome, "suppressed", False):
                what = body.metric or "this alert"
                run.status, run.detail = "skipped", f"Cooldown: {what} was investigated recently"
            elif not outcome.ok:
                run.status, run.detail = "failed", outcome.error or "The investigation didn't finish"
            else:
                run.detail = f"Investigated {body.metric or 'the alert'} and posted the result"
        return AlertTriggerResponse(ok=outcome.ok, error=outcome.error)

    return app

