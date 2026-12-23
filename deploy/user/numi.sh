#!/usr/bin/env bash
# Run Numi from this folder without root, on a server where nothing may be
# installed or changed. Its own Python, PostgreSQL and Redis live in ./.numi and
# listen on 127.0.0.1 only. See docs/DEPLOYMENT.md, "On a shared server".
#   deploy/user/numi.sh setup | start | stop | status | logs <service>
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
home="$PWD/.numi" bin="$PWD/.numi/runtime/bin"
pg_port=21720 redis_port=21721
[ "$(id -u)" -ne 0 ] || { echo "Run this as yourself, not with sudo." >&2; exit 1; }

services() {
  echo execution gateway agent channels
  # Anyone signed in to a shared server could open it, so only with a password.
  if grep -qE '^DASHBOARD_PASSWORD=.' .env; then echo dashboard; fi
}
load() { while IFS= read -r line; do export "${line?}"; done < "$home/env/$1.env"; }
running() { [ -s "$home/run/$1.pid" ] && kill -0 "$(cat "$home/run/$1.pid")" 2>/dev/null; }
pg() { "$bin/pg_ctl" -D "$home/postgres" "$@" >/dev/null; }

write_env() {
  NUMI_ENV_DIR="$home/env" .venv/bin/python -B deploy/systemd/write_env.py
  sed -i "s/@127.0.0.1:5432/@127.0.0.1:$pg_port/; s/@127.0.0.1:6379/@127.0.0.1:$redis_port/" "$home"/env/*.env
  sed -i '/^CREDENTIALS_CONFIG_PATH=/d' "$home/env/execution.env"
  echo "CREDENTIALS_CONFIG_PATH=$PWD/secrets/credentials/credentials.yaml" >> "$home/env/execution.env"
  printf 'bind 127.0.0.1\nport %s\ndir %s\nrequirepass %s\n' \
    "$redis_port" "$home/redis" "$(cat secrets/redis_password)" > "$home/redis.conf"
}

setup() {
  chmod 700 .
  mkdir -p "$home"/{env,run,logs,redis}
  if [ ! -x "$bin/redis-server" ]; then
    case "$(uname -m)" in x86_64) arch=64 ;; aarch64) arch=aarch64 ;; *) echo "Unsupported CPU" >&2; exit 1 ;; esac
    curl -fsSL -o "$home/micromamba" \
      "https://github.com/mamba-org/micromamba-releases/releases/latest/download/micromamba-linux-$arch"
    chmod 700 "$home/micromamba"
    MAMBA_ROOT_PREFIX="$home/mamba" "$home/micromamba" create -y -q -p "$home/runtime" \
      --override-channels -c conda-forge python=3.12 postgresql=16 redis-server=7 openssl
  fi
  [ -x .venv/bin/python ] || "$bin/python3.12" -m venv .venv
  .venv/bin/pip install -q --disable-pip-version-check -e .
  PATH="$bin:$PATH" scripts/generate_secrets.sh
  if [ ! -e "$home/postgres/PG_VERSION" ]; then
    "$bin/initdb" -D "$home/postgres" -U numi -A scram-sha-256 --pwfile=secrets/postgres_password \
      -E UTF8 --locale=C.UTF-8 >/dev/null
    printf "listen_addresses = '127.0.0.1'\nport = %s\nunix_socket_directories = ''\n" "$pg_port" \
      >> "$home/postgres/postgresql.conf"
  fi
  echo "Ready. Fill in the four files if you haven't, then: deploy/user/numi.sh start"
}

start() {
  for f in .env config/servers.yaml config/identity.yaml secrets/credentials/credentials.yaml; do
    [ -e "$f" ] || { echo "Missing $f: see docs/DEPLOYMENT.md" >&2; exit 1; }
  done
  [ -x "$bin/redis-server" ] || { echo "Run setup first." >&2; exit 1; }
  chmod 600 .env secrets/credentials/credentials.yaml
  write_env
  pg status || pg -l "$home/logs/postgres.log" -w start
  PGPASSWORD="$(cat secrets/postgres_password)" "$bin/psql" -qX -h 127.0.0.1 -p "$pg_port" -U numi -d postgres <<'SQL'
SELECT 'CREATE DATABASE numi_control' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'numi_control') \gexec
SQL
  if ! running redis; then
    setsid nohup "$bin/redis-server" "$home/redis.conf" >> "$home/logs/redis.log" 2>&1 < /dev/null &
    echo $! > "$home/run/redis.pid"
  fi
  (load migrate; export APP_DB_PASSWORD_FILE=secrets/app_db_password
   .venv/bin/alembic upgrade head && .venv/bin/python migrations/app_role.py) >> "$home/logs/migrate.log" 2>&1 ||
    { echo "Database setup failed: see $home/logs/migrate.log" >&2; exit 1; }
  for s in $(services); do
    running "$s" && continue
    # Its own process group, restarted 5 seconds after a crash.
    (load "$s"; export numi_uvicorn="$PWD/.venv/bin/uvicorn"
     exec setsid nohup bash -c 'while :; do "$numi_uvicorn" --factory "$NUMI_APP:create_app" \
       --host "$NUMI_HOST" --port "$NUMI_PORT"; sleep 5; done') >> "$home/logs/$s.log" 2>&1 < /dev/null &
    echo $! > "$home/run/$s.pid"
  done
  sleep 6
  status
}

stop() {
  for s in dashboard channels agent gateway execution redis; do
    if running "$s"; then kill -- "-$(cat "$home/run/$s.pid")" 2>/dev/null || true; fi
    rm -f "$home/run/$s.pid"
  done
  if pg status; then pg -m fast -w stop; fi
  echo "Stopped."
}

status() {
  if pg status; then echo "postgres   running"; else echo "postgres   stopped"; fi
  if running redis; then echo "redis      running"; else echo "redis      stopped"; fi
  for s in $(services); do
    port="$(sed -n 's/^NUMI_PORT=//p' "$home/env/$s.env" 2>/dev/null || true)"
    if running "$s" && curl -fsS -o /dev/null -m 3 "http://127.0.0.1:$port/health" 2>/dev/null; then
      printf '%-10s running\n' "$s"
    else
      printf '%-10s NOT ANSWERING (deploy/user/numi.sh logs %s)\n' "$s" "$s"
    fi
  done
}

case "${1:-}" in
  setup) setup ;;
  start) start ;;
  stop) stop ;;
  status) status ;;
  logs) tail -n 60 "$home/logs/${2:?which service?}.log" ;;
  *) sed -n '2,5p' "$0"; exit 1 ;;
esac
