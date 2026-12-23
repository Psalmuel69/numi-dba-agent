# Operations

Every setting and config file, with defaults and how to apply a change, is in
[CONFIGURATION.md](CONFIGURATION.md).

## Day-to-day

- **Adding a DBA:** add them to the real enterprise IdP group(s) referenced
  in `config/identity.yaml`'s `identity.groups`/`identity.roles` — nothing
  in this codebase needs to change or redeploy.
- **Onboarding a server:** add an entry to `config/servers.yaml` with its
  host/port, environment, criticality, `allowed_roles`, maintenance window,
  and any per-database overrides, then store its credential in the secrets
  manager under the same server id. The Gateway discovers the databases,
  tables, indexes and extensions on that server automatically (on first use,
  on `/discover`, or eagerly at startup with
  `DISCOVERY_ON_STARTUP=true`); individual databases are never
  registered by hand. The Agent selects targets from the registry + the
  discovered catalog, never from a freehand connection string (spec §11).
  Discovery reads catalog and statistics views only — never table contents.
- **Changing what requires approval:** edit `config/policy.yaml`. Changes
  take effect on the Gateway's next restart (config is loaded once at
  process start — restart the Gateway deployment to pick up policy edits).
- **Enabling a restricted tool:** flip the corresponding `ENABLE_*_TOOL`
  environment variable for the Gateway *and* Execution Service, and confirm
  an adapter implementation actually exists for it (see
  [TOOL_CATALOG.md](TOOL_CATALOG.md) — several restricted tools have an
  argument schema but deliberately no execution path yet).
- **Adding/changing a playbook:** edit `agent/playbooks/library.py` —
  each entry is a `playbook_id`, trigger phrases (matched word-boundary,
  case-insensitive), a fixed list of read-only diagnostic steps, and
  conclusion guidance for the LLM's final call. Restart the Agent to pick
  up changes (loaded once at import time, like the tool catalog). See
  [ARCHITECTURE.md](ARCHITECTURE.md#investigation-loop-freeform-vs-playbook-driven).
  Ask `/playbooks` in chat to see what's currently registered.

## Enabling the daily health digest

Once a day, Numi can sweep every registered server with the
`comprehensive_summary` playbook and post one combined digest to a channel.
It is **off by default**, and the destination channel is the only switch:
with `DAILY_REPORT_SLACK_CHANNEL` unset, no scheduler is created and no job
is registered at all.

Set on the **agent** service (it owns the orchestrator; the digest is never
scheduled from `channels` or `execution`):

| Variable | Default | What it does |
|---|---|---|
| `DAILY_REPORT_SLACK_CHANNEL` | `""` (off) | Destination channel id. Empty = feature entirely disabled. |
| `DAILY_REPORT_HOUR_UTC` | `6` | Hour (UTC, minute 0) the digest runs. Must be 0–23 — an out-of-range value fails the process at startup rather than silently running at another hour. |
| `DAILY_REPORT_SERVERS` | `""` (all) | Comma-separated server ids/aliases to narrow the sweep. Empty means every *active* registered server not marked `monitor: false`, so a newly onboarded server is covered the next morning with no config change. |
| `DAILY_REPORT_IDENTITY_ACCOUNT` | `""` | The service account every call in a scheduled run is authorized and audited as. **Required in practice** — see below. It must be the `channel_accounts.service` value of an entry in the identity directory (found live: an account mapped only on `slack` made every check `401`), and its role must be allowed on every server swept. |

The Agent posts the digest through the Channels service, which holds the
Slack token; the Agent holds none.

**About the identity.** A scheduled run is not privileged and has no bypass:
the Gateway independently re-resolves `DAILY_REPORT_IDENTITY_ACCOUNT`
through the normal `IdentityProvider` and runs the same
authorization/policy/risk pipeline as a live DBA's message, so the digest
can only see what that account's own role is allowed to see, and every call
lands in the audit trail under it. Point it at a real, least-privilege DBA
account. If it names an account the directory doesn't know, nothing breaks
dangerously — every call is simply denied and each server shows up in the
digest as "could not be checked", which is exactly how you'll notice.

**It never takes an action.** A scheduled run is marked read-only: it is
offered no write tool, refuses to submit anything the Gateway's catalog
doesn't confirm is a read (before the request is even built), and never
creates an approval request or posts an approval card. It can report that a
session should probably be killed; it cannot kill one, and there is no
configuration flag that changes that. See
[ARCHITECTURE.md](ARCHITECTURE.md#scheduled-daily-digest-proactive-and-structurally-read-only).

**Reading the digest.** Servers are grouped: `NEEDS ATTENTION` (only
deviations, one block per server), `COULD NOT BE CHECKED` (with the reason),
then a single closing line naming everything that came back clean. The
header always states both numbers ("6 servers swept: 4 checked, 2 could not
be checked") — if servers are consistently landing in the second group,
that's an availability/credential/discovery problem worth chasing, not a
digest problem. A line reading "Numi would have proposed
`database.kill_session` here" means the agent identified a remediation and
was structurally prevented from taking it; it is a recommendation for you,
never something that happened.

**Turning it off / changing the time.** Unset `DAILY_REPORT_SLACK_CHANNEL`
(or change `DAILY_REPORT_HOUR_UTC`) and restart the Agent — the schedule is
read once at startup, like policy and playbooks. Nothing is persisted: there
is no job store, so there is no stale schedule to clean up.

## Enabling alert-triggered investigation

The event-driven sibling of the digest above: point your monitoring system
(Prometheus Alertmanager, Datadog, a cloud provider's own alarms, ...) at
`POST https://<channels-host>/webhooks/alerts`, and Numi investigates the
specific breach it reports instead of waiting for the next scheduled sweep.
**Off by default**, with two independent switches — one per service:

| Variable | Service | Default | What it does |
|---|---|---|---|
| `ALERT_WEBHOOK_SECRET` | channels | `""` (off) | Signs/verifies inbound alert requests. Empty = the webhook route refuses every request outright. |
| `ALERT_WEBHOOK_SLACK_CHANNEL` | agent | `""` (off) | Destination channel id. Empty = the Agent-side handler is a no-op even if a request somehow reaches it. |
| `ALERT_WEBHOOK_IDENTITY_ACCOUNT` | agent | `""` | The service account every call in a triggered run is authorized and audited as. **Required in practice** — same reasoning as `DAILY_REPORT_IDENTITY_ACCOUNT` below. A *separate* account lets the two features be audited independently. |
| `ALERT_WEBHOOK_COOLDOWN_SECONDS` | agent | `900` | Suppresses a re-investigation of the same `(server, metric)` pair within this many seconds, so a flapping alert doesn't re-run the investigation (and re-post to the channel) on every firing. `0` disables the cooldown. |

**Sending an alert.** POST JSON with at minimum `{"server": "<id-or-alias>"}`
(matched against `config/servers.yaml` by exact id/alias, case- and
punctuation-insensitive — an unmatched or ambiguous name is reported back as
`"unknown server"`, never guessed). Add whatever of `metric`,
`current_value`, `threshold`, `severity`, `source`, `message` your
monitoring system has — they become the investigation's opening problem
statement, so a specific symptom drives what actually gets checked, unlike
the digest's fixed checklist. An optional `alert_id` deduplicates a retried
delivery. Sign the request: `X-Numi-Alert-Timestamp` (Unix seconds) and
`X-Numi-Alert-Signature: sha256=<hmac>` computed over
`f"{timestamp}.{raw_body}"` with `ALERT_WEBHOOK_SECRET` — see
`channels/alerts/signature.py`.

**Same read-only guarantee as the digest, same mechanism.** A triggered
investigation is marked read-only exactly like a scheduled one — same three
enforcement layers, same inability to create an approval request. See
[ARCHITECTURE.md](ARCHITECTURE.md#alert-triggered-investigation-the-digests-event-driven-sibling).

**Turning it off.** Unset either `ALERT_WEBHOOK_SECRET` (Channels refuses
every request) or `ALERT_WEBHOOK_SLACK_CHANNEL` (the Agent no-ops even on a
request that got through) and restart that service. No job store, no
scheduler, nothing to clean up.

## Enabling continuous monitoring and autonomy

Set these in `.env`, which is not committed:

```
MONITOR_ENABLED=true                  # watch every active server in servers.yaml; false = no monitoring
MONITOR_INTERVAL_SECONDS=120          # per-server probe interval (min 15)
MONITOR_SLOW_SERVERS=kika-prod:300    # per-server overrides
MONITOR_REFRESH_SECONDS=300           # how often the watch list is re-read from the Gateway
INCIDENT_SLACK_CHANNEL=C0123456789    # falls back to DAILY_REPORT_SLACK_CHANNEL
MONITOR_MAX_CONCURRENT_INVESTIGATIONS=2   # investigations at once, most urgent first
MONITOR_INVESTIGATIONS_PER_HOUR=30    # LLM budget; beyond it, deterministic summaries
MONITOR_LONG_QUERY_SECONDS=600        # a user query running longer raises LONG_RUNNING_QUERY (min 60)
MAINTENANCE_REVIEW_HOUR_UTC=2         # the daily maintenance review
WEEKLY_REVIEW_DAY=mon                 # the weekly review post (mon..sun)
WEEKLY_REVIEW_HOUR_UTC=7
```

Optional per-server settings in `servers.yaml` (also not committed):
- `monitor: false`: never watch this server (an example entry, a server
  that is retired or switched off). Leave it unset to follow
  `MONITOR_ENABLED`. Only servers with `status: active` are watched.
- `monitor_interval_seconds: 300`: its own probe interval (a
  `MONITOR_SLOW_SERVERS` entry still wins).
- `monitor_exclude_databases: [LegacyArchive]`: leave these databases out of
  the monitor's per-database work (maintenance reviews, size and capacity
  tracking), e.g. one that is offline on purpose.
- `related_servers: [other-id]`: incidents on related servers are grouped.
- `capacity_limit_gb: 500`: projected growth past it raises `CAPACITY_RISK`.
- `maintenance_window`: when maintenance may run. With no window, maintenance
  is unrestricted, so set one on every server that has real users.

Then rebuild the `agent` service. `MONITOR_ENABLED=false` turns monitoring
off entirely.

The older way still works: with `MONITOR_ENABLED` unset, only the servers
named in `MONITOR_SERVERS` (comma-separated ids) are watched, plus any marked
`monitor: true` in `servers.yaml`, and an empty list means no monitor at all.
A server marked `monitor: false` is never watched, even if listed.

**Adding a server to watch.** Add it to `servers.yaml` (and its credentials),
then restart the `gateway`, which reads that file only at start. With
`MONITOR_ENABLED=true` there is nothing else to set: the Agent picks it up
within `MONITOR_REFRESH_SECONDS`, with no restart of its own. Excluding a
server (`monitor: false`) stops its probes the same way.

**Databases offline on purpose.** A database that is offline, being restored,
an offline secondary, or in single-user or restricted mode is reported as
exactly that ("LegacyArchive is offline on sqlserver-dev-01"), never as a
failure. When the Gateway's catalog already shows it offline, Numi answers
straight away without connecting, and has the catalog re-checked within a
minute in case it was just brought back. When a connection to one SQL Server
database is refused, the Execution Service reads its live state from
`sys.databases` and says which it is. SUSPECT, RECOVERY_PENDING and EMERGENCY
stay failures: a DBA has to look at those. The dashboard shows these rows as
"Database offline" and doesn't count them as failed executions. To stop the
monitor touching such a database at all, list it in
`monitor_exclude_databases`.

`.env` changes are different: `docker compose restart` keeps a container's
original environment, so a changed `.env` needs `docker compose up -d agent`
(or the rollback-safe deploy) to take effect.

What Numi may *do* is governed separately, by `config/autonomy.yaml` on
the Gateway (see POLICY_MODEL.md). Without that file there is no
autonomous principal, and every monitor call gets a 401. Change the file,
then restart the `gateway`.

**Kill switch:** set `enabled: false` in `config/autonomy.yaml` and
restart the gateway. Monitoring, diagnosis and escalation continue; no
write runs unattended.

**Taking one server out of unattended action:** use `server_overrides`,
for example `sqlserver-dev-01: {database.kill_session: 2}` so it asks
first.

### In Slack

- "Write a query that…" or "review this script: …" (paste the SQL): Numi answers from the text alone. A review lists static-check findings by severity, then an explanation and a safer version. Nothing is run and no server is touched.
- "Run a security/compliance check on <server>" runs `database.get_security_checks`: read-only, one PASS/WARN/FAIL/INFO row per check (risky server options, `sa`, sysadmin or superuser members, password policy, TDE/SSL, auditing, backups, version). Checks marked UNKNOWN weren't visible to Numi's login. Remediation is up to a DBA, under the usual approvals.
- Performance alerts from the monitor: a query running 10+ minutes (`LONG_RUNNING_QUERY`, on SQL Server, PostgreSQL and MySQL; `SLEEP()`, `WAITFOR` and `pg_sleep` don't count), and on SQL Server sustained CPU at 90%+ (`CPU_PRESSURE`) or queries waiting for memory grants (`MEMORY_PRESSURE`). Numi investigates and escalates; it never ends a running query or changes configuration on its own for these.
- MySQL: Numi's login needs `SELECT` and `PROCESS` (processlist, InnoDB status and lock waits), `SELECT` on `mysql.user` for the account checks, and `CONNECTION_ADMIN` to end sessions (which also keeps a connection slot free for it when the server is full). Backup history isn't in MySQL itself, so `get_backup_status` reports it as unavailable and playbooks carry on without it.

- `/incidents`: open incidents, plus the recently closed ones.
- `/incident <id>`: the evidence, diagnosis and timeline.
- `/incident <id> false-positive`: feedback that counts in the metrics.
- `/incident <id> diagnosis-right` or `diagnosis-wrong [note]`: your verdict on Numi's diagnosis; it drives root-cause accuracy.
- `/maintenance`: each server's suggested maintenance and its progress. `/maintenance review` re-plans now.
- `/maintenance schedules`: the maintenance DBAs have scheduled; `/maintenance pause|resume|cancel <id>` changes one (plain words work too: "pause the nightly maintenance on postgres-dev-02").
- `/review [days]`: the operational review (default 7 days). It also posts itself weekly:
  - open incidents by priority and age, and recurring issues;
  - pending approvals, maintenance completion, backups;
  - escalation, human-intervention, repeat and policy-violation rates, and root-cause accuracy;
  - playbook proposals. These are suggestions only; nothing changes until a DBA changes it.
- `/autonomy`: the levels in force, the kill switch, breakers, and the last 7 days' numbers:
  - detected, investigated, fixed unattended, verified;
  - approved or rejected;
  - escalated, refused;
  - false positives, mean time to resolve.

Only P1 incidents ping the channel (`@here`). Priority is P1 to P4, from
severity, environment, server criticality, data classification and blast
radius (see ARCHITECTURE.md, "Many incidents at once"). A group of related
incidents gets one extra post linking their threads.

**Maintenance: Numi suggests, DBAs schedule it** (`MAINTENANCE_MODE=propose`,
the default). Each day Numi reviews every monitored server for stale
statistics and fragmented indexes and keeps one `MAINTENANCE_DUE` task and
thread per server with what it suggests. It never runs any of it on its own.
To have it done, ask in chat, e.g.:

- "schedule statistics updates on postgres-dev-02 TestDatabase every night at 2am"
- "rebuild fragmented indexes on sqlserver-dev-01 on Saturdays at 11pm until 30 November"
- "update stats on analytics-postgres-prod tonight at 2am, change ticket CHG-4521"

Numi reads the request and shows it back on a card: what runs (statistics
updates, index rebuilds or both), where (a database, or every user
database), when (once, every day, or chosen weekdays, in a timezone;
`MAINTENANCE_SCHEDULE_TIMEZONE` when none is said), and at most how many
tables per run (5 unless you say otherwise). Each run takes whatever is
stale or fragmented at that moment, worst first.

- **Every environment:** the card needs an approval. You can approve it
  yourself, and so can any DBA whose role may run those operations on that
  server.
- **Production** also needs a change ticket (Numi asks for one if you didn't give it). A
  recurring production schedule needs an end date at most 30 days away (a
  new ticket means a new schedule), and every production run must start
  inside the server's maintenance window.
- An unconfirmed or unapproved card lapses after 24 hours, or once its
  first run would have closed.

Every minute Numi starts any run that is due (each run once). It runs the
items one at a time as the schedule's owner, about 30 seconds apart (the
rate limits), re-checks each, and posts the outcome where the schedule was
made (the incident channel for one made outside Slack). Each run is on the
dashboard's Jobs page. A run has an hour; what's left waits for the next
one. A run missed while the Agent was down (or the PC asleep) shows as
"missed" and isn't caught up.

`MAINTENANCE_MODE=auto` brings back Numi running it itself: development
statistics updates on their own inside the window; development rebuilds and
production statistics updates after an approval card when the window opens;
production rebuilds never.

Each incident gets one thread in the incident channel:
1. opened (top-level);
2. the diagnosis;
3. the action taken, or an approval card, or an escalation with the reason;
4. the verification result;
5. resolved, recovered, or escalated.

### Runbook: the monitor says "Numi can't check <server>" (MONITORING_BLIND)

The server answers, but Numi's own probes are being refused. The
incident's evidence has the failure code:
- `RATE_LIMITED`: see `config/rate_limits.yaml`, and whether the Redis backend is healthy.
- `UNAUTHORIZED` or `POLICY_DENIED`: the principal's role no longer covers that server (its `allowed_roles`).
- `EXECUTION_FAILED`: the monitoring login lacks a permission.

While this incident is open, nothing else on that server is being watched.

### Runbook: an unattended action was refused and escalated

The thread carries the Gateway's reason:
- not the head;
- not idle;
- blocked too briefly;
- hourly limit reached;
- breaker open;
- kill switch on.

The recommended action is in the same message. A DBA can run it
interactively, and it still goes through that DBA's normal approval.

### Fault injection (live checks)

`scripts/fault_injection/` holds the scripts used to verify all of this
against real servers. They run **inside** `numi-execution-1`, which already
has `/app/config`, so no credential ever leaves that container or appears
in output. See the README there.

**Always include SQL Server** alongside the Postgres servers: blocking
detection, the idle-head rules and `KILL` are all dialect-specific.

## Investigation memory, self-critique, and model routing

Five related, independently-switchable features, all on by default with a
kill switch each — none require a redeploy beyond restarting the Agent (and
Gateway, for the two Gateway-side switches):

| Variable | Service | Default | What it does |
|---|---|---|---|
| `INVESTIGATION_MEMORY_LOOKBACK` | agent | `3` | How many recent, concluded past investigations on the same server the Agent recalls as background before starting a new one. `0` disables recall. |
| `SELF_CRITIQUE_ENABLED` | agent | `true` | A second LLM opinion reviews a draft conclusion before it's accepted — catches a conclusion that names nothing fabricated and has nothing pending, but still doesn't follow from the evidence. A failed critique call always fails open (the conclusion is still accepted); only a working, negative verdict rejects. |
| `DECISION_EVENT_LOGGING_ENABLED` | gateway | `true` | Persists a handful of decision-quality signals (a rejected conclusion, a cross-provider fallback substitution) as durable, queryable records instead of only structured log lines — see `GET /v1/decision-events/summary` in [API.md](API.md). `false`: the Agent's calls are still accepted, nothing is stored. |
| `LLM_FAST_MODEL` / `LLM_STRONG_MODEL` | agent | `""` (off) | Task-complexity model routing: simple calls (classifying a message) use the fast model, investigation reasoning and self-critique use the strong one. Both empty means no behavior change at all. Never overrides a DBA's explicit `/model` choice, and never disabled by a locked `LLM_PROVIDER` — it only constrains the vendor, tiering still applies within it. |
| `CROSS_SERVER_CORRELATION_ENABLED` | gateway | `true` | Gateway-side kill switch for `GET /v1/investigations/correlate` — "this same symptom happened on N other servers recently," matched by shared playbook + environment, never fuzzy text. |
| `CROSS_SERVER_CORRELATION_LOOKBACK_DAYS` | gateway | `30` | How far back correlation looks. |

All five degrade gracefully on their own: a Gateway hiccup while recalling
memory or logging a decision event never blocks or fails the DBA's turn —
worst case, the enhancement silently didn't happen that time.

## The operations dashboard

Open **http://localhost:8004** on the machine running the stack, or
**http://<server-ip>:8004** when it is published (CONFIGURATION.md, "The
dashboard"). The
environment selector at the top scopes every page; search finds servers,
databases, incidents and audit events.

- **Overview** (refreshes every 15 s): Healthy / Warning / Critical / Unknown
  servers; tiles for open incidents, approvals waiting, escalations, blocking
  chains, long queries, storage pressure, replication, backups and failed
  executions; what needs a human; trend charts for connections, host CPU
  (SQL Server) and health-check response time, over 6 hours to 14 days; an
  incident timeline (one row per server, each incident a bar from detection
  to recovery, coloured by priority); and the incident activity feed.
  Hover a line, a legend entry or a bar to bring it forward and grey the
  rest (Up/Down on the keyboard picks a server in a line chart).
- **Incidents:** open and past, filtered by status, priority, kind, server,
  text and time; select one for its timeline, diagnosis, proposed action and
  evidence.
- **Investigations:** the working behind every answer. Chat replies carry
  only the result (summary, root cause, recommended action, verification);
  everything else is recorded here silently. Filter by source (chat,
  monitor, alerts, daily report), status, text and time. Select one for:
  - the question as asked, who asked, the server and database, and the
    playbook used;
  - every check Numi ran, in order, with OK / failed / refused, the rows
    returned and how long it took (expand a check for a sample of its
    result);
  - each draft conclusion Numi rejected before answering, and why (it named
    something no evidence showed, a second review disagreed, an action
    wasn't re-checked yet);
  - the evidence gathered, and the final conclusion in full.

  An incident's drawer links to its investigation here.
- **Servers & databases:** a sortable health table (select a server for its
  own trends) and storage per database with growth per day.
- **Audit:** the Audit Explorer. Filter by text, user, environment, risk,
  channel, outcome and time; routine reads (the monitor's probes) are hidden
  unless asked for. Select an event for the whole action: request, policy
  decision, approvals and approvers, execution, verification. **Export CSV**
  downloads the filtered view. The integrity line says whether the trail is
  intact (see below).
- **Approvals:** pending and decided.
- **Report card:** how Numi's unattended work has gone over 7, 30 or 90 days.
  - What it did on its own, and how each action ended: fixed and confirmed by
    a fresh re-check, problem still there, failed, or not checked.
  - Its circuit breaker per server, and every time one tripped.
  - What the Gateway held it back from, with the reason given (only allowed
    to recommend, a safety check that didn't pass, the hourly limit, an open
    breaker), and problems it chose not to fix again because they kept
    coming back.
  - The approvals it asked for, and which expired with nobody answering.
  - Select an action or a refusal for the whole chain in the audit trail.
- **Jobs:** Numi's own scheduled work (not jobs inside your databases).
  - Each job's schedule, status, last run, next run, and runs and failures in
    the last 24 hours; a switched-off job says how to switch it on.
  - Recorded by the Agent: the daily report, weekly review, maintenance
    reviews, metric clean-up, watch-list refresh and alert investigations.
  - Seen by the Gateway from records it already keeps: monitor probes per
    server, catalog refresh and audit sealing.
  - A timeline of runs, and each job's recent runs with their outcome.
  - A warning when the Agent hasn't reported for 15 minutes.
  - Developers add a new job in `agent/jobs.py` (declare it, wrap its runs);
    it appears here with no other change.
- **Playbooks** and **Policies:** the rules in force, and what Numi may do on
  its own per environment.

It is read-only. By default it is local only: published on 127.0.0.1, with
no login. Published beyond the machine, it requires a username and password
(HTTP Basic auth), and won't start without one. Either way it refuses any
Host header not in `DASHBOARD_ALLOWED_HOSTS`. It reads the Gateway's
`/v1/dashboard` routes with its own token audience, which no other Gateway
route accepts; approving stays in Slack.

### Audit trail integrity

The Gateway seals every audit row into a hash chain a few seconds after it is
written (`AUDIT_SEAL_INTERVAL_SECONDS`, default 5): each row's hash covers its
contents, its sequence number and the previous row's hash. The Audit page
re-verifies the chain and shows "intact", or the first row where it breaks
(changed, deleted, or cut off the end). Sealing never runs inside the write
path, so a slow tool call can't hold up anyone's audit writes. What it does
not prove: a row inserted directly into the database by someone with write
access to it is sealed like any other. Migration 0008 adds the columns; run
migrations before deploying a Gateway that includes it.

## Monitoring what matters

Per spec §42, track (from the structured logs and the audit/security-event
tables):

- Policy denials and security events (`security_events` table) — alert on
  spikes, they're the leading indicator of probing/misuse.
- Approval latency (time between `APPROVAL_REQUESTED` and
  `APPROVED`/`REJECTED`/`EXPIRED` audit events) — a consistently-expiring
  approval queue means DBAs aren't seeing the approval cards in time.
- Execution failures and timeouts, by tool and by database — a rising
  `EXECUTION_TIMEOUT` rate on one instance is itself an incident signal.
- Rate-limit rejections — sustained hits usually mean either abuse or a
  legitimately-busy incident response that needs a temporary limit bump
  (edit `config/rate_limits.yaml` and redeploy the Gateway).
- `readonly_run_dropped_write_proposal` / `readonly_run_declined_approval_card`
  (structured log, Agent) — the scheduled digest's read-only guard actually
  firing. Not an error, and expected occasionally: it means the model
  proposed an action during an unattended run and was structurally stopped
  (the finding still reaches the digest as a recommendation). Worth watching
  as a *rate*: a sudden rise means either a genuinely deteriorating estate or
  a model increasingly inclined to act on its own.
- `daily_digest_built` (structured log, Agent) — carries `server_count` and
  `failed`. A `failed` count that is persistently non-zero is an
  availability/credential/discovery problem, not a reporting one.
  `daily_digest_publish_failed` means the digest was built but never reached
  the channel — i.e. a silent morning that isn't a quiet one.
- `llm_call_deadline_exceeded` (structured log, Agent) — a single decision
  hit the ~20s hard ceiling; sustained occurrences mean the configured
  provider is degraded/exhausted across its whole fallback chain, not a
  one-off blip. `gemini_model_unavailable_switching` shows which model and
  why (quota vs. capacity) leading up to it.

## Approval queue hygiene

Approvals expire (default 10 minutes; see `ApprovalEngine`'s
`default_ttl_seconds`) and are never resurrected — an expired request must
be re-proposed by the Agent from scratch, which re-runs the full
policy/risk pipeline against current state. This is intentional: stale
context (a blocking chain that resolved itself, a database that's since
gone into maintenance) should not authorize a now-irrelevant action.

## Backing up Numi itself

Without Docker, `numi-backup.timer` backs up Numi's own database (audit
trail, approvals, history) to `backups/` every day at 01:30 UTC and keeps the
last 14. Copy that folder to another machine: it doesn't survive losing this
one. By hand: `sudo deploy/systemd/backup.sh`. To restore, stop `numi.target`
and run, as postgres, `pg_restore --clean --if-exists -d numi_control < file`.

## Checking that Numi's answers are right

`scripts/accuracy_check.py` creates known problems on a development
PostgreSQL server on the same machine, asks the running Numi about each, and
scores the answers. Run it before and after changing the model, the prompts
or a playbook, with `INCIDENT_SLACK_CHANNEL` and `DAILY_REPORT_SLACK_CHANNEL`
empty so the made-up problems aren't posted.

## Investigation/audit retention

Per spec §59, retention for audit logs, chat messages, investigations, and
execution results should be configured according to your organization's
compliance requirements; this repo does not hard-code a retention job, but
every table involved (`audit_events`, `security_events`,
`investigations`, `investigation_events`) is a normal table an operational
retention job can prune by `created_at`. Prefer storing hashes/references
over raw sensitive result data where retention windows are long — the
`arguments_hash` field on `audit_events` already follows this pattern.

## Runbook: a tool call is stuck in `APPROVAL_REQUIRED`

1. `GET /v1/approvals/{approval_id}` to check status/expiry.
2. If it's expired, there's nothing to approve anymore — ask the DBA to
   re-issue the request through the Agent.
3. If it's `AWAITING_SECOND_APPROVAL`, a second, *different*, independently
   authorized approver needs to approve — check `config/policy.yaml`'s
   `dual_approval_required` list and the tool's `allowed_roles` to confirm
   who's eligible.

## Runbook: a DBA reports "I approved it but nothing happened"

Check the audit trail for that `approval_id`/`request_id`:
- `APPROVAL_MISMATCH` means the resubmitted action didn't match what was
  approved — the underlying request must have changed between proposal and
  approval (see [THREAT_MODEL.md](THREAT_MODEL.md) threat #5).
- `APPROVAL_INVALID` with "already been used" means it already executed
  once — check the audit trail (the dashboard's Audit Explorer) for the prior
  run rather than re-approving.
