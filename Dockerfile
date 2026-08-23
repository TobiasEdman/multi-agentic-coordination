# syntax=docker/dockerfile:1.7

FROM python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2 AS builder

ARG UV_VERSION=0.11.16

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

RUN python -m pip install "uv==${UV_VERSION}"

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src

RUN uv sync --frozen --no-dev --extra service --no-editable


FROM python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2 AS runtime

LABEL org.opencontainers.image.title="multi-agentic governance pilot" \
      org.opencontainers.image.description="Repository-scoped coordination service for example-consumer" \
      org.opencontainers.image.source="https://github.com/TobiasEdman/multi-agentic"

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --gid 10001 agentic \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin agentic

WORKDIR /app

COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv
COPY --chown=10001:10001 migrations ./migrations
COPY --chown=10001:10001 deploy/registrations ./deploy/registrations
COPY --chown=10001:10001 scripts/run_pilot_service.py ./scripts/run_pilot_service.py
COPY --chown=10001:10001 scripts/provision_pilot_identity.py ./scripts/provision_pilot_identity.py

USER 10001:10001

EXPOSE 8080
STOPSIGNAL SIGTERM

ENTRYPOINT ["python", "/app/scripts/run_pilot_service.py"]
