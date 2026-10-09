# Configuring Numi

Everything an operator can change lives in **two places**:

| Where | What goes there | Committed? |
|---|---|---|
| `.env` (repo root) | Switches, schedules, thresholds, channels, AI keys, secrets | **Never**: it holds secrets |
| `config/*.yaml` | Servers, who may do what, what Numi may do on its own, rate limits, identities, database logins | `servers.yaml`, `dev_credentials.yaml` and `local_identity.yaml` **never** (each starts from its `.example` file, and until it exists Numi uses the example); the rest are policy and are reviewed like code |

A third file, `docker-compose.yml`, decides **which `.env` settings each service receives**. That matters (see the warning below).

## How to apply a change

| You changed | Run (on the Docker host, from the repo folder) | Why |
|---|---|---|
| `.env` | `docker compose up -d <service>` (or the rollback-safe deploy) | A container keeps the settings it was created with. `docker compose restart` does **not** re-read `.env`. |
| `config/servers.yaml`, `policy.yaml`, `autonomy.yaml`, `rate_limits.yaml` | `docker compose restart gateway` | The Gateway reads these at start. The monitor then picks up server changes within `MONITOR_REFRESH_SECONDS`, with no Agent restart. |
| `config/identity.yaml`, `local_identity.yaml` | `docker compose restart gateway channels` | Both resolve who a user is. |
| `config/dev_credentials.yaml` | `docker compose restart execution` | Only the Execution Service holds database logins. |

The `<service>` for each `.env` setting is in the tables below.

> **Only the settings listed in `docker-compose.yml` reach the containers.** The
> containers have no `.env` of their own: compose passes each setting by name. A
> setting that isn't in a service's `environment:` list silently keeps its
> default, however it is set in `.env`. That is how a new switch once left the
> monitor off. Each table below says which service receives the setting. Settings
> marked **not wired** need a line in `docker-compose.yml` before `.env` can
> change them (see "Not settable from .env yet").

---

## Only if you need them (docker compose)

All optional; leave them out and Numi runs on any machine as is. See DEPLOYMENT.md, "Running on any Docker host".

| Setting | Default | What it does |
|---|---|---|
| `CHANNELS_BIND_ADDRESS` | `127.0.0.1` | `0.0.0.0` publishes Channels (port 8003, the webhooks) beyond this machine, e.g. behind a cloud load balancer. Every other port always stays on 127.0.0.1. |
| `DEV_CHAT_ENABLED` (channels) | `true` | Channels' `/dev/chat` routes, to try Numi without Slack. **Set `false` if Channels can be reached from other machines.** |
| `NUMI_DOCKER_HOST_IP` | the Docker host | What `host.docker.internal` points at. Only for databases one hop further out, e.g. on Windows while Docker runs inside WSL2. `WINDOWS_HOST_IP`, its old name, still works. |

## Monitoring and autonomy (service: `agent`)

| Setting | Default | What it does |
|---|---|---|
| `MONITOR_ENABLED` | unset | **The one switch.** `true`: watch every active server in `servers.yaml` except those marked `monitor: false`. `false`: no monitoring. Unset: only the servers in `MONITOR_SERVERS`. |
| `MONITOR_SERVERS` | empty | The older way: a comma-separated list of server ids to watch, used when `MONITOR_ENABLED` is unset. |
| `MONITOR_INTERVAL_SECONDS` | 120 | How often each server is probed (min 15). |
| `MONITOR_SLOW_SERVERS` | empty | Per-server intervals, e.g. `big-prod-db:300,remote-db:600`. Wins over the server's own `monitor_interval_seconds`. |
| `MONITOR_REFRESH_SECONDS` | 300 | How often the monitor re-reads the server list from the Gateway. |
| `MONITOR_LONG_QUERY_SECONDS` | 600 | A user query running longer than this raises a long-running-query incident (min 60). One hour or more is always HIGH. |
| `MONITOR_MAX_CONCURRENT_INVESTIGATIONS` | 2 | Incidents investigated at once, most urgent first. |
| `MONITOR_INVESTIGATIONS_PER_HOUR` | 30 | AI investigations per hour. Beyond this, incidents are still handled, just without an AI diagnosis. |
| `INCIDENT_SLACK_CHANNEL` | empty | Where incident threads are posted. Empty: the daily report's channel. Both empty: detected and stored, not posted. |
| `MAINTENANCE_REVIEW_HOUR_UTC` | 2 | Daily review for stale statistics and fragmented indexes (also once at Agent start). |
| `MAINTENANCE_MODE` | `propose` | `propose`: Numi suggests maintenance and DBAs schedule it from chat. `auto`: Numi also runs it itself inside each server's window (the behaviour before schedules). |
| `MAINTENANCE_SCHEDULE_TIMEZONE` | `UTC` | The timezone of a schedule when the DBA names none ("every night at 2am"). An IANA name, e.g. `Africa/Lagos`, `Europe/London`. |
| `WEEKLY_REVIEW_DAY` / `WEEKLY_REVIEW_HOUR_UTC` | `mon` / 7 | The weekly operational review post (`mon`..`sun`). |

Per server, in `config/servers.yaml`:

| Key | What it does |
|---|---|
| `monitor: false` | Never watch this server (an example entry, a retired or switched-off server). Wins over everything. |
| `monitor: true` | Watch it even when `MONITOR_ENABLED` is unset. Not needed when the switch is `true`. |
| `monitor_interval_seconds: 300` | Its own probe interval. |
| `monitor_exclude_databases: [Archive]` | Leave these databases out of maintenance reviews and size tracking (e.g. offline on purpose). |
| `maintenance_window` | When maintenance may run. Production schedules must run inside it; development schedules outside it run with a warning; in `auto` mode it is when Numi runs maintenance itself. With no window, maintenance is unrestricted: set one on every server with real users. |
| `criticality`, `classification` | Feed incident priority (P1–P4). |
| `related_servers: [other-id]` | Incidents on related servers are grouped. |
| `capacity_limit_gb` | Projected growth past it raises a capacity incident. |
| `status` | Only `active` servers are watched. |

**What Numi may do on its own** is set in `config/autonomy.yaml` (Gateway; restart `gateway`):
- `enabled: false` is the kill switch: Numi only recommends.
- `levels` set, per environment and tool, 0–3: never / recommend / needs approval / may act alone.
- `server_overrides` can only lower a level.
- `preconditions.kill_session` sets when an idle blocking session may be ended: `min_blocked_seconds` (60), which states count as idle, and whether timer waits count as idle (development only by default).
- `limits` caps unattended actions: `max_actions_per_server_per_hour` (3); the breaker opens after `breaker_failure_threshold` (2) failed or unverified actions, for `breaker_open_minutes` (60).

**Fixed in code today** (`agent/autonomy/detectors.py`, `Thresholds`):

| Rule | Value |
|---|---|
| Blocking chain | sessions blocked for 60 s or more |
| Connection saturation | 85% of max connections, on 2 probes in a row |
| Connection spike | 3σ above baseline, at least 20 connections, baseline of 30 or more samples |
| Unreachable | 2 failed probes |
| Replication lag | 256 MB |
| Stale backup | older than 26 h |
| CPU pressure (SQL Server) | host CPU at or above 90% on 3 probes |
| Memory pressure (SQL Server) | memory grants pending on 2 probes |

Changing these needs a code change.

---

## Daily report, the scheduled digest (service: `agent`)

| Setting | Default | What it does |
|---|---|---|
| `DAILY_REPORT_SLACK_CHANNEL` | empty | **The switch:** empty means no daily report. A Slack channel id turns it on. |
| `DAILY_REPORT_HOUR_UTC` | 6 | Hour (UTC) it runs, at minute 0. |
| `DAILY_REPORT_SERVERS` | empty | Comma-separated servers to cover. Empty: every active server not marked `monitor: false`, so new servers are included automatically. |
| `DAILY_REPORT_IDENTITY_CHANNEL` / `_ACCOUNT` | `dev` / empty | The identity the report runs as. It is checked and limited like any DBA, with no extra privilege. It must exist in the identity directory on that channel, or every check is refused. Its role must be allowed on every server the report covers (servers' `allowed_roles`): a dedicated DBA_L2 account in `config/local_identity.yaml` is a good choice. |

## Alert webhook: investigations triggered by external monitoring (services: `channels`, `agent`)

| Setting | Service | Default | What it does |
|---|---|---|---|
| `ALERT_WEBHOOK_SECRET` | channels | empty | Shared secret callers must sign with. Empty refuses every alert. |
| `ALERT_WEBHOOK_SLACK_CHANNEL` | agent | empty | Where results are posted. Empty: off. |
| `ALERT_WEBHOOK_IDENTITY_CHANNEL` / `_ACCOUNT` | agent | `dev` / empty | Identity the investigation runs as (same checks as a DBA). |
| `ALERT_WEBHOOK_COOLDOWN_SECONDS` | agent | 900 | One investigation per server and metric per window. 0: no cooldown. |

## Chat channels (service: `channels`)

| Setting | What it does |
|---|---|
| `SLACK_BOT_TOKEN`, `SLACK_SIGNING_SECRET` | Slack app credentials. Posting needs the token. Receiving messages and button clicks also needs Slack to reach port 8003 over HTTPS: a tunnel such as ngrok, or a reverse proxy on the machine (DEPLOYMENT.md). |
| `TEAMS_APP_ID`, `TEAMS_APP_PASSWORD` | Microsoft Teams bot credentials. |

## AI providers (services: all)

| Setting | Default | What it does |
|---|---|---|
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `DEEPSEEK_API_KEY` | empty | A provider becomes available once its key is set. The others are automatic fallbacks during an outage. |
| `LLM_PROVIDER` | empty (auto) | Empty or `auto`: first configured provider. A name forces that provider and turns off per-chat switching. `mock`: offline planner, no AI. |
| `LLM_MODEL` | empty | Default model for that provider. Empty: the provider's own default. |
| `LLM_FAST_MODEL`, `LLM_STRONG_MODEL` | empty | Cheaper model for simple steps, stronger one for hard decisions. |

## State and storage (services: all, unless noted)

| Setting | Default | What it does |
|---|---|---|
| `CONTROL_DB_URL` | the bundled Postgres | Numi's own database: audit trail, incidents, approvals, catalog. **Set directly in `docker-compose.yml`, not from `.env`**: change it there to use your own Postgres. |
| `REDIS_URL` | the bundled Redis | Shared counters and chat state. Also set directly in `docker-compose.yml`. |
| `RATE_LIMIT_BACKEND` | `memory` | `memory`: counters in one Gateway. `redis`: shared, required with more than one Gateway. |
| `CONTEXT_BACKEND` (agent) | `redis` | `redis`: chats and pending approval cards survive an Agent restart. `memory`: a restart starts them fresh. |
| `DECISION_EVENT_LOGGING_ENABLED` (gateway) | `true` | Stores decision-quality signals (a conclusion rejected on review, an AI provider fallback) for `GET /v1/decision-events/summary`. `false`: the Agent's calls are still accepted, nothing is stored. |

## Security and identity

| Setting / file | What it does |
|---|---|
| `SERVICE_JWT_SECRET` (all) | Signs the tokens services use with each other. **Change it from the default**, and keep it the same on every service. |
| `IDENTITY_PROVIDER` (all) | `mock` (users from `config/identity.yaml`) or `oidc`. |
| `config/identity.yaml` | Roles (DBA_L1, DBA_L2, DBA_L3, DBA_MANAGER), group mapping, and the mock directory of users. |
| `config/local_identity.yaml` | Real people's chat accounts mapped to identities. Never committed. |
| `config/policy.yaml` | Which role may run which tool in each environment (ALLOW / REQUIRE_APPROVAL / DENY), plus where a change ticket or two approvers are required. |
| `config/rate_limits.yaml` | How many read, write and critical calls a user or conversation may make per window. |
| `config/dev_credentials.yaml` | The login Numi uses on each server. Use a least-privilege login. Never committed. |

## The dashboard

It runs on `http://localhost:8004`, local only, with no login. On a remote machine, open it through an SSH tunnel: `ssh -L 8004:localhost:8004 <machine>`, then `http://localhost:8004`.

Its **Jobs** page lists every scheduled job Numi runs (daily report, weekly review, maintenance review, monitor probes, ...) with its schedule as configured above, whether it is on, how to switch it on, and how its runs went.

Its **Investigations** page shows the working behind every chat answer: every check Numi ran and how it went, the draft conclusions it rejected and why, and the final conclusion. Chat itself shows only the result.

---

## Not settable from .env yet

These exist in `src/numi/common/config.py`, but `docker-compose.yml` doesn't pass them, so in Docker they keep their defaults. To change one, add a line like `SETTING: "${SETTING:-<default>}"` to the right service's `environment:` in `docker-compose.yml`, set it in `.env`, then run `docker compose up -d <service>`.

| Setting | Default | Service | What it does |
|---|---|---|---|
| `LOG_LEVEL` | `INFO` | all | Log detail. |
| `DISCOVERY_REFRESH_MINUTES` | 60 | gateway | How old a server's catalog may get before it is re-crawled in the background. |
| `DISCOVERY_ON_STARTUP` | false | gateway | Crawl every server when the Gateway starts. |
| `DISCOVERY_MAX_OBJECTS_PER_DATABASE` | 5000 | gateway | Cap on objects read per database during discovery. |
| `INVESTIGATION_MEMORY_LOOKBACK` | 3 | agent | Past investigations on the same server recalled as context. 0: none. |
| `SELF_CRITIQUE_ENABLED` | true | agent | A second AI opinion before a conclusion is accepted. |
| `ALLOW_USER_MODEL_SELECTION` | true | agent | Whether `/model` may switch AI provider or model mid-chat. |
| `CROSS_SERVER_CORRELATION_ENABLED` / `_LOOKBACK_DAYS` | true / 30 | gateway | "Seen on other servers recently" context. |
| `AUDIT_SEAL_INTERVAL_SECONDS` | 5 | gateway | How often new audit rows are sealed into the tamper-evident chain. 0: off. |
| `DASHBOARD_ALLOWED_HOSTS` | `localhost,127.0.0.1` | dashboard | Host names the dashboard accepts. |
| `OIDC_*`, `SECRETS_PROVIDER` backends (`VAULT_*`, `AWS_REGION`, `AZURE_KEY_VAULT_URL`, `GCP_PROJECT_ID`) | empty | gateway, execution | Real identity and secret-store integrations. |
| `ENABLE_*_TOOL` (read-only SQL, execute SQL, restore, create/drop database, truncate, bulk delete) | false | gateway | Dangerous tools, off by design. Turning one on is meant to be a deliberate edit to `docker-compose.yml`, not a `.env` change. |

The service addresses and ports (`*_BASE_URL`, `*_PORT`) are internal wiring in `docker-compose.yml`. Leave them alone.

---

## Worked examples

**Raise the long-query threshold to 15 minutes:** set `MONITOR_LONG_QUERY_SECONDS=900` in `.env`, then run `docker compose up -d agent`.

**Send the daily report at 07:00 Lagos time (UTC+1):** set `DAILY_REPORT_HOUR_UTC=6` in `.env`, then run `docker compose up -d agent`. It runs on the hour, at minute 0.

**Stop watching a server:** add `monitor: false` to it in `config/servers.yaml`, then run `docker compose restart gateway`. The monitor drops it within 5 minutes.

**Let Numi end idle blocking sessions in UAT too:** in `config/autonomy.yaml`, under `levels:` → `uat:`, set `database.kill_session: 3`. Get it reviewed like any policy change, then run `docker compose restart gateway`.

**Stop all unattended actions now:** set `enabled: false` in `config/autonomy.yaml`, then run `docker compose restart gateway`. Numi then only recommends.

See also: [OPERATIONS.md](OPERATIONS.md) (running and troubleshooting) and [POLICY_MODEL.md](POLICY_MODEL.md) (roles, approvals and autonomy levels in depth).
