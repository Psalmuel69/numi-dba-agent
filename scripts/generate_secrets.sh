#!/usr/bin/env bash
# Create what docker-compose.yml expects in ./secrets, leaving any file that
# already exists alone, so running it again changes nothing. To rotate one,
# see docs/DEPLOYMENT.md.
#
# Compose mounts the files one by one into the services that need them.
# They're readable by anyone who can enter ./secrets, which only you can, and
# by the containers' own users.
set -euo pipefail
cd "$(dirname "$0")/.."

mkdir -p secrets/credentials
chmod 700 secrets
# The Execution Service's user has to get through this folder.
chmod 755 secrets/credentials

new_file() {  # new_file <name> <content>
  local path="secrets/$1"
  [ -e "$path" ] && return 0
  (umask 022 && printf '%s\n' "$2" > "$path")
  echo "created $path"
}

for name in gateway execution agent channels dashboard; do
  new_file "${name}_token_secret" "$(openssl rand -hex 32)"
done

new_file postgres_password "$(openssl rand -hex 32)"
new_file control_db_url \
  "postgresql+asyncpg://numi:$(cat secrets/postgres_password)@postgres:5432/numi_control"

new_file redis_password "$(openssl rand -hex 32)"
new_file redis_url "redis://:$(cat secrets/redis_password)@redis:6379/0"
