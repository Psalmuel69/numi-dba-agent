"""Config files a deployment fills in itself (config/servers.yaml,
config/dev_credentials.yaml), each shipped as `<name>.example.yaml`.

Until yours exists, Numi starts on the example (a sample database to try it
on), so a fresh copy runs with nothing to copy first, and says so in the log.
"""

from __future__ import annotations

from pathlib import Path

from numi.common.observability import get_logger

logger = get_logger(__name__)


def config_file(path: str | Path) -> Path:
    """`path`, or its `.example` sibling when `path` doesn't exist yet. When
    neither does, `path` itself, so the caller's error names the file."""
    path = Path(path)
    if path.is_file():
        return path
    example = path.with_name(f"{path.stem}.example{path.suffix}")
    if example.is_file():
        logger.warning(
            "config_file_example_used",
            missing=str(path),
            using=str(example),
            hint=f"copy {example.name} to {path.name} and edit it",
        )
        return example
    return path
