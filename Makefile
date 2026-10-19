.PHONY: install test lint security-test e2e live-llm-test test-all format docker-up docker-down

VENV := .venv
# The virtualenv's Python: Scripts/ on Windows, bin/ everywhere else.
ifeq ($(OS),Windows_NT)
PYTHON ?= python
PY := $(VENV)/Scripts/python.exe
else
PYTHON ?= python3
PY := $(VENV)/bin/python
endif

# Numi runs in Docker (docker-up); these targets are for its test suite
# and linters.
install:
	$(PYTHON) -m venv $(VENV)
	$(PY) -m pip install --upgrade pip
	$(PY) -m pip install -e ".[dev]"

test:
	$(PY) -m pytest tests/unit tests/integration -q

security-test:
	$(PY) -m pytest tests/security -q

e2e:
	$(PY) -m pytest tests/e2e -q

# Opt-in only: hits the real Anthropic API, needs ANTHROPIC_API_KEY, costs
# money per run. Never invoked by `test`/`test-all`/CI.
live-llm-test:
	RUN_LIVE_LLM_TESTS=1 $(PY) -m pytest tests/e2e -q

test-all:
	$(PY) -m pytest tests -q

lint:
	$(PY) -m ruff check src tests
	$(PY) -m mypy src

format:
	$(PY) -m ruff format src tests
	$(PY) -m ruff check --fix src tests

docker-up:
	docker compose up -d --build

# Stops the stack; the control database's volume (incidents, audit trail)
# is kept.
docker-down:
	docker compose down
