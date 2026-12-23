"""Write /etc/numi/<service>.env for install.sh: the settings and secrets
docker-compose.yml gives that service, and nothing else."""

import os
from pathlib import Path

import yaml

# Away from the 8000s, which other software on a shared server often uses.
PORTS = {"agent": 21700, "gateway": 21701, "execution": 21702, "channels": 21703, "dashboard": 21704}
OUT = Path(os.environ.get("NUMI_ENV_DIR", "/etc/numi"))


def secret(name: str) -> str:
    value = Path("secrets", name).read_text(encoding="utf-8").strip()
    return value.replace("@postgres:", "@127.0.0.1:").replace("@redis:", "@127.0.0.1:")


def write(name: str, env: dict[str, str]) -> None:
    path = OUT / f"{name}.env"
    path.touch(mode=0o600)
    path.write_text("".join(f"{k}={v}\n" for k, v in env.items() if v), encoding="utf-8")


lines = Path(".env").read_text(encoding="utf-8").splitlines()
settings = dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
services = yaml.safe_load(Path("docker-compose.yml").read_text(encoding="utf-8"))["services"]
urls = {f"{name.upper()}_BASE_URL": f"http://127.0.0.1:{port}" for name, port in PORTS.items()}

os.makedirs(OUT, exist_ok=True)
for name, port in PORTS.items():
    env = {key: settings.get(key, "").strip() for key in services[name]["environment"]}
    env |= {key.upper(): secret(key) for key in services[name]["secrets"]}
    module = "numi.dashboard.app" if name == "dashboard" else f"numi.{name}.api.app"
    # Channels and the dashboard can be published beyond this machine.
    host = env.get("DASHBOARD_BIND_ADDRESS") if name == "dashboard" else None
    if name == "channels":
        host = settings.get("CHANNELS_BIND_ADDRESS", "").strip()
    write(name, env | urls | {"NUMI_APP": module, "NUMI_HOST": host or "127.0.0.1", "NUMI_PORT": str(port)})
write("migrate", {"CONTROL_DB_URL": secret("migrate_db_url")})
