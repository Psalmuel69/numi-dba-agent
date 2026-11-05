# Fault injection: real deadlocks on a registered PostgreSQL or SQL Server.
# Runs inside numi-execution-1; prints no credentials. Touches only a scratch
# table it creates and drops (numi_fault_dl).
#
#   python inject_deadlocks.py <server_id> <database> <count>
#
# Each round, two sessions update rows 1 and 2 in opposite orders; the engine
# picks a victim (SQL Server 1205 / Postgres "deadlock detected").
import sys
import threading
import time

import yaml

server_id, database, count = sys.argv[1], sys.argv[2], int(sys.argv[3])
creds = yaml.safe_load(open("/app/secrets/credentials/credentials.yaml"))["credentials"][server_id]
srv = next(s for s in yaml.safe_load(open("/app/config/servers.yaml"))["servers"] if s["id"] == server_id)
sqlserver = srv["platform"] == "sqlserver"
TABLE = "dbo.numi_fault_dl" if sqlserver else "public.numi_fault_dl"


def connect(autocommit=False):
    if sqlserver:
        import pyodbc

        opts = creds.get("options") or {}
        conn = pyodbc.connect(
            f"DRIVER={{{opts.get('driver', 'ODBC Driver 18 for SQL Server')}}};"
            f"SERVER={srv['host']},{srv['port']};DATABASE={database};"
            f"UID={creds['username']};PWD={creds['password']};"
            f"Encrypt={'yes' if opts.get('encrypt', True) else 'no'};"
            f"TrustServerCertificate={'yes' if opts.get('trust_server_certificate', False) else 'no'};"
            "APP=numi-fault-deadlock;",
            timeout=10,
            autocommit=autocommit,
        )
        conn.timeout = 60
        return conn
    import psycopg

    return psycopg.connect(
        host=srv["host"], port=srv["port"], user=creds["username"], password=creds["password"],
        dbname=database, connect_timeout=10, autocommit=autocommit,
        application_name="numi-fault-deadlock",
    )


def execute(conn, sql):
    (conn.cursor() if sqlserver else conn).execute(sql)


setup = connect(autocommit=True)
if sqlserver:
    execute(
        setup,
        f"IF OBJECT_ID('{TABLE}') IS NOT NULL DROP TABLE {TABLE}; "
        f"CREATE TABLE {TABLE} (id INT PRIMARY KEY, v INT); INSERT INTO {TABLE} VALUES (1, 0), (2, 0);",
    )
else:
    execute(setup, f"drop table if exists {TABLE}")
    execute(setup, f"create table {TABLE} (id int primary key, v int)")
    execute(setup, f"insert into {TABLE} values (1, 0), (2, 0)")

victims = 0
lock = threading.Lock()


def worker(first, second):
    global victims
    conn = connect()
    try:
        execute(conn, f"UPDATE {TABLE} SET v = v + 1 WHERE id = {first} /* numi fault deadlock */")
        time.sleep(1.5)
        execute(conn, f"UPDATE {TABLE} SET v = v + 1 WHERE id = {second} /* numi fault deadlock */")
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        if "deadlock" in str(exc).lower() or "1205" in str(exc):
            with lock:
                victims += 1
        conn.rollback()
    finally:
        conn.close()


for _ in range(count):
    a = threading.Thread(target=worker, args=(1, 2))
    b = threading.Thread(target=worker, args=(2, 1))
    a.start(); b.start(); a.join(); b.join()  # noqa: E702
    time.sleep(1)
print(f"{victims} deadlock(s) in {count} round(s)", flush=True)
if sqlserver:
    execute(setup, f"IF OBJECT_ID('{TABLE}') IS NOT NULL DROP TABLE {TABLE};")
else:
    execute(setup, f"drop table if exists {TABLE}")
setup.close()
print("done", flush=True)
