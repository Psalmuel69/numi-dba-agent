# Contributing

Numi runs in Docker ([DEPLOYMENT.md](DEPLOYMENT.md)). This page is for
changing Numi itself: running its tests and linters, and the conventions
the code follows.

## Tests and linters

```bash
make install         # .venv with Numi and its test tooling
make test            # unit + integration
make security-test   # the security suite
make lint            # ruff + mypy
```

Without make: `python -m venv .venv`, then
`.venv/bin/python -m pip install -e ".[dev]"` (`.venv/Scripts/python.exe`
on Windows) and `python -m pytest tests`.

The tests need no database, Redis, Slack or AI key: they use the example
server list, a test identity file (`tests/fixtures/identity.yaml`), an
in-memory stand-in for Redis (`tests/fake_redis.py`), a deterministic
offline stand-in for the AI provider (`tests/mock_llm.py`), and canned
database results (`tests/canned_adapter.py` — see
[DATABASE_ADAPTERS.md](DATABASE_ADAPTERS.md)). See [TESTING.md](TESTING.md)
for the opt-in tests against real databases and a real AI provider.

## Project layout

See "Package layout" in [ARCHITECTURE.md](ARCHITECTURE.md). In short:
`common/` has no service-specific logic, `gateway/domain/` is the security
boundary's business logic, `gateway/api/` and its equivalents in
`execution/`/`agent/`/`channels/` are thin FastAPI wiring around it.

## Coding standards

- Python 3.12+, full type hints, Pydantic v2 models for every boundary
  (never a bare `dict` crossing a trust boundary).
- Business logic lives in `domain/` modules, not in FastAPI route handlers
  — routers in `api/routers/*.py` should stay a thin translation layer
  between HTTP and a domain call.
- Every `NumiError` carries a `FailureCode` (`common/models/failures.py`)
  and a safe, user-facing `detail` — never let a raw exception message or
  stack trace reach a channel adapter.
- New tools: see the "Adding a new tool" section of
  [TOOL_CATALOG.md](TOOL_CATALOG.md).
- A new setting goes in `common/config.py`, `.env.example` and the
  `environment:` of the service in docker-compose.yml that reads it
  (`tests/unit/test_env_settings_consistency.py` checks all three agree).
- Run `make lint` before committing.
