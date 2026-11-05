"""Process-wide configuration (spec §33).

Every service imports `get_settings()` rather than reading `os.environ`
directly, so there is exactly one place that knows how configuration is
sourced: the environment docker-compose gives each service, and its secret
files in /run/secrets, each named after a setting. No secret has a default
here.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from numi.common.service_auth import DASHBOARD_AUDIENCE

# Order in which a provider is auto-selected when the operator hasn't forced
# one via LLM_PROVIDER — first provider that has an API key configured wins.
LLM_PROVIDER_PREFERENCE: tuple[str, ...] = ("anthropic", "openai", "gemini", "deepseek")

MIN_SERVICE_JWT_SECRET_LENGTH = 32
MIN_DASHBOARD_PASSWORD_LENGTH = 12

# Addresses that mean "this machine only" (DASHBOARD_BIND_ADDRESS, and the
# dashboard's default allowed Host names).
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_SECRETS_DIR = Path("/run/secrets")

# Scheduled work (the daily digest, alert investigations) runs as a service
# account: the identity directory's entry whose `channel_accounts.service`
# is DAILY_REPORT_IDENTITY_ACCOUNT / ALERT_WEBHOOK_IDENTITY_ACCOUNT.
SERVICE_CHANNEL = "service"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        extra="ignore", secrets_dir=_SECRETS_DIR if _SECRETS_DIR.is_dir() else None
    )

    log_level: str = "INFO"

    # The stack's own control database and Redis (docker-compose.yml). Redis
    # holds the rate-limit counters and the Agent's chat conversations, so
    # both are shared by every replica and survive a restart.
    control_db_url: str = "postgresql+asyncpg://numi:numi@postgres:5432/numi_control"
    redis_url: str = "redis://redis:6379/0"

    # Where the Execution Service gets database logins: "file" (the
    # credentials file below, keyed by server id) or a secrets manager.
    secrets_provider: Literal[
        "file", "vault", "aws_secrets_manager", "azure_key_vault", "gcp_secret_manager"
    ] = "file"
    credentials_config_path: str = "./config/credentials.yaml"
    vault_addr: str = ""
    vault_token: str = ""
    aws_region: str = ""
    azure_key_vault_url: str = ""
    gcp_project_id: str = ""

    # Who may talk to Numi: "file" (the people listed in the identity file's
    # `directory`) or "oidc" (your identity provider's SCIM directory).
    identity_provider: Literal["file", "oidc"] = "file"
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""

    policy_config_path: str = "./config/policy.yaml"
    servers_config_path: str = "./config/servers.yaml"
    identity_config_path: str = "./config/identity.yaml"
    rate_limit_config_path: str = "./config/rate_limits.yaml"
    # How often the discovery crawler refreshes each server's catalog.
    discovery_refresh_minutes: int = 60
    discovery_max_objects_per_database: int = 5000
    # How many recent, concluded past investigations on the same server the
    # Agent recalls as background context before starting a new one. 0
    # disables recall entirely without touching any call site.
    investigation_memory_lookback: int = Field(default=3, ge=0)
    # A second LLM opinion on a draft Conclude before it's accepted — see
    # orchestrator._self_critique_conclude. A kill switch cheaper than a
    # redeploy if this misbehaves in production (rejects too aggressively,
    # or a provider's critique calls turn out unreliable).
    self_critique_enabled: bool = True
    # Durable, queryable storage for a handful of decision-quality signals
    # (see gateway.domain.decision_events for exactly which ones) — a kill
    # switch for the same reason as the two above: never worth blocking a
    # deploy over telemetry. Gateway-side, checked in the
    # POST /v1/decision-events route: off, the call is accepted and nothing
    # is stored.
    decision_event_logging_enabled: bool = True
    # Cross-server pattern correlation ("this same symptom happened on N
    # other servers recently") — see gateway.domain.investigation_memory
    # .correlate. Gateway-side kill switch (checked in the /correlate
    # route itself, the authoritative enforcement point, same posture as
    # other feature flags in this file) and a lookback window so "recently"
    # means something bounded, not an unbounded historical scan.
    cross_server_correlation_enabled: bool = True
    cross_server_correlation_lookback_days: int = Field(default=30, ge=0)
    # Crawl every registered server once at Gateway startup. Off by default:
    # the catalog also refreshes lazily on first use and via `/discover`, and
    # an eager crawl slows startup / adds load. Turn on for an always-warm
    # estate view.
    discovery_on_startup: bool = False

    # --- LLM providers (spec §34) -------------------------------------------
    # A provider becomes *selectable* the moment its API key is present. The
    # DBA can then pick a specific model per conversation via `/model`
    # (unless `llm_provider_lock` forces one).
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    gemini_api_key: str = ""
    deepseek_api_key: str = ""

    # "" / "auto" -> auto-pick the first configured provider (see
    #   LLM_PROVIDER_PREFERENCE).
    # "<name>"    -> force that provider AND disable per-conversation switching.
    llm_provider: str = ""
    # Default model for the resolved provider ("" -> the provider's own
    # default; see agent.llm.registry).
    llm_model: str = ""
    # Whether the `/model` command lets a DBA switch provider/model mid-chat.
    allow_user_model_selection: bool = True
    # Task-complexity tiering (see agent.llm.registry.LLMRegistry.tier_model
    # and orchestrator._llm_for): route cheap calls (extract_intent) to
    # llm_fast_model and hard calls (decide_next_action, critique) to
    # llm_strong_model, within whatever provider is already resolved for
    # the conversation — never overriding an explicit `/model` choice.
    # Both empty by default, so a zero-config deployment sees no behavior
    # change at all.
    llm_fast_model: str = ""
    llm_strong_model: str = ""

    # What signs the tokens the services use to call each other, one secret
    # per service called, held only by that service and its callers, so that
    # no other service can forge a call to it (the dashboard can't call the
    # Execution Service). docker-compose provides them as files
    # (scripts/generate_secrets.sh). service_jwt_secret stands in for any
    # that's unset, for a deployment without compose's secret files.
    gateway_token_secret: str = ""
    execution_token_secret: str = ""
    agent_token_secret: str = ""
    channels_token_secret: str = ""
    dashboard_token_secret: str = ""
    service_jwt_secret: str = ""
    service_jwt_issuer: str = "numi-internal"

    # The other services, by their docker-compose names.
    gateway_base_url: str = "http://gateway:8001"
    execution_base_url: str = "http://execution:8002"
    execution_service_token_audience: str = "numi-execution"
    agent_base_url: str = "http://agent:8000"
    channels_base_url: str = "http://channels:8003"

    # How often the Gateway seals new audit rows into the tamper-evident
    # hash chain (gateway.domain.audit_chain). 0 turns sealing off.
    audit_seal_interval_seconds: int = Field(default=5, ge=0)

    # The operational dashboard (numi.dashboard). Requests naming any other
    # Host are refused (DNS-rebinding guard). Published on 127.0.0.1 alone
    # by default; another address (docker-compose's port binding) publishes
    # it beyond this machine, which requires a username and password.
    dashboard_allowed_hosts: str = "localhost,127.0.0.1"
    dashboard_bind_address: str = "127.0.0.1"
    dashboard_username: str = ""
    dashboard_password: str = ""

    slack_signing_secret: str = ""
    slack_bot_token: str = ""
    # Slack Socket Mode (channels.slack.socket_mode): an app-level token
    # (xapp-..., scope connections:write). Set, Channels connects out to
    # Slack and needs no public URL; the webhooks keep working either way.
    slack_app_token: str = ""

    # --- Daily proactive digest (agent service only) ------------------------
    # The scheduled, multi-server morning report: runs the
    # `comprehensive_summary` playbook once per registered server and posts
    # ONE combined digest. See `agent.scheduled_report` and docs/ARCHITECTURE.md's
    # "Scheduled daily digest" section.
    #
    # Disabled by default, and disabled by exactly one switch: an empty
    # destination channel means no scheduler is constructed, no job is
    # registered, and no background task exists at all (never a scheduler
    # that wakes up daily only to discover it has nowhere to post). This is
    # deliberately the *channel*, not a separate `enable_...` boolean —
    # there is no coherent "enabled but with nowhere to send it" state, and
    # two switches would only ever be a way to get them out of sync.
    daily_report_slack_channel: str = ""
    # Hour of the day, UTC, the digest runs at (minute 0). Bounded here
    # rather than clamped at schedule time so a typo (`25`) fails the
    # process at startup, next to every other configuration mistake, instead
    # of silently running at a different hour than the operator intended.
    daily_report_hour_utc: int = Field(default=6, ge=0, le=23)
    # Comma-separated server ids/aliases to sweep. Empty (the default) means
    # every *active* registered server — a newly onboarded server is then
    # covered by the next morning's digest with no config change, which is
    # the behavior an estate-wide report should have. Set it only to
    # deliberately narrow the sweep.
    daily_report_servers: str = ""
    # The service account (see SERVICE_CHANNEL) every tool call in a
    # scheduled run is attributed to and authorized as. This is NOT a bypass
    # and carries no privilege of its own: the Gateway independently
    # re-resolves it through the same `IdentityProvider` and the same
    # authorization/policy pipeline as a live DBA's message (spec §62), so
    # the digest can only ever see what this account's own DBA role is
    # allowed to see, and every call it makes lands in the audit trail under
    # this account rather than anonymously. It must name a DBA account in
    # the identity directory; if it doesn't, every call is simply DENIED and
    # each server is reported as "could not be checked" in the digest —
    # never silently skipped.
    daily_report_identity_account: str = ""

    # --- Alert-triggered investigation (agent + channels services) ----------
    # An external monitoring system (Prometheus Alertmanager, Datadog, a
    # cloud provider's own alarms, ...) POSTs a threshold-breach alert to
    # Channels' `/webhooks/alerts`; Channels verifies it, then the Agent runs
    # one freeform, read-only investigation against the named server and
    # posts the result — the same architecture as the daily digest
    # (`agent.scheduled_report`), just triggered by an event instead of a
    # clock. See `agent.alert_trigger` and docs/ARCHITECTURE.md's
    # "Alert-triggered investigation" section.
    #
    # Disabled by default, and disabled by exactly one switch for the same
    # reason the digest has exactly one: an empty secret means
    # `channels.alerts.signature` has nothing safe to verify against, so the
    # webhook route refuses every request outright rather than ever falling
    # back to "unauthenticated is fine for now."
    alert_webhook_secret: str = ""
    # Where a finished investigation is posted. Independent of
    # `daily_report_slack_channel` on purpose — an alert is an event a team
    # may want routed to a different (e.g. incident-response) channel than
    # the morning digest.
    alert_webhook_slack_channel: str = ""
    # Same non-bypass guarantee as `daily_report_identity_account`: the
    # Gateway independently re-resolves this service account and authorizes
    # every call exactly as it would for a live DBA's message. It can be the
    # digest's account or a separate one, so the two features can be
    # audited independently.
    alert_webhook_identity_account: str = ""
    # Per-(server, metric) cooldown: a flapping metric that re-breaches its
    # threshold every few minutes would otherwise trigger a full LLM-driven
    # investigation — and a fresh channel post — on every single firing.
    # 0 disables the cooldown entirely (every alert always investigates).
    # Counted in Redis, like the Gateway's rate limits (see agent.alert_trigger).
    alert_webhook_cooldown_seconds: int = Field(default=900, ge=0)

    # --- Continuous monitoring and bounded autonomy (agent + gateway) -------
    # The Agent probes each listed server on a fixed interval with read-only
    # tools, runs deterministic detectors over the results, and opens,
    # deduplicates and closes incidents (see `agent.autonomy`). Off by
    # default, and off by exactly one switch, the same way the digest is:
    # an empty server list means no monitor job is ever registered.
    # Comma-separated server ids.
    monitor_servers: str = ""
    monitor_interval_seconds: int = Field(default=120, ge=15)
    # Per-server interval overrides, e.g. "kika-prod:300,other:600", for a
    # server that should be probed less often than the default (a small
    # connection pool, a metered link).
    monitor_slow_servers: str = ""
    # The one switch. True: watch every active server in servers.yaml,
    # except those marked `monitor: false` there. False: no monitoring at
    # all. Unset: as before, only the servers named in MONITOR_SERVERS
    # (plus any marked `monitor: true`).
    monitor_enabled: bool | None = None

    @field_validator("monitor_enabled", mode="before")
    @classmethod
    def _unset_when_empty(cls, value):
        # docker-compose passes an unset MONITOR_ENABLED as "", which means
        # "not set" here, not an invalid boolean that stops the Agent
        # starting.
        return None if isinstance(value, str) and not value.strip() else value
    # The monitor re-reads the server list from the Gateway this often, so
    # a server added, excluded or included again in servers.yaml is picked
    # up without restarting the Agent once the Gateway has its new config.
    monitor_refresh_seconds: int = Field(default=300, ge=30)
    # Where incident threads are posted. Empty falls back to the daily
    # digest's channel; both empty means incidents are still detected and
    # stored, just not posted anywhere.
    incident_slack_channel: str = ""
    # Resource limits for handling many incidents at once: how many are
    # worked on concurrently (most urgent first), and how many LLM
    # investigations per hour — beyond that, incidents are still acted on,
    # just without an AI diagnosis.
    monitor_max_concurrent_investigations: int = Field(default=2, ge=1, le=10)
    monitor_investigations_per_hour: int = Field(default=30, ge=0)
    # How long a user query may run before the monitor raises
    # LONG_RUNNING_QUERY. Teams differ (minutes for OLTP, longer for a
    # warehouse); an hour or more is always HIGH.
    monitor_long_query_seconds: int = Field(default=600, ge=60)
    # UTC hour of the daily maintenance review (stale statistics, fragmented
    # indexes) on each monitored server; also at startup when a server's
    # last review is over a day old.
    maintenance_review_hour_utc: int = Field(default=2, ge=0, le=23)
    # What Numi does with the review's findings. "propose": it suggests them
    # and a DBA schedules maintenance from chat (agent.maintenance_schedules).
    # "auto": it also runs them itself inside each server's maintenance
    # window, within config/autonomy.yaml (the behaviour before schedules).
    maintenance_mode: Literal["propose", "auto"] = "propose"
    # The timezone a maintenance schedule uses when the DBA doesn't name one
    # ("every night at 2am"). An IANA name, e.g. Europe/London.
    maintenance_schedule_timezone: str = "UTC"
    # The weekly operational review (agent.autonomy.review), posted to the
    # incident channel when the monitor runs. APScheduler day names.
    weekly_review_day: Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"] = "mon"
    weekly_review_hour_utc: int = Field(default=7, ge=0, le=23)
    # The Gateway's autonomy policy: the autonomous principal's role and the
    # per-environment, per-tool autonomy levels (see
    # `gateway.domain.autonomy`). Read by the Gateway only, never written by
    # any API. A missing file means the autonomous principal does not exist
    # and every "autonomous" tool call is refused.
    autonomy_config_path: str = "./config/autonomy.yaml"

    enable_readonly_sql_tool: bool = False

    # ---------------------------------------------------------------------- #

    def _llm_api_keys(self) -> dict[str, str]:
        return {
            "anthropic": self.anthropic_api_key,
            "openai": self.openai_api_key,
            "gemini": self.gemini_api_key,
            "deepseek": self.deepseek_api_key,
        }

    def configured_llm_providers(self) -> list[str]:
        """Providers that have an API key set, in preference order."""
        keys = self._llm_api_keys()
        return [p for p in LLM_PROVIDER_PREFERENCE if keys.get(p, "").strip()]

    def llm_selection_locked(self) -> bool:
        return bool(self.llm_provider) and self.llm_provider != "auto"

    def effective_default_llm(self) -> tuple[str, str]:
        """(provider, model) used when a conversation has no explicit choice;
        ("", "") when no provider has a key, which the Agent refuses to start
        with (`validate_startup`)."""
        if self.llm_selection_locked():
            return self.llm_provider, self.llm_model
        configured = self.configured_llm_providers()
        return (configured[0], self.llm_model) if configured else ("", "")

    def dashboard_published(self) -> bool:
        """Whether the dashboard's port is published beyond this machine."""
        return self.dashboard_bind_address.strip() not in _LOOPBACK_HOSTS

    def dashboard_login_required(self) -> bool:
        return bool(self.dashboard_username or self.dashboard_password)

    def service_token_secret(self, audience: str) -> str:
        """The secret of tokens for `audience` (see gateway_token_secret)."""
        own = {
            "numi-gateway": self.gateway_token_secret,
            self.execution_service_token_audience: self.execution_token_secret,
            "numi-agent": self.agent_token_secret,
            "numi-channels": self.channels_token_secret,
            DASHBOARD_AUDIENCE: self.dashboard_token_secret,
        }.get(audience)
        return own or self.service_jwt_secret

    def validate_startup(
        self,
        *,
        needs_llm: bool = False,
        dashboard: bool = False,
        token_audiences: tuple[str, ...] = ("numi-gateway",),
    ) -> None:
        """Refuse to start without what every request needs, rather than
        failing each request. Each service checks what it uses; the identity
        and secrets providers check their own configuration when built."""
        problems: list[str] = []
        for audience in token_audiences:
            if len(self.service_token_secret(audience)) < MIN_SERVICE_JWT_SECRET_LENGTH:
                problems.append(
                    f"The token secret for {audience} must be a random value of at least "
                    f"{MIN_SERVICE_JWT_SECRET_LENGTH} characters: run scripts/generate_secrets.sh "
                    "(without compose's secret files, set SERVICE_JWT_SECRET)."
                )
        if needs_llm:
            provider, _model = self.effective_default_llm()
            if not provider:
                problems.append(
                    "No AI provider is configured: set at least one of ANTHROPIC_API_KEY, "
                    "OPENAI_API_KEY, GEMINI_API_KEY or DEEPSEEK_API_KEY."
                )
            elif provider not in LLM_PROVIDER_PREFERENCE:
                problems.append(
                    f"LLM_PROVIDER={provider} is not one of: {', '.join(LLM_PROVIDER_PREFERENCE)}."
                )
            elif provider not in self.configured_llm_providers():
                problems.append(f"LLM_PROVIDER={provider} but {provider.upper()}_API_KEY is not set.")
        if self.slack_app_token and not self.slack_app_token.startswith("xapp-"):
            problems.append(
                "SLACK_APP_TOKEN must be the app-level token (xapp-...), not the bot token (xoxb-...)."
            )
        if dashboard:
            problems += self._dashboard_problems()
        if problems:
            raise RuntimeError("Numi cannot start:\n- " + "\n- ".join(problems))

    def _dashboard_problems(self) -> list[str]:
        problems = []
        if self.dashboard_login_required() and not (self.dashboard_username and self.dashboard_password):
            problems.append("Set both DASHBOARD_USERNAME and DASHBOARD_PASSWORD, or neither.")
        if self.dashboard_password and len(self.dashboard_password) < MIN_DASHBOARD_PASSWORD_LENGTH:
            problems.append(
                f"DASHBOARD_PASSWORD must be at least {MIN_DASHBOARD_PASSWORD_LENGTH} characters."
            )
        if self.dashboard_published():
            if not self.dashboard_login_required():
                problems.append(
                    f"DASHBOARD_BIND_ADDRESS={self.dashboard_bind_address} publishes the dashboard "
                    "beyond this machine: set DASHBOARD_USERNAME and DASHBOARD_PASSWORD."
                )
            hosts = {h.strip() for h in self.dashboard_allowed_hosts.split(",") if h.strip()}
            if hosts <= _LOOPBACK_HOSTS:
                problems.append(
                    "The dashboard is published beyond this machine, but DASHBOARD_ALLOWED_HOSTS "
                    "allows only localhost: add the server's IP address or name."
                )
        return problems


@lru_cache
def get_settings() -> Settings:
    return Settings()
