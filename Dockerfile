# syntax=docker/dockerfile:1.7
# Multi-stage: the build environment (compilers, build backend, caches) never
# reaches the runtime image, which cuts both size and attack surface.

# ---------------------------------------------------------------------------
# Stage 1 -- build a virtualenv
# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Dependencies first: they change far less often than the source, so this layer
# stays cached across ordinary code edits.
COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN pip install --no-cache-dir .

# ---------------------------------------------------------------------------
# Stage 2 -- runtime
# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

# Non-root. Nothing in this process needs to write outside its own venv, and a
# bot that talks to strangers should not be running as uid 0.
RUN groupadd --system --gid 10001 whmatch \
    && useradd --system --uid 10001 --gid whmatch --create-home --shell /usr/sbin/nologin whmatch

COPY --from=builder --chown=whmatch:whmatch /opt/venv /opt/venv
COPY --chown=whmatch:whmatch alembic.ini ./alembic.ini
COPY --chown=whmatch:whmatch migrations/ ./migrations/

WORKDIR /app
USER whmatch

EXPOSE 9090

# The metrics server answers /readyz with the database's actual state, so an
# orchestrator stops routing to an instance that has lost its DB.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9090/healthz', timeout=3).status == 200 else 1)"

# Configuration comes entirely from the environment (Twelve-Factor III); there
# is nothing to bake in and no secret in this image.
ENTRYPOINT ["python", "-m", "whmatch"]
