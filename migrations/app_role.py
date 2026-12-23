"""The login the Gateway uses on the control database, set up after each
migration by the login that owns the schema.

It can't change the schema, and it can only add to the history tables: a
compromised Gateway can't rewrite or delete the audit trail. The one exception
is `audit_events`' hash chain columns, which the sealer fills in
(gateway.domain.audit_chain). Rerunning this picks up new tables and a new
password from secrets/app_db_password.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import asyncpg
from sqlalchemy.engine import make_url

from numi.common.config import Settings

ROLE = "numi_app"
PASSWORD_FILE = Path(os.environ.get("APP_DB_PASSWORD_FILE", "/run/secrets/app_db_password"))
APPEND_ONLY = {
    "approval_events",
    "audit_events",
    "incident_events",
    "investigation_events",
    "llm_decision_events",
    "security_events",
}
SEAL_COLUMNS = ("seq", "prev_hash", "row_hash")
READ_ONLY = {"alembic_version"}


def grants(table: str, quoted: str) -> list[str]:
    """What the role gets on one table, after everything's been revoked."""
    if table in READ_ONLY:
        rights = ["SELECT"]
    elif table in APPEND_ONLY:
        rights = ["SELECT", "INSERT"]
    else:
        rights = ["SELECT", "INSERT", "UPDATE", "DELETE"]
    statements = [f"GRANT {', '.join(rights)} ON {quoted} TO {ROLE}"]
    if table == "audit_events":
        statements.append(f"GRANT UPDATE ({', '.join(SEAL_COLUMNS)}) ON {quoted} TO {ROLE}")
    return statements


async def main() -> None:
    app_password = PASSWORD_FILE.read_text(encoding="utf-8").strip()
    url = make_url(Settings().control_db_url)
    conn = await asyncpg.connect(
        host=url.host,
        port=url.port or 5432,
        user=url.username,
        password=url.password,
        database=url.database,
    )
    try:
        async with conn.transaction():
            password = await conn.fetchval("SELECT quote_literal($1)", app_password)
            exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", ROLE)
            # Only a superuser may repeat NOSUPERUSER on an existing role.
            verb = f"ALTER ROLE {ROLE}" if exists else (
                f"CREATE ROLE {ROLE} NOSUPERUSER NOCREATEDB NOCREATEROLE"
            )
            await conn.execute(f"{verb} LOGIN PASSWORD {password}")
            database = await conn.fetchval("SELECT quote_ident(current_database())")
            await conn.execute(f"GRANT CONNECT ON DATABASE {database} TO {ROLE}")
            await conn.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
            await conn.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {ROLE}")
            tables = await conn.fetch(
                "SELECT tablename, quote_ident(tablename) AS quoted "
                "FROM pg_tables WHERE schemaname = 'public'"
            )
            for table in tables:
                await conn.execute(f"REVOKE ALL ON {table['quoted']} FROM {ROLE}")
                for statement in grants(table["tablename"], table["quoted"]):
                    await conn.execute(statement)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
