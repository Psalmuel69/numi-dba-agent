# Single image, multiple entrypoints — the `SERVICE` build/run arg picks
# which FastAPI app to serve. Each of gateway/execution/agent/channels/
# dashboard runs this same image with a different SERVICE value and port,
# per the docker-compose.yml in this repo.

FROM python:3.12-slim AS base

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    gnupg \
    unixodbc \
    unixodbc-dev \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
    | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg

# Architecture comes from the build platform rather than being pinned, so the
# same Dockerfile builds on x86-64 and ARM64 hosts: Microsoft publishes
# msodbcsql18 for both amd64 and arm64 on Debian 12.
RUN echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/microsoft-prod.gpg] https://packages.microsoft.com/debian/12/prod bookworm main" \
    > /etc/apt/sources.list.d/microsoft-prod.list

RUN apt-get update && ACCEPT_EULA=Y apt-get install -y --no-install-recommends \
    msodbcsql18 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
COPY src ./src
COPY config ./config
COPY migrations ./migrations
COPY alembic.ini ./

RUN pip install --no-cache-dir -e ".[db-drivers]"

ARG SERVICE=gateway
ENV SERVICE=${SERVICE}

# Non-root runtime user.
RUN useradd --create-home --uid 10001 numi
USER numi

EXPOSE 8000 8001 8002 8003 8004

# Each service is built by its app factory, which checks its settings first
# and refuses to start without what it needs.
CMD ["sh", "-c", "\
    case \"$SERVICE\" in \
      gateway)   exec uvicorn --factory numi.gateway.api.app:create_app --host 0.0.0.0 --port 8001 ;; \
      execution) exec uvicorn --factory numi.execution.api.app:create_app --host 0.0.0.0 --port 8002 ;; \
      agent)     exec uvicorn --factory numi.agent.api.app:create_app --host 0.0.0.0 --port 8000 ;; \
      channels)  exec uvicorn --factory numi.channels.api.app:create_app --host 0.0.0.0 --port 8003 ;; \
      dashboard) exec uvicorn --factory numi.dashboard.app:create_app --host 0.0.0.0 --port 8004 ;; \
      *) echo \"Unknown SERVICE '$SERVICE'\"; exit 1 ;; \
    esac \
"]
