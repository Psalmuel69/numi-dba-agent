"""Config files a deployment fills in itself (config/servers.yaml,
config/identity.yaml, config/credentials.yaml), each shipped as
`<name>.example.yaml`. A missing one stops the service at startup, naming
the example to copy, rather than running on example values."""

from __future__ import annotations

from pathlib import Path


def config_file(path: str | Path) -> Path:
    path = Path(path)
    if path.is_file():
        return path
    example = path.with_name(f"{path.stem}.example{path.suffix}")
    raise FileNotFoundError(
        f"{path} not found. Copy {example.name} to {path.name} in the same folder and fill it in."
    )
