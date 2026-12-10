# syntax=docker/dockerfile:1

# ── Stage 1: builder ────────────────────────────────────────────────────────
FROM python:3.12-slim AS builder

# Same lock-based build as the app image (F053): uv only turns sidecar/uv.lock
# into a hashed requirements file; pinned by version and index digest.
COPY --from=ghcr.io/astral-sh/uv:0.12.20@sha256:100047e74f30778ab704942321a09750d6158739573ff58bf3924085cc6cd2d8 /uv /bin/uv

WORKDIR /build

# Dependencies come from uv.lock only. Before the lock, every fresh build pulled
# the newest torch/transformers: transformers 5.24.0 crashed the sidecar on one
# and five (incident 06b045ce, 2026-11-23). --locked fails the build when the
# lock no longer matches pyproject.toml; --require-hashes and --only-binary make
# pip install exactly the locked, hashed wheels.
COPY pyproject.toml uv.lock ./
RUN uv export --locked --no-dev --no-emit-project --format requirements-txt \
        --output-file requirements.lock.txt \
    && pip install --prefix=/install --require-hashes --only-binary=:all: \
        --no-cache-dir -r requirements.lock.txt

# The package itself, without resolving anything else; pip check compares its
# requirements with what the lock installed.
COPY src/ ./src/
RUN pip install --prefix=/install --no-deps --no-cache-dir . \
    && PYTHONPATH=/install/lib/python3.12/site-packages python -m pip check


# ── Stage 2: runtime ────────────────────────────────────────────────────────
# Still runs as root: the model cache volume is mounted at
# /root/.cache/huggingface (production compose). Non-root is a separate
# step (task 06abb80b, PLB-08).
FROM python:3.12-slim AS runtime
COPY --from=builder /install /usr/local
WORKDIR /app
ENV OCELLIO_SIDECAR_PORT=8000
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=20 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health').status==200 else 1)"
CMD ["python", "-m", "ocellio_sidecar"]
