"""SQL Server adapter (spec §20, §48).

Uses DMVs (`sys.dm_exec_*`, `sys.dm_os_*`, `sys.dm_tran_*`,
`sys.dm_hadr_*`), Query Store catalog views where available, and
`sys.databases`/`sys.configurations` — never ad-hoc LLM-generated SQL.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from numi.execution.adapters.base import DatabaseAdapter


def _quote_ident(identifier: str) -> str:
    return "[" + identifier.replace("]", "]]") + "]"


# The latest scheduler-monitor sample (one a minute): SQL Server's own CPU
# share and the host's idle share. Plus the memory-grant queue and page life
# expectancy. (The `cpu_counter` in health() names a counter SQL Server
# doesn't have, so it was always NULL.)
_RESOURCE_SQL = """
    WITH latest AS (
        SELECT TOP (1) CONVERT(XML, record) AS x
        FROM sys.dm_os_ring_buffers
        WHERE ring_buffer_type = N'RING_BUFFER_SCHEDULER_MONITOR'
          AND record LIKE N'%<SystemHealth>%'
        ORDER BY [timestamp] DESC
    )
    SELECT
        (SELECT x.value('(//SystemHealth/ProcessUtilization)[1]', 'int') FROM latest) AS sql_cpu_percent,
        (SELECT x.value('(//SystemHealth/SystemIdle)[1]', 'int') FROM latest) AS system_idle_percent,
        (SELECT TOP (1) cntr_value FROM sys.dm_os_performance_counters
            WHERE counter_name = 'Memory Grants Pending' AND object_name LIKE '%Memory Manager%')
            AS memory_grants_pending,
        (SELECT TOP (1) cntr_value FROM sys.dm_os_performance_counters
            WHERE counter_name = 'Page life expectancy' AND object_name LIKE '%Buffer Manager%')
            AS page_life_expectancy
"""


class SQLServerAdapter(DatabaseAdapter):
    async def health(self) -> list[dict[str, Any]]:
        sql = """
            SELECT
                (SELECT COUNT(*) FROM sys.dm_exec_sessions WHERE is_user_process = 1) AS active_sessions,
                (SELECT cntr_value FROM sys.dm_os_performance_counters
                    WHERE counter_name = 'Processor Time' ) AS cpu_counter,
                (SELECT SUM(size) * 8 / 1024 FROM sys.master_files) AS total_size_mb,
                (SELECT DATEDIFF(SECOND, sqlserver_start_time, GETUTCDATE())
                    FROM sys.dm_os_sys_info) AS uptime_seconds
        """
        rows = await self._executor.fetch_all(sql)
        if rows:
            # CPU and memory pressure for the monitor (capability gap #3).
            # A separate query: if this login can't read the ring buffer,
            # health itself must still answer, or the server looks down.
            try:
                extra = await self._executor.fetch_all(_RESOURCE_SQL)
            except Exception:  # noqa: BLE001
                extra = []
            if extra:
                rows[0] = {**rows[0], **extra[0]}
        return rows

    async def version(self) -> list[dict[str, Any]]:
        return await self._executor.fetch_all(
            "SELECT @@VERSION AS version, SERVERPROPERTY('ProductVersion') AS product_version, "
            "SERVERPROPERTY('Edition') AS edition"
        )

    async def sessions(self) -> list[dict[str, Any]]:
        sql = """
            SELECT session_id, login_name, host_name, program_name, status,
                   cpu_time, memory_usage, last_request_start_time, login_time
            FROM sys.dm_exec_sessions
            WHERE is_user_process = 1
            ORDER BY last_request_start_time DESC
        """
        return await self._executor.fetch_all(sql)

    async def blocking(self) -> list[dict[str, Any]]:
        sql = """
            SELECT
                r.session_id AS blocked_session_id,
                r.blocking_session_id,
                r.wait_type, r.wait_time, r.wait_resource,
                t.text AS blocked_query_text,
                DB_NAME(r.database_id) AS database_name,
                r.wait_time / 1000 AS blocked_seconds,
                bs.status AS blocking_status,
                bs.open_transaction_count AS blocking_open_transactions,
                DATEDIFF(SECOND, bs.last_request_end_time, SYSDATETIME())
                    AS blocking_idle_seconds,
                CASE WHEN br.session_id IS NULL THEN 0 ELSE 1 END AS blocking_has_request,
                br.wait_type AS blocking_wait_type,
                bt.text AS blocking_query,
                (SELECT DATEDIFF(SECOND, MIN(tat.transaction_begin_time), SYSDATETIME())
                   FROM sys.dm_tran_session_transactions tst
                   JOIN sys.dm_tran_active_transactions tat
                     ON tat.transaction_id = tst.transaction_id
                  WHERE tst.session_id = r.blocking_session_id) AS blocking_xact_seconds
            FROM sys.dm_exec_requests r
            CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) t
            LEFT JOIN sys.dm_exec_sessions bs ON bs.session_id = r.blocking_session_id
            LEFT JOIN sys.dm_exec_requests br ON br.session_id = r.blocking_session_id
            LEFT JOIN sys.dm_exec_connections bc ON bc.session_id = r.blocking_session_id
            OUTER APPLY sys.dm_exec_sql_text(bc.most_recent_sql_handle) bt
            WHERE r.blocking_session_id != 0
        """
        return await self._executor.fetch_all(sql)

    async def deadlocks(self) -> list[dict[str, Any]]:
        """Recent deadlock reports from the `system_health` Extended Events
        session, newest first. Its event FILE keeps every report; its ring
        buffer is small and, on newer versions, often holds none. Found live:
        four real deadlocks on SQL Server 2025 minutes earlier, the ring
        buffer returned nothing, and Numi concluded there had been none. So
        the file is read first and the ring buffer is only the fallback (the
        files unreadable, or empty)."""
        file_sql = """
            SELECT TOP (20) deadlock_time, deadlock_graph
            FROM (
                SELECT CAST(event_data AS XML).value('(event/@timestamp)[1]', 'datetime2') AS deadlock_time,
                       CAST(event_data AS XML).query('(event/data/value/deadlock)[1]') AS deadlock_graph
                FROM sys.fn_xe_file_target_read_file('system_health*.xel', NULL, NULL, NULL)
                WHERE object_name = 'xml_deadlock_report'
            ) AS reports
            ORDER BY deadlock_time DESC
        """
        try:
            rows = await self._executor.fetch_all(file_sql)
        except Exception:  # noqa: BLE001 — no access to the files: the ring buffer may still have some
            rows = []
        if rows:
            return rows
        ring_sql = """
            SELECT TOP (20) xed.value('@timestamp', 'datetime2') AS deadlock_time,
                   xed.query('.') AS deadlock_graph
            FROM (
                SELECT CAST(target_data AS XML) AS target_data
                FROM sys.dm_xe_session_targets st
                JOIN sys.dm_xe_sessions s ON s.address = st.event_session_address
                WHERE s.name = 'system_health'
            ) AS data
            CROSS APPLY target_data.nodes('RingBufferTarget/event[@name="xml_deadlock_report"]')
                AS xed_table(xed)
            ORDER BY deadlock_time DESC
        """
        return await self._executor.fetch_all(ring_sql)

    async def running_queries(self) -> list[dict[str, Any]]:
        sql = """
            SELECT r.session_id, DB_NAME(r.database_id) AS database_name, r.status, r.command,
                   r.wait_type, r.wait_time, r.cpu_time, r.total_elapsed_time, t.text AS query_text
            FROM sys.dm_exec_requests r
            CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) t
            WHERE r.session_id > 50
            ORDER BY r.total_elapsed_time DESC
        """
        return await self._executor.fetch_all(sql)

    async def waits(self) -> list[dict[str, Any]]:
        sql = """
            SELECT wait_type, waiting_tasks_count, wait_time_ms, signal_wait_time_ms
            FROM sys.dm_os_wait_stats
            WHERE wait_time_ms > 0
            ORDER BY wait_time_ms DESC
        """
        return await self._executor.fetch_all(sql)

    async def query_plan(self, query_id: str) -> list[dict[str, Any]]:
        sql = """
            SELECT qsp.plan_id, qsp.query_plan, qsq.query_hash
            FROM sys.query_store_plan qsp
            JOIN sys.query_store_query qsq ON qsq.query_id = qsp.query_id
            WHERE qsq.query_id = %(query_id)s
        """
        return await self._executor.fetch_all(sql, {"query_id": query_id})

    async def top_queries(self, order_by: str, limit: int) -> list[dict[str, Any]]:
        order_column = {
            "cpu": "avg_cpu_time",
            "duration": "avg_duration",
            "reads": "avg_logical_io_reads",
            "writes": "avg_logical_io_writes",
            "executions": "count_executions",
        }.get(order_by, "avg_cpu_time")
        # One row per query, with its text: Query Store keeps runtime stats
        # per plan and interval, so they're weighted by executions across
        # all of them. The old join matched a plan id to a query id; found
        # live, it returned one query five times on one database and nothing
        # on another with 33 queries. RECOMPILE: with TOP as a parameter the
        # plan over these views took ~24 s even with no rows (0.2 s with it).
        sql = f"""
            WITH stats AS (
                SELECT p.query_id,
                       SUM(rs.count_executions) AS count_executions,
                       SUM(rs.avg_cpu_time * rs.count_executions)
                           / NULLIF(SUM(rs.count_executions), 0) AS avg_cpu_time,
                       SUM(rs.avg_duration * rs.count_executions)
                           / NULLIF(SUM(rs.count_executions), 0) AS avg_duration,
                       SUM(rs.avg_logical_io_reads * rs.count_executions)
                           / NULLIF(SUM(rs.count_executions), 0) AS avg_logical_io_reads,
                       SUM(rs.avg_logical_io_writes * rs.count_executions)
                           / NULLIF(SUM(rs.count_executions), 0) AS avg_logical_io_writes
                FROM sys.query_store_runtime_stats rs
                JOIN sys.query_store_plan p ON p.plan_id = rs.plan_id
                GROUP BY p.query_id
            )
            SELECT TOP (%(limit)s) s.query_id, LEFT(qt.query_sql_text, 300) AS query_text,
                   s.avg_cpu_time, s.avg_duration, s.avg_logical_io_reads,
                   s.avg_logical_io_writes, s.count_executions
            FROM stats s
            JOIN sys.query_store_query q ON q.query_id = s.query_id
            JOIN sys.query_store_query_text qt ON qt.query_text_id = q.query_text_id
            ORDER BY {order_column} DESC
            OPTION (RECOMPILE)
        """
        rows = await self._executor.fetch_all(sql, {"limit": limit})
        if rows:
            return rows
        # Nothing recorded can mean Query Store is off for this database
        # (live: the three largest on sqlserver-dev-01) — say so, rather
        # than let "no rows" read as "no slow queries".
        try:
            state = await self._executor.fetch_all(
                "SELECT actual_state_desc FROM sys.database_query_store_options"
            )
        except Exception:  # noqa: BLE001 — the (empty) answer stands without it
            return rows
        actual = str((state[0].get("actual_state_desc") if state else None) or "OFF").upper()
        if actual in ("READ_WRITE", "READ_ONLY"):
            return rows
        return [
            {
                "note": (
                    f"Query Store is {actual} for this database, so per-query statistics "
                    "aren't recorded here. Turn it on with ALTER DATABASE ... SET "
                    "QUERY_STORE = ON (a change for a DBA to make)."
                )
            }
        ]

    async def indexes(self, schema: str, table: str) -> list[dict[str, Any]]:
        # Key and included columns: without them "is the filtered column
        # indexed?" can't be answered (found live: a slow query filtering on
        # an unindexed column was left "not apparent"). Usage stats are
        # server-wide, so they're matched on this database too.
        sql = """
            SELECT i.name AS index_name, i.type_desc,
                   STRING_AGG(CASE WHEN ic.is_included_column = 0 THEN c.name END, ', ')
                       WITHIN GROUP (ORDER BY ic.key_ordinal) AS key_columns,
                   STRING_AGG(CASE WHEN ic.is_included_column = 1 THEN c.name END, ', ')
                       AS included_columns,
                   us.user_seeks, us.user_scans, us.user_lookups, us.user_updates
            FROM sys.indexes i
            JOIN sys.tables tb ON tb.object_id = i.object_id
            JOIN sys.schemas s ON s.schema_id = tb.schema_id
            LEFT JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
            LEFT JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
            LEFT JOIN sys.dm_db_index_usage_stats us
                ON us.database_id = DB_ID() AND us.object_id = i.object_id AND us.index_id = i.index_id
            WHERE s.name = %(schema)s AND tb.name = %(table)s
            GROUP BY i.name, i.type_desc, us.user_seeks, us.user_scans, us.user_lookups, us.user_updates
        """
        return await self._executor.fetch_all(sql, {"schema": schema, "table": table})

    async def statistics(self, schema: str, table: str) -> list[dict[str, Any]]:
        sql = """
            SELECT st.name AS statistics_name, sp.last_updated, sp.rows, sp.rows_sampled,
                   sp.modification_counter
            FROM sys.stats st
            JOIN sys.tables tb ON tb.object_id = st.object_id
            JOIN sys.schemas s ON s.schema_id = tb.schema_id
            CROSS APPLY sys.dm_db_stats_properties(st.object_id, st.stats_id) sp
            WHERE s.name = %(schema)s AND tb.name = %(table)s
        """
        return await self._executor.fetch_all(sql, {"schema": schema, "table": table})

    async def tables(self) -> list[dict[str, Any]]:
        sql = """
            SELECT s.name AS schema_name, t.name AS table_name, p.rows AS row_estimate
            FROM sys.tables t
            JOIN sys.schemas s ON s.schema_id = t.schema_id
            JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0, 1)
            ORDER BY s.name, t.name
        """
        return await self._executor.fetch_all(sql)

    async def security_checks(self) -> list[dict[str, Any]]:
        from numi.execution.adapters.security_checks import sqlserver_checks

        return await sqlserver_checks(self._executor.fetch_all)

    async def maintenance_candidates(self) -> list[dict[str, Any]]:
        # Per table: statistics whose modification counter is 20%+ of the
        # rows (the worst statistic on the table counts). Per index: 30%+
        # fragmented and at least 1000 pages (smaller indexes aren't worth
        # rebuilding). LIMITED mode is the cheapest physical-stats scan.
        sql = """
            SELECT * FROM (
                SELECT TOP (20) 'stale_statistics' AS candidate, s.name AS schema_name,
                       t.name AS table_name, CAST(NULL AS sysname) AS index_name,
                       MAX(sp.rows) AS row_count,
                       MAX(CAST(100.0 * sp.modification_counter / NULLIF(sp.rows, 0)
                           AS DECIMAL(9, 1))) AS modified_pct,
                       MIN(sp.last_updated) AS last_updated,
                       CAST(NULL AS FLOAT) AS fragmentation_pct, CAST(NULL AS BIGINT) AS page_count
                FROM sys.stats st
                JOIN sys.tables t ON t.object_id = st.object_id AND t.is_ms_shipped = 0
                JOIN sys.schemas s ON s.schema_id = t.schema_id
                CROSS APPLY sys.dm_db_stats_properties(st.object_id, st.stats_id) sp
                WHERE sp.rows >= 1000 AND sp.modification_counter >= 0.2 * sp.rows
                GROUP BY s.name, t.name
                ORDER BY MAX(1.0 * sp.modification_counter / NULLIF(sp.rows, 0)) DESC
            ) stale
            UNION ALL
            SELECT * FROM (
                SELECT TOP (20) 'fragmented_index' AS candidate, s.name AS schema_name,
                       t.name AS table_name, i.name AS index_name,
                       CAST(NULL AS BIGINT) AS row_count, CAST(NULL AS DECIMAL(9, 1)) AS modified_pct,
                       CAST(NULL AS DATETIME2) AS last_updated,
                       ps.avg_fragmentation_in_percent AS fragmentation_pct,
                       ps.page_count AS page_count
                FROM sys.dm_db_index_physical_stats(DB_ID(), NULL, NULL, NULL, 'LIMITED') ps
                JOIN sys.indexes i ON i.object_id = ps.object_id AND i.index_id = ps.index_id
                JOIN sys.tables t ON t.object_id = ps.object_id AND t.is_ms_shipped = 0
                JOIN sys.schemas s ON s.schema_id = t.schema_id
                WHERE ps.index_id > 0 AND i.name IS NOT NULL
                  AND ps.alloc_unit_type_desc = 'IN_ROW_DATA'
                  AND ps.page_count >= 1000 AND ps.avg_fragmentation_in_percent >= 30
                ORDER BY ps.avg_fragmentation_in_percent * ps.page_count DESC
            ) fragmented
        """
        return await self._executor.fetch_all(sql)

    async def storage(self) -> list[dict[str, Any]]:
        # sys.master_files is ALREADY a cluster-wide catalog view — every
        # data/log file for every database on the instance. The old
        # `WHERE database_id = DB_ID()` was the artificial restriction;
        # removed, and sys.databases joined in so each row names its
        # database (sys.master_files only carries the numeric database_id).
        sql = """
            SELECT d.name AS database_name, mf.name AS file_name, mf.type_desc,
                   mf.size * 8 / 1024 AS size_mb, mf.max_size, mf.growth
            FROM sys.master_files mf
            JOIN sys.databases d ON d.database_id = mf.database_id
        """
        return await self._executor.fetch_all(sql)

    async def transaction_log(self) -> list[dict[str, Any]]:
        sql = "SELECT * FROM sys.dm_db_log_space_usage"
        return await self._executor.fetch_all(sql)

    async def replication(self) -> list[dict[str, Any]]:
        sql = """
            SELECT ag.name AS availability_group, drs.database_id,
                   drs.synchronization_state_desc, drs.is_suspended, drs.log_send_queue_size
            FROM sys.dm_hadr_database_replica_states drs
            JOIN sys.availability_groups ag ON ag.group_id = drs.group_id
        """
        return await self._executor.fetch_all(sql)

    async def backups(self) -> list[dict[str, Any]]:
        sql = """
            SELECT TOP (20) database_name, backup_start_date, backup_finish_date,
                   type, is_copy_only
            FROM msdb.dbo.backupset
            ORDER BY backup_start_date DESC
        """
        return await self._executor.fetch_all(sql)

    async def configuration(self) -> list[dict[str, Any]]:
        # `value` / `value_in_use` are sql_variant — cast so the ODBC layer
        # can decode them.
        sql = (
            "SELECT name, CAST(value AS NVARCHAR(4000)) AS value, "
            "CAST(value_in_use AS NVARCHAR(4000)) AS value_in_use, description "
            "FROM sys.configurations ORDER BY name"
        )
        return await self._executor.fetch_all(sql)

    async def error_logs(self, since_minutes: int, limit: int) -> list[dict[str, Any]]:
        sql = """
            EXEC sys.xp_readerrorlog 0, 1, NULL, NULL,
                 %(since)s, NULL, N'desc'
        """
        # xp_readerrorlog's start_time/end_time parameters are NOT a SQL
        # datetime/datetime2 type despite what the proc signature suggests —
        # it's an extended stored procedure that parses this argument as
        # text internally. Binding a native Python `datetime` (which pyodbc
        # sends as SQL_TYPE_TIMESTAMP) fails with "The format for the date
        # filter is incorrect" (live-verified against sqlserver-dev-01); it
        # wants an unambiguous 'YYYY-MM-DD HH:MM:SS' *string*, one of the
        # formats the engine's own error message documents. Passing the raw
        # `since_minutes` int (the original bug) failed even earlier, with
        # "Invalid Parameter Type" — this was never a valid start_time at
        # all, integer or otherwise.
        since = (datetime.now(UTC) - timedelta(minutes=since_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        # xp_readerrorlog does not support a row-limit parameter directly;
        # the Gateway's Data Policy Layer enforces `limit` on the returned
        # rows regardless of what the engine returns.
        return await self._executor.fetch_all(sql, {"since": since})

    # --- controlled write operations ------------------------------------------

    async def cancel_query(self, session_id: str, reason: str) -> dict[str, Any]:
        result = await self._executor.execute(f"KILL {int(session_id)}")
        return {"cancelled": True, "session_id": session_id, **result}

    async def kill_session(self, session_id: str, reason: str) -> dict[str, Any]:
        result = await self._executor.execute(f"KILL {int(session_id)}")
        return {"terminated": True, "session_id": session_id, **result}

    async def update_statistics(self, schema: str, table: str) -> dict[str, Any]:
        sql = f"UPDATE STATISTICS {_quote_ident(schema)}.{_quote_ident(table)}"
        result = await self._executor.execute(sql)
        return {"updated": True, "schema": schema, "table": table, **result}

    async def _execute_preferring_online(
        self, online_sql: str, offline_sql: str
    ) -> tuple[dict[str, Any], bool]:
        """Run the ONLINE form; only if the server says online index
        operations aren't available in its edition (error 1712 — anything
        below Enterprise/Developer), run the offline form instead. Returns
        (result, ran_online). Verified live: create_index failed outright on
        a non-Enterprise dev server with "Online index operations can only
        be performed in Enterprise edition" — every create/rebuild was
        impossible there. The fallback is reported, never silent: an offline
        build locks the table for its duration. Safe to retry on the same
        connection — SQLServerQueryExecutor runs in autocommit."""
        try:
            return await self._executor.execute(online_sql), True
        except Exception as exc:  # noqa: BLE001 — re-raised unless it's exactly 1712
            message = str(exc).lower()
            if "1712" not in message and "online index operations can only be performed" not in message:
                raise
            return await self._executor.execute(offline_sql), False

    async def create_index(
        self, schema: str, table: str, columns: list[str], name: str, unique: bool
    ) -> dict[str, Any]:
        unique_kw = "UNIQUE " if unique else ""
        cols = ", ".join(_quote_ident(c) for c in columns)
        sql = (
            f"CREATE {unique_kw}NONCLUSTERED INDEX {_quote_ident(name)} "
            f"ON {_quote_ident(schema)}.{_quote_ident(table)} ({cols})"
        )
        result, online = await self._execute_preferring_online(f"{sql} WITH (ONLINE = ON)", sql)
        return {"created": True, "index_name": name, "online": online, **result}

    async def rebuild_index(self, schema: str, table: str, index_name: str) -> dict[str, Any]:
        sql = (
            f"ALTER INDEX {_quote_ident(index_name)} "
            f"ON {_quote_ident(schema)}.{_quote_ident(table)} REBUILD"
        )
        result, online = await self._execute_preferring_online(f"{sql} WITH (ONLINE = ON)", sql)
        return {"rebuilt": True, "index_name": index_name, "online": online, **result}

    async def modify_configuration(self, parameter: str, value: str) -> dict[str, Any]:
        result = await self._executor.execute(
            f"EXEC sp_configure {_quote_ident_literal(parameter)}, %(value)s; RECONFIGURE",
            {"value": value},
        )
        return {"parameter": parameter, "value": value, **result}

    async def execute_readonly_sql(self, validated_sql: str) -> list[dict[str, Any]]:
        # `validated_sql` has already been parsed, restricted to a single
        # SELECT, denylist-checked, and row-capped by the Gateway's
        # `sql_validator` — this adapter just runs it as ordinary read SQL.
        return await self._executor.fetch_all(validated_sql)

    async def restart_instance(self) -> dict[str, Any]:
        raise NotImplementedError(
            "restart_instance requires an out-of-band infrastructure action "
            "(e.g. SQL Server Agent job, Windows service control, or cloud-managed "
            "instance API), not a T-SQL statement; wire this to your platform's "
            "instance-management API."
        )

    async def failover(self, target_instance: str) -> dict[str, Any]:
        raise NotImplementedError(
            "failover must target a specific, inventory-resolved Availability Group and "
            "is intentionally not auto-executed from generic adapter code; wire this to "
            "your platform's Always On failover runbook/API."
        )


def _quote_ident_literal(name: str) -> str:
    """sp_configure takes its parameter name as a string literal, not an
    identifier — quote as a T-SQL string literal, escaping embedded quotes."""
    return "'" + name.replace("'", "''") + "'"
