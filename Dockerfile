# syntax=docker/dockerfile:1.7

FROM --platform=linux/arm64 ghcr.io/astral-sh/uv:0.11.16@sha256:c723e4d323af1f70a8489183211d40fd0ba9db2dcb4334ab338bb764d97ae1cf AS uv

FROM --platform=linux/arm64 python:3.12.14-slim-bookworm@sha256:457e0286fc132c4531ea071629ae6959095aa4074f172cd271aedb6950714ae6 AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY --from=uv /uv /uvx /usr/local/bin/

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src

RUN uv sync --frozen --no-dev --extra service --no-editable


FROM --platform=linux/arm64 python:3.12.14-slim-bookworm@sha256:457e0286fc132c4531ea071629ae6959095aa4074f172cd271aedb6950714ae6 AS runtime

ARG SOURCE_COMMIT

LABEL org.opencontainers.image.title="multi-agentic governance pilot" \
      org.opencontainers.image.description="Repository-scoped coordination service for example-consumer" \
      org.opencontainers.image.source="https://github.com/TobiasEdman/multi-agentic-coordination" \
      org.opencontainers.image.version="0.7.9" \
      org.opencontainers.image.revision="${SOURCE_COMMIT}"

ENV PATH=/app/.venv/bin:$PATH \
    AGENTIC_SERVICE_SOURCE_COMMIT=${SOURCE_COMMIT} \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN /usr/local/bin/python3.12 -c \
    'import os,re; assert re.fullmatch(r"[0-9a-f]{40}", os.environ["AGENTIC_SERVICE_SOURCE_COMMIT"])'

RUN groupadd --gid 10001 agentic \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin agentic

WORKDIR /app

COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv
COPY --chown=10001:10001 migrations ./migrations
COPY --chown=10001:10001 deploy/registrations ./deploy/registrations

USER 10001:10001

EXPOSE 8080
STOPSIGNAL SIGTERM

ENTRYPOINT ["/app/.venv/bin/agentic-pilot-service"]
