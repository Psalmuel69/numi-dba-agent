# Deployment

Numi runs with Docker, or [directly on Linux](#running-on-linux-without-docker).
Both are the production way: whether a
deployment is your test or your production one is only a matter of which
databases you list and how you label them (`environment:` in
`config/servers.yaml`), which people you let in, and which Slack channels
it posts to.

## Running on any Docker host

Numi is one `docker compose` project. It runs the same on any machine with
Docker (Docker Engine 20.10+ with Compose v2.20+): a VM on any cloud, a
physical server, Docker Desktop, or WSL2, x86-64 or ARM64.

```bash
git clone <this repo> numi && cd numi
cp .env.example .env                                         # see below
cp config/servers.example.yaml config/servers.yaml           # your servers
cp config/identity.example.yaml config/identity.yaml         # who may use Numi
scripts/generate_secrets.sh                                  # the stack's own secrets, in secrets/
cp config/credentials.example.yaml secrets/credentials/credentials.yaml   # the servers' logins
chmod 600 .env secrets/credentials/credentials.yaml
sudo chown 10001 secrets/credentials/credentials.yaml
docker compose up -d
```

In `.env`, two things are required: at least one AI provider key, and
Slack's `SLACK_BOT_TOKEN` plus either `SLACK_APP_TOKEN` (Socket Mode, no
public URL needed) or `SLACK_SIGNING_SECRET` (webhooks) — see "Connecting
Slack" below. Then fill in:

- `config/servers.yaml`: each server you want Numi to look after, with its
  `environment` (development, uat or production — what policy, approvals
  and autonomy key on).
- `config/identity.yaml`: under `directory`, each person who may use Numi,
  with their Slack member id and their groups (which give their DBA role).
  Scheduled reports run as a service account listed there too
  (`DAILY_REPORT_IDENTITY_ACCOUNT`). Or use your identity provider instead
  (see [Identity provider](#identity-provider)).
- `secrets/credentials/credentials.yaml`: a least-privilege login for each server
  (scripts in [Logins for the databases Numi watches](#logins-for-the-databases-numi-watches)). Or
  use a secrets manager instead (see [Secrets manager](#secrets-manager)).

None of these files is ever committed or copied into the image. A service
missing one of them, or a required setting, refuses to start and says
which (`docker compose logs <service>`).

Database migrations run on their own, and the services restart themselves
after a crash or a reboot (on Linux, make sure Docker starts at boot:
`sudo systemctl enable docker`). To upgrade: `git pull && docker compose up
-d --build`. After editing a config file: `docker compose restart gateway
execution channels` (the Gateway reads servers.yaml and identity.yaml, the
Execution Service the credentials, Channels identity.yaml).

**Nothing is reachable from other machines.** Every port is published on
127.0.0.1 only (on a cloud VM, Docker's published ports would otherwise
bypass its firewall), and the control database and Redis are not published
at all. Two things may need a way in:

- **Slack**, unless you use Socket Mode (below), must reach Channels (port
  8003) over HTTPS: a tunnel such as ngrok or cloudflared, or a reverse
  proxy on the machine that forwards only `/webhooks/*`. With
  [Caddy](https://caddyserver.com), which gets the certificate itself,
  `/etc/caddy/Caddyfile` is:

  ```
  numi.example.com {
      handle /webhooks/* {
          reverse_proxy 127.0.0.1:8003
      }
      respond 404
  }
  ```

  Then point Slack's Event Subscriptions at
  `https://numi.example.com/webhooks/slack` and Interactivity at
  `.../webhooks/slack/interactive`.
- **The dashboard** (port 8004): through an SSH tunnel from your laptop,
  with the default settings and nothing to open:
  `ssh -N -L 8004:127.0.0.1:8004 <user>@<server>`, then
  `http://localhost:8004` (CONFIGURATION.md's "The dashboard"). Or publish
  it at `http://<server-ip>:8004` behind a username and password
  (`DASHBOARD_BIND_ADDRESS`), behind HTTPS over the internet like Channels.

**Databases:** give each server in `config/servers.yaml` a host name or IP
the machine can reach, and allow the machine in the database's firewall.

### Connecting Slack

Numi posts with the bot token (`SLACK_BOT_TOKEN`, `xoxb-...`). Messages and
button clicks reach it one of two ways:

- **Socket Mode** (no domain, tunnel or open port): Channels opens a
  connection to Slack and receives them on it. In your Slack app
  ([api.slack.com/apps](https://api.slack.com/apps)): **Socket Mode** →
  enable it, and create the app-level token it offers with the
  `connections:write` scope; put that `xapp-...` token in `SLACK_APP_TOKEN`.
  Keep **Event Subscriptions** on with the same bot events, and
  **Interactivity** on (neither needs a URL in this mode). Then
  `docker compose up -d channels`; `docker compose logs channels` shows
  `slack_socket_connected`. The machine only needs outbound HTTPS to Slack.
- **Webhooks**: Slack calls `https://<your-domain>/webhooks/slack` (Event
  Subscriptions) and `.../webhooks/slack/interactive` (Interactivity) as
  above, signed with `SLACK_SIGNING_SECRET`.

The alert webhook (`/webhooks/alerts`) is called by your monitoring system,
not Slack, so it still needs a way in if you use it.
`host.docker.internal` means the machine running Docker.

## Running on Linux without Docker

Ubuntu 24.04 or later (Python 3.12+ and systemd). Fill in the same files as
with Docker, then run the installer:

```bash
git clone <this repo> /opt/numi && cd /opt/numi
cp .env.example .env
cp config/servers.example.yaml config/servers.yaml
cp config/identity.example.yaml config/identity.yaml
mkdir -p secrets/credentials
cp config/credentials.example.yaml secrets/credentials/credentials.yaml
# fill in those four, then:
sudo deploy/systemd/install.sh
sudo systemctl enable --now numi.target
```

Don't clone it under `/home`: the services can't read there. For a database
on the same machine, use `127.0.0.1` rather than `host.docker.internal`.
For SQL Server, also install Microsoft's
[ODBC Driver 18](https://learn.microsoft.com/sql/connect/odbc/linux-mac/installing-the-microsoft-odbc-driver-for-sql-server).

- **Status and logs:** `systemctl status 'numi@*'`, `journalctl -u numi@agent -f`
- **After changing `.env` or `secrets/`, or to upgrade (`git pull`):**
  `sudo deploy/systemd/install.sh && sudo systemctl restart numi-migrate numi.target`
- **After changing `config/`:** `sudo systemctl restart numi.target`
- **Stop:** `sudo systemctl stop numi.target`

Ports (instead of the 8000s used with Docker, elsewhere in these docs): Agent
21700, Gateway 21701, Execution 21702, Channels 21703, dashboard 21704. All
on 127.0.0.1; to change them, edit `PORTS` in `deploy/systemd/write_env.py`.

Each service runs as its own user and gets only its own settings. Unlike with
Docker, the services share the machine's network, so any of them can reach
the others' ports; the signed tokens and passwords still apply.

### On a shared server, without root

For a trial on a server where you can't install or change anything, or whose
Ubuntu is older than 24.04. Numi keeps its own Python, PostgreSQL and Redis in
`.numi/` inside its folder, and everything listens on 127.0.0.1 only. The server
needs `git`, `curl` and outbound HTTPS, also to `conda.anaconda.org`.

Clone it into a folder you own, fill in the same four files, then, without `sudo`:

```bash
deploy/user/numi.sh setup
deploy/user/numi.sh start
```

- **Status and logs:** `deploy/user/numi.sh status`, `... logs agent`
- **After changing `.env` or `config/`:** `... stop`, then `... start`
- **To upgrade:** `... stop`, `git pull`, `... setup`, `... start`
- **To remove it:** `... stop`, then delete the folder

It uses ports 21700-21704, 21720 and 21721. It keeps running after you sign
out and restarts a service that crashes, but doesn't start again after a reboot.
There are no automatic backups. The dashboard starts only if
`DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD` are set, because anyone signed in
to the server could open it. Anyone with `sudo` there can read Numi's passwords
and tokens, so use it for a trial, not for production.

## Network topology (spec §30)

```
Internet
   │
   ▼
Slack  (public, managed by Slack)
   │
   ▼
Ingress (TLS-terminating proxy or load balancer)
   │
   ▼
Channels  ──▶  Agent
                 │
                 ▼
              Gateway
                 │
                 ▼
           Execution Service
                 │
                 ▼
      Private Database Network  (no public route)
```

- **Only** the Execution Service has a network route into the private
  database network/subnet. The Agent and Channels services should not even
  have security-group/firewall rules permitting egress to database ports.
- The Gateway does not need — and should not be granted — network access to
  databases either; it only talks to the Execution Service over HTTP.
- Put the Gateway and Execution Service behind internal-only load
  balancers/service mesh; only Channels needs any internet-facing surface,
  and only for the webhook paths.

## Service-to-service auth

The services sign their calls to each other with HMAC secrets, one per
service called: `secrets/<service>_token_secret`, mounted only into that
service and its callers. So the Dashboard, say, can sign calls to its own
Gateway routes and nothing else. Every service refuses a secret shorter than
32 characters. `SERVICE_JWT_SECRET` stands in for any that's unset, for a
deployment that doesn't use compose's secret files. For a stronger posture, replace
`common/service_auth.py`'s implementation with mTLS (e.g., via a service
mesh) or OIDC client-credentials between services — every call site already
goes through this one module, so the blast radius of that change is
contained.

## Identity provider

`IDENTITY_PROVIDER=file` (the default) lets in exactly the people listed
under `directory` in `config/identity.yaml`, by the Slack member id Slack's
signed webhook carries.

`IDENTITY_PROVIDER=oidc` looks people up in your identity provider instead:
set `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, plus the `oidc:`
section of `config/identity.yaml` (SCIM `directory_endpoint`, and the
per-channel directory attribute that holds each channel's account id).
It needs a directory that answers SCIM 2.0 user queries
(`GET /Users?filter=...`), reached with a client-credentials token from
`OIDC_ISSUER`'s discovery document. Microsoft Entra ID publishes such an
API; Okta and Google Workspace don't (they only push users out to apps over
SCIM), so they would need a lookup through their own APIs, which isn't
built. `oidc` has been tested against stand-in directories only, not yet a
real one. A channel whose attribute isn't configured resolves to nobody, by
design, so populate those attributes at directory-sync time before cutover
(`service` for the scheduled-report account).

Either way, the role mapping (enterprise group → DBA role) is the
`identity:` section of the same file, and
`common/identity/factory.py::build_identity_provider` is the single place
that constructs the provider.

## The stack's own secrets and networks

`scripts/generate_secrets.sh` creates `secrets/`: the token secrets above, and
the control database's and Redis's passwords. Each service has its own
network with each service it talks to, and only the ones that need the
outside world have a way out. Postgres and Redis don't.

The Gateway logs in to the control database as `numi_app`, which
`migrations/app_role.py` sets up after each migration. It can't change the
schema and can only add to the history tables, so a compromised Gateway can't
rewrite the audit trail. Only the migrate service has the schema owner's login.

To rotate a token secret, replace its file and run `docker compose up -d
--force-recreate`. To rotate `numi_app`'s password, delete
`secrets/app_db_password` and `secrets/control_db_url`, run
`scripts/generate_secrets.sh`, then the same `docker compose` command. For the
schema owner's password, change it on the database, then in both files:

```bash
new=$(openssl rand -hex 32)
docker compose exec -T postgres psql -U numi -d numi_control \
  -c "ALTER ROLE numi PASSWORD '$new'"
printf '%s\n' "$new" > secrets/postgres_password
printf 'postgresql+asyncpg://numi:%s@postgres:5432/numi_control\n' "$new" > secrets/migrate_db_url
```

The same steps upgrade a deployment from before `secrets/` existed, whose
database still has the old password: run `scripts/generate_secrets.sh`, move
`config/credentials.yaml` to `secrets/credentials/` (move, not copy: other services mount `config/`), set the database's
password to the one in `secrets/postgres_password` with `ALTER ROLE`, then
`docker compose up -d --build`. A deployment from before `numi_app` only needs
`scripts/generate_secrets.sh` run again, then `docker compose up -d --build`.

## Secrets manager

`SECRETS_PROVIDER=file` (the default) reads each server's login from
`secrets/credentials/credentials.yaml` (`CREDENTIALS_CONFIG_PATH`), mounted
into the Execution Service only. Keep it `chmod 600`, owned by uid 10001.

Or set `SECRETS_PROVIDER` to `vault`, `aws_secrets_manager`,
`azure_key_vault`, or `gcp_secret_manager`, fill in the corresponding
connection detail (`VAULT_ADDR`+`VAULT_TOKEN`, `AWS_REGION`,
`AZURE_KEY_VAULT_URL`, `GCP_PROJECT_ID`), and add that backend's SDK extra
(`secrets-vault`, `secrets-aws`, `secrets-azure` or `secrets-gcp`) to the
Dockerfile's `pip install -e ".[db-drivers]"` line. Each is imported lazily
by its own provider.

Store one secret per registered server id, containing the same object
`secrets/credentials/credentials.yaml` holds per entry (`host`, `port`, `username`,
`password`, `database`, optional `options`), under that backend's naming
convention — `secret/numi/db/<id>` (Vault KV v2), `numi/db/<id>` (AWS),
`numi-db-<id>` (Azure, GCP). Each provider's class docstring in
`execution/credentials/provider.py` carries the exact `vault kv put` /
`aws secretsmanager create-secret` / `az keyvault secret set` /
`gcloud secrets create` invocation.

Cloud auth uses the platform's ambient credential chain (instance/task
role, managed identity, ADC) — Numi never holds a cloud access key, and
compose passes the Execution Service no SDK credential variables. So AWS,
Azure and GCP work when Numi runs on that cloud with an identity attached
to the machine; anywhere else they can't sign in. Scope it tightly:
`secretsmanager:GetSecretValue` on `numi/db/*`, the
`Key Vault Secrets User` role on that one vault, or
`roles/secretmanager.secretAccessor`.

Vault uses `VAULT_TOKEN` as given and never renews it: use a periodic token
(or one whose TTL outlives the deployment), or database calls are refused
once it expires.

The four secrets managers have been tested against stand-in clients only,
not yet a real one. A misconfiguration shows on the first database call,
not at startup, so after switching, ask Numi about a server and check the
Execution Service's log (`docker compose logs execution`).

Every backend fails closed if its connection detail is unset, and maps any
SDK/network/auth failure — or an entry that isn't a complete credential —
to `DEPENDENCY_UNAVAILABLE` rather than falling back to a less-secure
credential source (spec §63).

## Database schema migrations

The `migrate` service runs `alembic upgrade head` before the other services
start. Add new revisions with `alembic revision` for schema changes.

## Databases

The Execution Service connects with `pyodbc` (SQL Server; the `Dockerfile`
installs Microsoft ODBC Driver 18), `psycopg` (PostgreSQL) and `asyncmy`
(MySQL/MariaDB).

### Logins for the databases Numi watches

Create a login just for Numi on each server and put it in
`secrets/credentials/credentials.yaml`. It needs two things: to **monitor**, and
to **end sessions** (leave that part out where Numi should only watch). Ending a
session still needs approval in Slack every time.

Index, statistics and configuration changes are left to a DBA: Numi recommends
them, but its login has no permission to make them. It may still offer an
approval card for one; reject it, since approving it changes nothing.

Never give Numi's login superuser, `sysadmin`, `db_owner`, `db_datareader`,
`pg_read_all_data`, or `SELECT` on your tables. After adding a server, ask Numi
to discover it: it warns when its login can read tables.

The monitoring logins can't read tables, but they do see the text of running
queries, which can contain values (`WHERE name = '...'`). Numi masks those
before they reach the AI provider or Slack; no database permission does.

The PostgreSQL (16 and 18) and MySQL (8.0) scripts were tested with Numi's own
checks. The SQL Server script follows Microsoft's documentation and is untested.
MariaDB is untested too.

#### PostgreSQL

```sql
CREATE ROLE numi_monitor LOGIN PASSWORD '...' CONNECTION LIMIT 10;
GRANT pg_monitor TO numi_monitor;
ALTER ROLE numi_monitor SET default_transaction_read_only = on;
```

To end sessions and cancel queries:

```sql
GRANT pg_signal_backend TO numi_monitor;
```

It can't end a superuser's session.

#### MySQL 8

```sql
CREATE USER 'numi_monitor'@'<numi-ip>' IDENTIFIED BY '...' WITH MAX_USER_CONNECTIONS 10;
GRANT PROCESS, REPLICATION CLIENT ON *.* TO 'numi_monitor'@'<numi-ip>';
GRANT SELECT ON performance_schema.* TO 'numi_monitor'@'<numi-ip>';
GRANT SELECT ON mysql.innodb_table_stats TO 'numi_monitor'@'<numi-ip>';
GRANT SHOW VIEW ON yourdb.* TO 'numi_monitor'@'<numi-ip>';  -- once per database
```

`SHOW VIEW` lets Numi see that tables exist, with their sizes and indexes. It
also makes column histograms visible, which hold sample values, if you created
any (`ANALYZE TABLE ... UPDATE HISTOGRAM`); Numi doesn't query them. Five
account checks report `UNKNOWN`, because `mysql.user` holds password hashes and
isn't granted.

To end sessions and cancel queries:

```sql
GRANT CONNECTION_ADMIN ON *.* TO 'numi_monitor'@'<numi-ip>';
```

It can't end the session of an account that has `SYSTEM_USER`.
`CONNECTION_ADMIN` also lets the login connect when the server is full, and
change a few connection settings.

#### SQL Server

```sql
USE master;
CREATE LOGIN numi_monitor WITH PASSWORD = '...';
GRANT CONNECT ANY DATABASE, VIEW SERVER STATE, VIEW ANY DEFINITION TO numi_monitor;
CREATE USER numi_monitor FOR LOGIN numi_monitor;
GRANT EXECUTE ON sys.xp_readerrorlog TO numi_monitor;   -- error log
USE msdb;
CREATE USER numi_monitor FOR LOGIN numi_monitor;
GRANT SELECT ON dbo.backupset TO numi_monitor;          -- backup history
```

SQL Server shows how old statistics are only to logins that can read the table
or have a strong role, and returns nothing instead of an error. With this
login, Numi finding no stale statistics doesn't mean there are none.

To end sessions:

```sql
USE master;
GRANT ALTER ANY CONNECTION TO numi_monitor;
```

SQL Server can't cancel only a query: Numi's "cancel query" ends the whole
session there and rolls back its open transaction.

## LLM providers

Set an API key for each provider you want DBAs to be able to use:
`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `DEEPSEEK_API_KEY`.
The Agent refuses to start with none.

- `LLM_PROVIDER` unset / `auto` — the first configured provider (order:
  anthropic, openai, gemini, deepseek) is the default; DBAs may switch
  per-conversation with `/model`.
- `LLM_PROVIDER=<name>` — force that provider and **disable** per-conversation
  switching (locked deployment).
- `ALLOW_USER_MODEL_SELECTION=false` — keep auto-default but disable `/model`.

Model lists shown by `/models` come from a live `models.list()` call
against the provider using the configured key, so DBAs only ever see models
that key can actually use.

## Startup checks (fail closed)

Each service checks what it needs before it serves anything, and refuses to
start — `Numi cannot start: ...` in its log, and Docker keeps retrying —
rather than running in a weakened mode:

- every service: the token secret of each service it calls or is called as,
  32 characters or more (`Settings.validate_startup`);
- the Agent: at least one AI provider key, and the key of a forced
  `LLM_PROVIDER`;
- the Gateway and Channels: `config/identity.yaml` present (or OIDC
  configured);
- the Gateway: `config/servers.yaml` present;
- the Execution Service: `secrets/credentials/credentials.yaml` present (or a secrets
  manager configured).

See `tests/unit/test_config.py` and `tests/unit/test_config_files.py`.

## Observability

`common/observability.py` sets up structured JSON logging, with a last-line
scrub of secret-looking fields; `LOG_LEVEL` sets the level. Never log
secrets or raw database rows — see [SECURITY.md](SECURITY.md).

## Rate limiting and chat state

Rate limits and the Agent's chat conversations (with any pending approval
card) are kept in the stack's Redis, so they are shared by every replica
and survive a restart.

## Container images

`Dockerfile` builds one image; the `SERVICE` build arg selects which app it
serves (`gateway`/`execution`/`agent`/`channels`/`dashboard`), started
through that app's factory (`uvicorn --factory`). See `docker-compose.yml`
for the full topology including PostgreSQL and Redis, and as a starting
point for a Kubernetes/ECS manifest per service.
