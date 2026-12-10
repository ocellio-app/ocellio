# syntax=docker/dockerfile:1

# ── Stage 1: builder ────────────────────────────────────────────────────────
FROM python:3.12-slim AS builder

# uv only turns uv.lock into a hashed requirements file here; it never reaches
# the runtime stage. The official image is a static binary, pinned by version
# and by index digest (multi-arch), so the build cannot silently pick up a
# different uv.
COPY --from=ghcr.io/astral-sh/uv:0.12.20@sha256:100047e74f30778ab704942321a09750d6158739573ff58bf3924085cc6cd2d8 /uv /bin/uv

WORKDIR /build

# Runtime dependencies come from uv.lock only (F053). --locked fails the build
# when uv.lock no longer matches pyproject.toml (a version bump or a raised
# floor without `uv lock`) instead of shipping the stale pins. --require-hashes
# makes pip refuse any file whose hash is not in the lock, --only-binary keeps
# pip from building an sdist with unhashed build dependencies. No dev extras,
# the project itself is installed separately below.
COPY pyproject.toml uv.lock ./
RUN uv export --locked --no-dev --no-emit-project --format requirements-txt \
        --output-file requirements.lock.txt \
    && pip install --prefix=/install --require-hashes --only-binary=:all: \
        --no-cache-dir -r requirements.lock.txt

# The package itself, without resolving anything else. --no-deps skips its
# requirements, so pip check compares them with what the lock installed.
COPY src/ ./src/
RUN pip install --prefix=/install --no-deps --no-cache-dir . \
    && PYTHONPATH=/install/lib/python3.12/site-packages python -m pip check


# ── Stage 2: runtime ────────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

# Non-root user
RUN addgroup --system ocellio && adduser --system --ingroup ocellio ocellio

WORKDIR /app

ENV OCELLIO_MIGRATIONS_DIR=/app/migrations
# Unbuffered stdout: worker log lines carry their real time (task 06b009fd —
# block buffering flushed 136 errors with one timestamp).
ENV PYTHONUNBUFFERED=1

# Copy installed site-packages and scripts from builder
COPY --from=builder /install /usr/local

# Copy migrations (loaded at runtime by the lifespan migrate() call)
COPY migrations/ ./migrations/

RUN chown -R ocellio:ocellio /app

USER ocellio

EXPOSE 8080

# --proxy-headers + trusting the reverse-proxy hop so request.base_url resolves
# to the external https:// origin (correct share-link URLs) and the de-spoofed
# client IP keys the share rate limiter. Safe when only the reverse proxy reaches
# :8080 inside the private Docker network and the port is not published.
# Proxy headers only from the proxy in the private Docker network, never '*'
# (AUTH-02/SW-10): otherwise any caller could set X-Forwarded-For. uvicorn
# reads FORWARDED_ALLOW_IPS; override it in compose for another topology.
ENV FORWARDED_ALLOW_IPS="127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"
CMD ["uvicorn", "ocellio.api:app", "--host", "0.0.0.0", "--port", "8080", \
     "--proxy-headers"]
