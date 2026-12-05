# Local backend: the Lambda handlers behind a small HTTP adapter (see backend/local_adapter).
# Development and end-to-end tests only. In AWS the same handlers run as Lambda functions.
# Build context: the repository root.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /usr/local/bin/uv

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app/src:/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Runtime dependencies only, exactly as locked. Cached until the lock file changes.
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

# Compose bind-mounts these directories over the copies, so edits need only a restart.
COPY backend/src ./src
COPY backend/local_adapter ./local_adapter
COPY backend/scripts ./scripts

# Where the fake Pey keeps its state. A volume mounted here starts out owned like this.
RUN install -d -o nobody -g nogroup /var/lib/fake-pey

USER nobody
EXPOSE 8787
CMD ["python", "-m", "local_adapter"]
