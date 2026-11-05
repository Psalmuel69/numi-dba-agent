# Fault injection for Numi's monitor

These scripts create real problems on your **test** servers (those with
`environment: development` in servers.yaml), so you can watch Numi detect,
investigate, act on or escalate, and verify them — with no Slack prompt.

They run **inside `numi-execution-1`**, which already has `/app/config`
(`servers.yaml`) and `/app/secrets/credentials` (`credentials.yaml`). No credential is passed on the
command line or printed.

Use `run.sh`: it copies the script into the container and runs it in the
background.

| Script | What it does |
|---|---|
| `inject_blocking.py <server> <idle\|active> <seconds> [waiters] [db]` | Postgres. The head blocker takes an advisory lock and 2 waiters queue behind it. With `idle` the head sits *idle in transaction*, which Numi may end in development. With `active` the head runs `pg_sleep`, which Numi must never end. |
| `inject_sqlserver_blocking.py <server> <idle\|active> <seconds> [waiters] [db]` | SQL Server. The same, using `sp_getapplock`. `idle` = a *sleeping* session with an open transaction; `active` = `WAITFOR DELAY`. |
| `inject_connections.py <server> <count> <seconds>` | Postgres. Holds N idle connections, which trips saturation. |
| `inject_sqlserver_connections.py <server> <count> <seconds>` | SQL Server. Holds N idle connections, which trips a connection spike against the baseline. |
| `session_alive.py <server> <session>` | Read-only: is that session still connected? |
| `mssql_fault_sessions.py <server>` | Read-only: which injected SQL Server sessions are still connected. |

Always include `sqlserver-dev-01` alongside the Postgres servers. The
blocking DMVs, the idle-head rules and `KILL` differ per dialect.

Every injection releases its locks and connections after `<seconds>`, even
if Numi never acts. Never point these scripts at production.

```bash
scripts/fault_injection/run.sh inject_blocking.py postgres-dev-02 idle 600 2 TestDatabase
scripts/fault_injection/run.sh inject_sqlserver_blocking.py sqlserver-dev-01 idle 600 2 AdventureWorks2019
```
