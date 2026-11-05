# Fault injection: a runaway CPU-bound query on a registered PostgreSQL or SQL
# Server. Runs inside numi-execution-1; prints no credentials. Reads only
# system catalogs / generate_series, writes nothing, uses one core (MAXDOP 1 /
# one backend) and stops itself after <seconds> (statement / query timeout).
#
#   python inject_runaway_query.py <server_id> <database> <seconds>
import sys
import time

import yaml

server_id, database, seconds = sys.argv[1], sys.argv[2], int(sys.argv[3])
creds = yaml.safe_load(open("/app/secrets/credentials/credentials.yaml"))["credentials"][server_id]
srv = next(s for s in yaml.safe_load(open("/app/config/servers.yaml"))["servers"] if s["id"] == server_id)
started = time.time()
try:
    if srv["platform"] == "sqlserver":
        import pyodbc

        opts = creds.get("options") or {}
        conn = pyodbc.connect(
            f"DRIVER={{{opts.get('driver', 'ODBC Driver 18 for SQL Server')}}};"
            f"SERVER={srv['host']},{srv['port']};DATABASE={database};"
            f"UID={creds['username']};PWD={creds['password']};"
            f"Encrypt={'yes' if opts.get('encrypt', True) else 'no'};"
            f"TrustServerCertificate={'yes' if opts.get('trust_server_certificate', False) else 'no'};"
            "APP=numi-fault-runaway;",
            timeout=10,
            autocommit=True,
        )
        conn.timeout = seconds
        print(f"runaway spid {conn.cursor().execute('SELECT @@SPID').fetchone()[0]} started", flush=True)
        conn.cursor().execute(
            "SELECT COUNT_BIG(*) FROM sys.all_objects a CROSS JOIN sys.all_objects b "
            "CROSS JOIN sys.all_objects c WHERE CHECKSUM(a.name, b.name, c.name) = 42 "
            "OPTION (MAXDOP 1) /* numi fault runaway report query */"
        )
    else:
        import psycopg

        conn = psycopg.connect(
            host=srv["host"], port=srv["port"], user=creds["username"], password=creds["password"],
            dbname=database, connect_timeout=10, autocommit=True,
            application_name="numi-fault-runaway",
            options=f"-c statement_timeout={seconds * 1000} -c max_parallel_workers_per_gather=0",
        )
        print(f"runaway pid {conn.info.backend_pid} started", flush=True)
        conn.execute(
            "select count(*) from generate_series(1, 20000000000) g "
            "where md5(g::text) like '000000%' /* numi fault runaway report query */"
        )
    print("finished on its own (unexpected)", flush=True)
except Exception as exc:  # noqa: BLE001 — the timeout, or Numi cancelling it
    print(f"ended after {time.time() - started:.0f}s: {type(exc).__name__}: {str(exc)[:120]}", flush=True)
print("done", flush=True)
