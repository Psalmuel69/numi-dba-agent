# Configuring Numi

Everything an operator can change lives in **two places**:

| Where | What goes there | Committed? |
|---|---|---|
| `.env` (repo root) | Switches, schedules, thresholds, channels, AI keys, secrets | **Never**: it holds secrets |
| `config/*.yaml` | Servers, who may do what, what Numi may do on its own, rate limits, identities, database logins | `servers.yaml`, `identity.yaml` and `credentials.yaml` **never** (each starts from its `.example` file; a service whose file is missing refuses to start and names the example to copy); the rest are policy and are reviewed like code |

A third file, `docker-compose.yml`, decides **which `.env` settings each service receives**. That matters (see the warning below).

## How to apply a change

| You changed | Run (on the Docker host, from the repo folder) | Why |
|---|---|---|
| `.env` | `docker compose up -d <service>` (or the rollback-safe deploy) | A container keeps the settings it was created with. `docker compose restart` does **not** re-read `.env`. |
| `config/servers.yaml`, `policy.yaml`, `autonomy.yaml`, `rate_limits.yaml` | `docker compose restart gateway` | The Gateway reads these at start. The monitor then picks up server changes within `MONITOR_REFRESH_SECONDS`, with no Agent restart. |
| `config/identity.yaml` | `docker compose restart gateway channels` | Both resolve who a user is. |
| `secrets/credentials/credentials.yaml` | `docker compose restart execution` | Only the Execution Service holds database logins. |

The `<service>` for each `.env` setting is in the tables below.

> **Only the settings listed in `docker-compose.yml` reach the containers.** The
> containers have no `.env` of their own: compose passes each setting by name. A
> setting that isn't in a service's `environment:` list silently keeps its
> default, however it is set in `.env`. That is how a new switch once left the
> monitor off. Each table below says which service receives the setting; the
> few that no service receives are under "Fixed defaults".

---

## Only if you need them (docker compose)

All optional; leave them out and Numi runs on any machine as is. See DEPLOYMENT.md, "Running on any Docker host".

| Setting | Default | What it does |
|---|---|---|
| `CHANNELS_BIND_ADDRESS` | `127.0.0.1` | `0.0.0.0` publishes Channels (port 8003, the webhooks) beyond this machine, e.g. behind a cloud load balancer. |
| `DASHBOARD_BIND_ADDRESS` (dashboard) | `127.0.0.1` | `0.0.0.0` publishes the dashboard (port 8004) at the server's IP too. It then requires `DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD` (see "The dashboard" below). Every other port always stays on 127.0.0.1. |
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
| `DAILY_REPORT_IDENTITY_ACCOUNT` | empty | The service account the report runs as: the `channel_accounts.service` value of an entry in the identity directory. It is checked and limited like any DBA, with no extra privilege, and if no entry has it, every check is refused. Its role must be allowed on every server the report covers (servers' `allowed_roles`): a dedicated DBA_L2 entry in `config/identity.yaml` is a good choice (the example file has one). |

## Alert webhook: investigations triggered by external monitoring (services: `channels`, `agent`)

| Setting | Service | Default | What it does |
|---|---|---|---|
| `ALERT_WEBHOOK_SECRET` | channels | empty | Shared secret callers must sign with. Empty refuses every alert. |
| `ALERT_WEBHOOK_SLACK_CHANNEL` | agent | empty | Where results are posted. Empty: off. |
| `ALERT_WEBHOOK_IDENTITY_ACCOUNT` | agent | empty | The service account the investigation runs as, like `DAILY_REPORT_IDENTITY_ACCOUNT` (same checks as a DBA). It may be the same account. |
| `ALERT_WEBHOOK_COOLDOWN_SECONDS` | agent | 900 | One investigation per server and metric per window. 0: no cooldown. |

## Chat (service: `channels`)

| Setting | What it does |
|---|---|
| `SLACK_BOT_TOKEN` | The bot token (`xoxb-...`) Numi posts with. |
| `SLACK_APP_TOKEN` | Socket Mode: an app-level token (`xapp-...`, scope `connections:write`). Set, Channels connects out to Slack and receives messages and button clicks over that connection, so Slack needs no public URL (DEPLOYMENT.md, "Connecting Slack"). |
| `SLACK_SIGNING_SECRET` | Webhooks instead: Slack calls port 8003 over HTTPS (a tunnel such as ngrok, or a reverse proxy), and every call is checked against this secret. |

## AI providers (service: `agent`)

| Setting | Default | What it does |
|---|---|---|
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `DEEPSEEK_API_KEY` | empty | **At least one is required**: the Agent refuses to start without. A provider becomes available once its key is set; the others are automatic fallbacks during an outage. |
| `LLM_PROVIDER` | empty (auto) | Empty or `auto`: first configured provider. A name forces that provider and turns off per-chat switching. |
| `LLM_MODEL` | empty | Default model for that provider. Empty: the provider's own default. |
| `LLM_FAST_MODEL`, `LLM_STRONG_MODEL` | empty | Cheaper model for simple steps, stronger one for hard decisions. |
| `ALLOW_USER_MODEL_SELECTION` | `true` | Whether `/model` may switch AI provider or model mid-chat. |

## State and storage

Numi's own database (audit trail, incidents, approvals, catalog) is the bundled Postgres, and its rate-limit counters and chat conversations live in the bundled Redis, so they are shared by every replica and a pending approval card survives an Agent restart. To use your own instead, see "Fixed defaults".

| Setting | Service | Default | What it does |
|---|---|---|---|
| `DECISION_EVENT_LOGGING_ENABLED` | gateway | `true` | Stores decision-quality signals (a conclusion rejected on review, an AI provider fallback) for `GET /v1/decision-events/summary`. `false`: the Agent's calls are still accepted, nothing is stored. |
| `DISCOVERY_REFRESH_MINUTES` | gateway | 60 | How old a server's catalog may get before it is re-crawled in the background. |
| `DISCOVERY_MAX_OBJECTS_PER_DATABASE` | gateway | 5000 | Cap on objects read per database during discovery. |
| `DISCOVERY_ON_STARTUP` | gateway | `false` | Crawl every server when the Gateway starts. |

## Security and identity

| Setting / file | What it does |
|---|---|
| `secrets/*_token_secret` | **Required.** Sign the tokens services use with each other, one per service called, each mounted only where it's needed. From `scripts/generate_secrets.sh`. Each service refuses to start with one shorter than 32 characters. |
| `SERVICE_JWT_SECRET` | Stands in for any token secret that's unset, for a deployment that doesn't use compose's secret files. |
| `IDENTITY_PROVIDER` (gateway, channels) | `file` (the default: the people in `config/identity.yaml`'s `directory`) or `oidc` (your identity provider's SCIM directory, with `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`). |
| `SECRETS_PROVIDER` (execution) | `file` (the default: `secrets/credentials/credentials.yaml`), or `vault`, `aws_secrets_manager`, `azure_key_vault`, `gcp_secret_manager` with their settings (`VAULT_ADDR`, `VAULT_TOKEN`, `AWS_REGION`, `AZURE_KEY_VAULT_URL`, `GCP_PROJECT_ID`). See SECURITY.md. |
| `config/identity.yaml` | Roles (DBA_L1, DBA_L2, DBA_L3, DBA_MANAGER) and their group mapping; with `file`, the directory of people (their Slack member ids) and of service accounts for scheduled work. Never committed. |
| `config/policy.yaml` | Which role may run which tool in each environment (ALLOW / REQUIRE_APPROVAL / DENY), plus where a change ticket or two approvers are required. |
| `config/rate_limits.yaml` | How many read, write and critical calls a user or conversation may make per window. |
| `secrets/credentials/credentials.yaml` | With `SECRETS_PROVIDER=file`, the login Numi uses on each server. Use a least-privilege login. Never committed. |
| TLS to your databases (per server: `options: { tls: ... }` in `secrets/credentials/credentials.yaml`) | `verify` (the default: certificate and host name verified against the public CAs), `encrypt` (no verifying: a self-signed certificate or private CA such as AWS RDS, Cloud SQL or Aiven) or `off` (a local server, the Cloud SQL Auth Proxy). The same on every engine; a server that doesn't meet its setting refuses to connect.
| `ENABLE_READONLY_SQL_TOOL` (gateway) | `false`. The validated, single-statement read-only SQL tool; it also needs rules in `config/policy.yaml`. |

## The dashboard

By default it runs on `http://localhost:8004` only, with no login.

**From your own machine, through SSH** (the simplest; nothing to open on the
server, no login, and the traffic is encrypted): leave the settings below at
their defaults, then on your machine run

    ssh -N -L 8004:127.0.0.1:8004 <user>@<server>

and open `http://localhost:8004` while it runs. `-N` holds the tunnel
without opening a shell; Ctrl+C closes it. Use `127.0.0.1`, not `localhost`,
as the target: on some servers `localhost` means IPv6 first, and the
dashboard listens on IPv4. If port 8004 is taken on your machine, pick
another local one (`-L 9004:127.0.0.1:8004`, then `http://localhost:9004`).
For a key (as on most cloud VMs), add `-i <key file>`; to keep an idle
tunnel open, add `-o ServerAliveInterval=60`.

**Or published, at `http://<server-ip>:8004`** (service: `dashboard`):

| Setting | Default | What it does |
|---|---|---|
| `DASHBOARD_BIND_ADDRESS` | `127.0.0.1` | `0.0.0.0` publishes it on every address of the server. |
| `DASHBOARD_ALLOWED_HOSTS` | `localhost,127.0.0.1` | The names it answers to (a DNS-rebinding guard). Add the server's IP or name, e.g. `localhost,127.0.0.1,192.0.2.10`. |
| `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD` | empty | The login the browser asks for. Required when published (12+ characters for the password); once set, every page needs it, on `localhost` too. |

It refuses to start when published without a login or without the server's address in `DASHBOARD_ALLOWED_HOSTS` (`docker compose logs dashboard` says which). Apply with `docker compose up -d dashboard`. Over plain HTTP the password isn't encrypted on the network: over the internet, put HTTPS in front (DEPLOYMENT.md). On a cloud VM, use `0.0.0.0`, not the public IP: the provider forwards the public IP to the VM, which doesn't hold it, so Docker can't bind to it ("cannot assign requested address").

Its **Jobs** page lists every scheduled job Numi runs (daily report, weekly review, maintenance review, monitor probes, ...) with its schedule as configured above, whether it is on, how to switch it on, and how its runs went.

Its **Investigations** page shows the working behind every chat answer: every check Numi ran and how it went, the draft conclusions it rejected and why, and the final conclusion. Chat itself shows only the result.

---

## Fixed defaults

These exist in `src/numi/common/config.py`, but `docker-compose.yml` doesn't pass them, so in Docker they keep their defaults. To change one, add a line like `SETTING: "${SETTING:-<default>}"` to the right service's `environment:` in `docker-compose.yml`, set it in `.env`, then run `docker compose up -d <service>`.

| Setting | Default | Service | What it does |
|---|---|---|---|
| `CONTROL_DB_URL` | the bundled Postgres | all but dashboard, plus `migrate` | Numi's own database. |
| `REDIS_URL` | the bundled Redis | gateway, agent | Rate-limit counters and chat conversations. |
| `INVESTIGATION_MEMORY_LOOKBACK` | 3 | agent | Past investigations on the same server recalled as context. 0: none. |
| `SELF_CRITIQUE_ENABLED` | true | agent | A second AI opinion before a conclusion is accepted. |
| `CROSS_SERVER_CORRELATION_ENABLED` / `_LOOKBACK_DAYS` | true / 30 | gateway | "Seen on other servers recently" context. |
| `AUDIT_SEAL_INTERVAL_SECONDS` | 5 | gateway | How often new audit rows are sealed into the tamper-evident chain. 0: off. |

The services' addresses (`*_BASE_URL`) are their docker-compose names, set in the code. Leave them alone.

---

## Worked examples

**Raise the long-query threshold to 15 minutes:** set `MONITOR_LONG_QUERY_SECONDS=900` in `.env`, then run `docker compose up -d agent`.

**Send the daily report at 07:00 Lagos time (UTC+1):** set `DAILY_REPORT_HOUR_UTC=6` in `.env`, then run `docker compose up -d agent`. It runs on the hour, at minute 0.

**Stop watching a server:** add `monitor: false` to it in `config/servers.yaml`, then run `docker compose restart gateway`. The monitor drops it within 5 minutes.

**Let Numi end idle blocking sessions in UAT too:** in `config/autonomy.yaml`, under `levels:` → `uat:`, set `database.kill_session: 3`. Get it reviewed like any policy change, then run `docker compose restart gateway`.

**Stop all unattended actions now:** set `enabled: false` in `config/autonomy.yaml`, then run `docker compose restart gateway`. Numi then only recommends.

See also: [OPERATIONS.md](OPERATIONS.md) (running and troubleshooting) and [POLICY_MODEL.md](POLICY_MODEL.md) (roles, approvals and autonomy levels in depth).
