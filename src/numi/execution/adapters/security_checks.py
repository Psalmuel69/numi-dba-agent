"""Read-only security and compliance checks, one row per check (capability
gap #2).

Asked "is xp_cmdshell enabled, is sa enabled, who has sysadmin, is TDE on",
Numi had no way to read logins, roles, encryption or audit settings on any
engine. Each adapter's `security_checks()` runs a set of small, read-only
queries and reports every check as a row:

    {"area", "check", "status", "detail"}

`status` is PASS / WARN / FAIL / INFO, or UNKNOWN when Numi's login can't
see that information (a check never fails the whole tool). Nothing here
changes anything; remediation is for a DBA, under the usual approvals.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

Row = dict[str, Any]
Fetch = Callable[[str], Awaitable[list[dict[str, Any]]]]


def check_row(area: str, check: str, status: str, detail: str) -> Row:
    return {"area": area, "check": check, "status": status, "detail": detail}


async def run_check(rows: list[Row], area: str, check: str, fn: Callable[[], Awaitable[Row]]) -> None:
    try:
        rows.append(await fn())
    except Exception:  # noqa: BLE001 — usually a permission; the other checks still run
        rows.append(check_row(area, check, "UNKNOWN", "not visible to Numi's login"))


def names(rows: list[dict[str, Any]], key: str, limit: int = 10) -> str:
    values = [str(r.get(key)) for r in rows if r.get(key) is not None]
    extra = f" (+{len(values) - limit} more)" if len(values) > limit else ""
    return ", ".join(values[:limit]) + extra


# --- SQL Server ------------------------------------------------------------------

_SQLSERVER_SURFACE = (
    ("xp_cmdshell", "FAIL", "lets T-SQL run operating-system commands"),
    ("Ole Automation Procedures", "WARN", "lets T-SQL create COM objects"),
    ("Ad Hoc Distributed Queries", "WARN", "allows OPENROWSET/OPENDATASOURCE to other servers"),
    ("clr enabled", "WARN", "allows .NET assemblies in the database engine"),
    ("cross db ownership chaining", "WARN", "lets ownership chains cross databases"),
)


async def sqlserver_checks(fetch: Fetch) -> list[Row]:
    rows: list[Row] = []

    async def surface() -> list[Row]:
        found = {
            str(r["name"]).lower(): int(r["value_in_use"])
            for r in await fetch(
                "SELECT name, CAST(value_in_use AS INT) AS value_in_use FROM sys.configurations"
            )
        }
        out = []
        for option, severity, why in _SQLSERVER_SURFACE:
            value = found.get(option.lower())
            if value is None:
                continue
            out.append(
                check_row(
                    "surface area",
                    option,
                    severity if value else "PASS",
                    f"enabled — {why}" if value else "disabled",
                )
            )
        return out

    try:
        rows.extend(await surface())
    except Exception:  # noqa: BLE001
        rows.append(check_row("surface area", "server options", "UNKNOWN", "not visible to Numi's login"))

    async def auth_mode() -> Row:
        [r] = await fetch("SELECT CAST(SERVERPROPERTY('IsIntegratedSecurityOnly') AS INT) AS windows_only")
        if int(r["windows_only"] or 0):
            return check_row("authentication", "authentication mode", "PASS", "Windows authentication only")
        return check_row(
            "authentication",
            "authentication mode",
            "WARN",
            "mixed mode: SQL logins with passwords are allowed",
        )

    async def sa_login() -> Row:
        found = await fetch(
            "SELECT name, CAST(is_disabled AS INT) AS is_disabled FROM sys.server_principals WHERE sid = 0x01"
        )
        if not found:
            return check_row("authentication", "sa login", "UNKNOWN", "not visible to Numi's login")
        name, disabled = found[0]["name"], int(found[0]["is_disabled"])
        renamed = "" if str(name).lower() == "sa" else f" (renamed to {name})"
        if disabled:
            return check_row("authentication", "sa login", "PASS", f"disabled{renamed}")
        return check_row(
            "authentication", "sa login", "FAIL", f"enabled{renamed}: disable it and use named logins"
        )

    async def sysadmins() -> Row:
        found = await fetch(
            "SELECT p.name, p.type_desc FROM sys.server_role_members rm "
            "JOIN sys.server_principals r ON r.principal_id = rm.role_principal_id "
            "JOIN sys.server_principals p ON p.principal_id = rm.member_principal_id "
            "WHERE r.name = 'sysadmin' AND p.is_disabled = 0 ORDER BY p.name"
        )
        sql_logins = [r for r in found if str(r.get("type_desc")) == "SQL_LOGIN"]
        status = "WARN" if len(found) > 3 else "INFO"
        detail = f"{len(found)} enabled member(s): {names(found, 'name')}"
        if sql_logins:
            detail += f"; {len(sql_logins)} of them SQL logins"
        return check_row("privileged access", "sysadmin members", status, detail)

    async def password_policy() -> Row:
        found = await fetch(
            "SELECT name FROM sys.sql_logins WHERE is_disabled = 0 AND is_policy_checked = 0 ORDER BY name"
        )
        if not found:
            return check_row(
                "authentication", "password policy", "PASS", "every enabled SQL login enforces it"
            )
        return check_row(
            "authentication",
            "password policy",
            "WARN",
            f"{len(found)} enabled SQL login(s) skip the Windows password policy: {names(found, 'name')}",
        )

    async def tde() -> Row:
        found = await fetch(
            "SELECT name, CAST(is_encrypted AS INT) AS is_encrypted FROM sys.databases "
            "WHERE database_id > 4 ORDER BY name"
        )
        plain = [r for r in found if not int(r["is_encrypted"] or 0)]
        if not found:
            return check_row("encryption", "TDE", "INFO", "no user databases")
        if not plain:
            return check_row("encryption", "TDE", "PASS", f"all {len(found)} user database(s) encrypted")
        return check_row(
            "encryption",
            "TDE",
            "WARN",
            f"{len(plain)} of {len(found)} user database(s) not encrypted at rest: {names(plain, 'name')}",
        )

    async def audit() -> Row:
        [r] = await fetch("SELECT COUNT(*) AS enabled FROM sys.server_audits WHERE is_state_enabled = 1")
        if int(r["enabled"] or 0):
            return check_row("auditing", "server audit", "PASS", f"{r['enabled']} server audit(s) enabled")
        return check_row("auditing", "server audit", "WARN", "no server audit is enabled")

    async def backups() -> Row:
        found = await fetch(
            "SELECT d.name, MAX(b.backup_finish_date) AS last_full FROM sys.databases d "
            "LEFT JOIN msdb.dbo.backupset b ON b.database_name = d.name AND b.type = 'D' "
            "WHERE d.database_id > 4 GROUP BY d.name ORDER BY d.name"
        )
        stale = [r for r in found if r["last_full"] is None]
        old = await fetch(
            "SELECT d.name FROM sys.databases d WHERE d.database_id > 4 AND NOT EXISTS ("
            "SELECT 1 FROM msdb.dbo.backupset b WHERE b.database_name = d.name AND b.type = 'D' "
            "AND b.backup_finish_date > DATEADD(DAY, -7, GETDATE()))"
        )
        if not old:
            return check_row(
                "backups",
                "full backups",
                "PASS",
                "every user database has a full backup from the last 7 days",
            )
        never = f"; never backed up: {names(stale, 'name')}" if stale else ""
        return check_row(
            "backups",
            "full backups",
            "WARN",
            f"{len(old)} user database(s) without a full backup in the last 7 days: "
            f"{names(old, 'name')}{never}",
        )

    async def version() -> Row:
        [r] = await fetch(
            "SELECT CAST(SERVERPROPERTY('ProductVersion') AS NVARCHAR(128)) AS version, "
            "CAST(SERVERPROPERTY('ProductLevel') AS NVARCHAR(128)) AS level, "
            "CAST(SERVERPROPERTY('ProductUpdateLevel') AS NVARCHAR(128)) AS update_level"
        )
        detail = f"{r['version']} {r['level']}" + (f" {r['update_level']}" if r.get("update_level") else "")
        return check_row(
            "patching", "version", "INFO", detail + " — compare with the latest cumulative update"
        )

    for area, check, fn in (
        ("authentication", "authentication mode", auth_mode),
        ("authentication", "sa login", sa_login),
        ("privileged access", "sysadmin members", sysadmins),
        ("authentication", "password policy", password_policy),
        ("encryption", "TDE", tde),
        ("auditing", "server audit", audit),
        ("backups", "full backups", backups),
        ("patching", "version", version),
    ):
        await run_check(rows, area, check, fn)
    return rows


# --- PostgreSQL ---------------------------------------------------------------------


async def postgresql_checks(fetch: Fetch) -> list[Row]:
    rows: list[Row] = []

    async def setting(name: str) -> str | None:
        found = await fetch(f"select setting from pg_settings where name = '{name}'")
        return str(found[0]["setting"]) if found else None

    async def superusers() -> Row:
        found = await fetch("select rolname from pg_roles where rolsuper and rolcanlogin order by rolname")
        status = "WARN" if len(found) > 2 else "INFO"
        return check_row(
            "privileged access",
            "superusers",
            status,
            f"{len(found)} login role(s): {names(found, 'rolname')}",
        )

    async def elevated() -> Row:
        found = await fetch(
            "select rolname from pg_roles where rolcanlogin and not rolsuper "
            "and (rolcreaterole or rolbypassrls) order by rolname"
        )
        if not found:
            return check_row(
                "privileged access", "CREATEROLE / BYPASSRLS", "PASS", "no other login role has them"
            )
        return check_row(
            "privileged access",
            "CREATEROLE / BYPASSRLS",
            "INFO",
            f"{len(found)} login role(s) can create roles or bypass row security: {names(found, 'rolname')}",
        )

    async def ssl() -> Row:
        value = await setting("ssl")
        if value == "on":
            return check_row("encryption", "SSL", "PASS", "SSL is enabled")
        return check_row("encryption", "SSL", "WARN", "SSL is off: connections are unencrypted")

    async def password_encryption() -> Row:
        value = await setting("password_encryption")
        if value and "scram" in value:
            return check_row("authentication", "password hashing", "PASS", value)
        return check_row("authentication", "password hashing", "WARN", f"{value}: use scram-sha-256")

    async def audit() -> Row:
        found = await fetch("select extname from pg_extension where extname = 'pgaudit'")
        if found:
            return check_row("auditing", "pgaudit", "PASS", "pgaudit is installed")
        return check_row("auditing", "pgaudit", "WARN", "pgaudit is not installed in this database")

    async def connection_logging() -> Row:
        on = [n for n in ("log_connections", "log_disconnections") if await setting(n) == "on"]
        if len(on) == 2:
            return check_row(
                "auditing", "connection logging", "PASS", "connections and disconnections are logged"
            )
        return check_row(
            "auditing",
            "connection logging",
            "INFO",
            f"logged: {', '.join(on) or 'neither connections nor disconnections'}",
        )

    async def public_schema() -> Row:
        [r] = await fetch("select has_schema_privilege('public', 'public', 'CREATE') as can_create")
        if r["can_create"]:
            return check_row(
                "privileged access",
                "public schema",
                "WARN",
                "every role can create objects in schema public: REVOKE CREATE ON SCHEMA public FROM PUBLIC",
            )
        return check_row("privileged access", "public schema", "PASS", "PUBLIC can't create objects in it")

    async def archiving() -> Row:
        value = await setting("archive_mode")
        if value in ("on", "always"):
            return check_row("backups", "WAL archiving", "PASS", f"archive_mode = {value}")
        return check_row(
            "backups",
            "WAL archiving",
            "WARN",
            "archive_mode is off: point-in-time recovery needs backups taken outside the database",
        )

    async def checksums() -> Row:
        value = await setting("data_checksums")
        status = "PASS" if value == "on" else "INFO"
        return check_row("integrity", "data checksums", status, f"data_checksums = {value}")

    async def version() -> Row:
        value = await setting("server_version")
        return check_row("patching", "version", "INFO", f"{value} — compare with the latest minor release")

    for area, check, fn in (
        ("privileged access", "superusers", superusers),
        ("privileged access", "CREATEROLE / BYPASSRLS", elevated),
        ("privileged access", "public schema", public_schema),
        ("authentication", "password hashing", password_encryption),
        ("encryption", "SSL", ssl),
        ("auditing", "pgaudit", audit),
        ("auditing", "connection logging", connection_logging),
        ("backups", "WAL archiving", archiving),
        ("integrity", "data checksums", checksums),
        ("patching", "version", version),
    ):
        await run_check(rows, area, check, fn)
    return rows


# --- MySQL / MariaDB --------------------------------------------------------------------


async def mysql_checks(fetch: Fetch) -> list[Row]:
    rows: list[Row] = []
    variables: dict[str, str] = {}
    try:
        for r in await fetch("SHOW GLOBAL VARIABLES"):
            variables[str(r.get("Variable_name") or r.get("variable_name")).lower()] = str(
                r.get("Value") if r.get("Value") is not None else r.get("value")
            )
    except Exception:  # noqa: BLE001
        return [check_row("configuration", "server variables", "UNKNOWN", "not visible to Numi's login")]

    def flag(name: str) -> str:
        return variables.get(name, "").upper()

    rows.append(
        check_row("encryption", "require_secure_transport", "PASS", "ON")
        if flag("require_secure_transport") == "ON"
        else check_row(
            "encryption", "require_secure_transport", "WARN", "OFF: unencrypted connections are accepted"
        )
    )
    rows.append(
        check_row("surface area", "local_infile", "WARN", "ON: clients can load local files into tables")
        if flag("local_infile") == "ON"
        else check_row("surface area", "local_infile", "PASS", "OFF")
    )
    plugin = variables.get("default_authentication_plugin", "")
    if plugin:
        rows.append(
            check_row(
                "authentication", "authentication plugin", "WARN", f"{plugin}: prefer caching_sha2_password"
            )
            if plugin == "mysql_native_password"
            else check_row("authentication", "authentication plugin", "PASS", plugin)
        )
    has_audit = any(k.startswith(("audit_log", "server_audit")) for k in variables)
    rows.append(
        check_row("auditing", "audit plugin", "PASS", "an audit plugin is loaded")
        if has_audit
        else check_row("auditing", "audit plugin", "WARN", "no audit plugin is loaded")
    )
    rows.append(check_row("patching", "version", "INFO", variables.get("version", "unknown")))
    return rows
