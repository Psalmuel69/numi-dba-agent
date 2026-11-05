# Fault injection for the maintenance workflow: create a scratch table with
# stale statistics (and, on SQL Server, a fragmented index) on a registered
# server, or drop them again. Runs inside numi-execution-1; prints no
# credentials. Only ever touches tables named numi_maint_*.
#
#   python setup_maintenance_test.py <server_id> <database> <create|drop>
import sys

import yaml

server_id, database, mode = sys.argv[1], sys.argv[2], sys.argv[3]
creds = yaml.safe_load(open("/app/secrets/credentials/credentials.yaml"))["credentials"][server_id]
srv = next(s for s in yaml.safe_load(open("/app/config/servers.yaml"))["servers"] if s["id"] == server_id)

if srv["platform"] == "postgresql":
    import psycopg

    with psycopg.connect(
        host=srv["host"],
        port=srv["port"],
        user=creds["username"],
        password=creds["password"],
        dbname=database,
        connect_timeout=10,
        autocommit=True,
    ) as c:
        c.execute("drop table if exists public.numi_maint_test")
        if mode == "create":
            c.execute(
                "create table public.numi_maint_test (id int primary key, name text) "
                "with (autovacuum_enabled = false)"
            )
            c.execute(
                "insert into public.numi_maint_test select g, 'row ' || g from generate_series(1, 10000) g"
            )
            c.execute("analyze public.numi_maint_test")
            c.execute("update public.numi_maint_test set name = name || ' x' where id % 5 < 2")  # 40%
            print("postgres: numi_maint_test created, 40% of rows modified since ANALYZE", flush=True)
        else:
            print("postgres: numi_maint_test dropped", flush=True)
else:
    import pyodbc

    opts = creds.get("options") or {}
    conn = pyodbc.connect(
        f"DRIVER={{{opts.get('driver', 'ODBC Driver 18 for SQL Server')}}};"
        f"SERVER={srv['host']},{srv['port']};DATABASE={database};"
        f"UID={creds['username']};PWD={creds['password']};"
        f"Encrypt={'yes' if opts.get('encrypt', True) else 'no'};"
        f"TrustServerCertificate={'yes' if opts.get('trust_server_certificate', False) else 'no'};",
        timeout=10,
        autocommit=True,
    )
    cur = conn.cursor()
    cur.execute("DROP TABLE IF EXISTS dbo.numi_maint_test; DROP TABLE IF EXISTS dbo.numi_maint_frag;")
    if mode == "create":
        cur.execute("CREATE TABLE dbo.numi_maint_test (id INT PRIMARY KEY, name NVARCHAR(100))")
        cur.execute(
            "INSERT INTO dbo.numi_maint_test (id, name) "
            "SELECT TOP (10000) ROW_NUMBER() OVER (ORDER BY (SELECT NULL)), N'row' "
            "FROM sys.all_objects a CROSS JOIN sys.all_objects b"
        )
        cur.execute("UPDATE STATISTICS dbo.numi_maint_test WITH FULLSCAN")
        cur.execute("UPDATE dbo.numi_maint_test SET name = name + N' x' WHERE id % 5 < 2")  # 40%
        cur.execute(
            "CREATE TABLE dbo.numi_maint_frag (id UNIQUEIDENTIFIER NOT NULL DEFAULT NEWID() "
            "CONSTRAINT PK_numi_maint_frag PRIMARY KEY CLUSTERED, pad CHAR(400) NOT NULL DEFAULT 'x')"
        )
        for _ in range(30):  # random GUID inserts split pages all over the index
            cur.execute(
                "INSERT INTO dbo.numi_maint_frag (pad) SELECT TOP (1000) 'x' "
                "FROM sys.all_objects a CROSS JOIN sys.all_objects b"
            )
        frag = cur.execute(
            "SELECT CAST(avg_fragmentation_in_percent AS INT), page_count FROM "
            "sys.dm_db_index_physical_stats(DB_ID(), OBJECT_ID('dbo.numi_maint_frag'), 1, NULL, 'LIMITED')"
        ).fetchone()
        print(
            "sqlserver: numi_maint_test stale (40% modified); "
            f"numi_maint_frag {frag[0]}% fragmented over {frag[1]} pages",
            flush=True,
        )
    else:
        print("sqlserver: numi_maint_test / numi_maint_frag dropped", flush=True)
