#!/usr/bin/env bash
# Install Numi on Ubuntu/Debian without Docker: sudo deploy/systemd/install.sh
# Run it again after changing .env, secrets/ or updating the code. It doesn't
# start or restart Numi (see docs/DEPLOYMENT.md).
set -euo pipefail
cd "$(dirname "$0")/../.."
root="$PWD"
as_owner() { runuser -u "$(stat -c %U "$root")" -- "$@"; }

for f in .env config/servers.yaml config/identity.yaml secrets/credentials/credentials.yaml; do
  [ -e "$f" ] || { echo "Missing $f: see docs/DEPLOYMENT.md" >&2; exit 1; }
done

# Packages, Python environment, and the stack's own secrets.
DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -qq --no-upgrade \
  postgresql redis-server unixodbc python3-venv openssl >/dev/null
[ -x .venv/bin/python ] || as_owner python3 -m venv .venv
as_owner .venv/bin/pip install -q --disable-pip-version-check -e .
as_owner scripts/generate_secrets.sh
chown root:root secrets/credentials/credentials.yaml
chmod 600 .env secrets/credentials/credentials.yaml

# Control database and Redis, on this machine only.
(cd / && runuser -u postgres -- psql -qv ON_ERROR_STOP=1) <<SQL
SELECT 'CREATE ROLE numi' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'numi') \gexec
ALTER ROLE numi LOGIN CREATEROLE PASSWORD '$(cat secrets/postgres_password)';
SELECT 'CREATE DATABASE numi_control OWNER numi'
 WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'numi_control') \gexec
SQL
install -o redis -g redis -m 600 /dev/null /etc/redis/numi.conf
echo "requirepass $(cat secrets/redis_password)" > /etc/redis/numi.conf
grep -qx 'include /etc/redis/numi.conf' /etc/redis/redis.conf ||
  echo 'include /etc/redis/numi.conf' >> /etc/redis/redis.conf
systemctl restart redis-server

# Each service's settings, then the units.
.venv/bin/python -B deploy/systemd/write_env.py
units=/etc/systemd/system
for u in numi@.service numi-migrate.service numi.target numi-backup.service numi-backup.timer; do
  sed "s|@ROOT@|$root|g" "deploy/systemd/$u" > "$units/$u"
done
# Only the Execution Service gets the database logins.
mkdir -p "$units/numi@execution.service.d"
cat > "$units/numi@execution.service.d/credentials.conf" <<UNIT
[Service]
LoadCredential=credentials.yaml:$root/secrets/credentials/credentials.yaml
Environment=CREDENTIALS_CONFIG_PATH=%d/credentials.yaml
UNIT
systemctl daemon-reload
systemctl enable -q --now numi-backup.timer
echo "Installed. Start Numi: sudo systemctl enable --now numi.target"
