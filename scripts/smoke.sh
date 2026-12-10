#!/usr/bin/env bash
# scripts/smoke.sh — full-stack ocellio smoke test harness.
#
# Usage (from repo root, venv active):
#   bash scripts/smoke.sh
#
# Steps:
#   1. Run scripts/gen-env.sh to regenerate .env + .smoke-admin-token.
#   2. Bring up the stack: docker compose -f docker-compose.yml
#                                         -f docker-compose.stub.yml
#                          up -d --build --wait
#      (--wait blocks until all services with healthchecks are healthy.)
#   3. Run python scripts/smoke_client.py reading the token from
#      .smoke-admin-token.
#   4. ALWAYS run docker compose ... down -v afterward (even on failure).
#   5. Propagate smoke exit code.
#
# Environment overrides:
#   OCELLIO_SMOKE_BASE  — override the base URL (default http://localhost:8080)
#   COMPOSE_WAIT_TIMEOUT — seconds to wait for --wait (default 180)
#
# Notes:
#   - OCELLIO_STUB_SIDECAR=true is set by gen-env.sh + docker-compose.stub.yml;
#     no sidecar container or model download is required in this mode.
#   - The compose stack is torn down with -v to remove volumes, ensuring a
#     clean slate for each run.
#   - venv must be active or python must be the venv python so the mcp and
#     httpx packages are available for smoke_client.py.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SMOKE_TOKEN_FILE="${REPO_ROOT}/.smoke-admin-token"
COMPOSE_FILES="-f ${REPO_ROOT}/docker-compose.yml -f ${REPO_ROOT}/docker-compose.stub.yml"
COMPOSE_WAIT_TIMEOUT="${COMPOSE_WAIT_TIMEOUT:-180}"

# ── Cleanup trap: always tear down ───────────────────────────────────────────

SMOKE_EXIT=0

cleanup() {
    local exit_code=$?
    # Preserve smoke exit if it was already set non-zero.
    if [ "${SMOKE_EXIT}" -ne 0 ]; then
        exit_code="${SMOKE_EXIT}"
    fi
    echo ""
    echo "=== Tearing down compose stack ==="
    docker compose ${COMPOSE_FILES} down -v 2>&1 || true
    echo "=== Teardown complete ==="
    exit "${exit_code}"
}

trap cleanup EXIT

# ── Step 1: Generate .env + .smoke-admin-token ────────────────────────────────

echo "=== Generating secrets (scripts/gen-env.sh) ==="
bash "${SCRIPT_DIR}/gen-env.sh"
echo ""

if [ ! -f "${SMOKE_TOKEN_FILE}" ]; then
    echo "ERROR: .smoke-admin-token not found after gen-env.sh" >&2
    exit 1
fi

ADMIN_TOKEN="$(cat "${SMOKE_TOKEN_FILE}")"
if [ -z "${ADMIN_TOKEN}" ]; then
    echo "ERROR: .smoke-admin-token is empty" >&2
    exit 1
fi

# ── Step 2: Bring up the stack ────────────────────────────────────────────────

echo "=== Starting compose stack (--build --wait, timeout ${COMPOSE_WAIT_TIMEOUT}s) ==="
DOCKER_BUILDKIT=1 docker compose ${COMPOSE_FILES} \
    up -d --build --wait \
    --wait-timeout "${COMPOSE_WAIT_TIMEOUT}" \
    2>&1

echo ""
echo "=== Stack is up and healthy ==="
docker compose ${COMPOSE_FILES} ps
echo ""

# ── Step 3: Run the smoke client ──────────────────────────────────────────────

echo "=== Running smoke client ==="
set +e
ADMIN_TOKEN="${ADMIN_TOKEN}" \
    OCELLIO_SMOKE_BASE="${OCELLIO_SMOKE_BASE:-http://localhost:8080}" \
    python "${SCRIPT_DIR}/smoke_client.py"
SMOKE_EXIT=$?
set -e

echo ""
if [ "${SMOKE_EXIT}" -eq 0 ]; then
    echo "=== All smoke tests PASSED ==="
else
    echo "=== SMOKE TESTS FAILED (exit ${SMOKE_EXIT}) ===" >&2
fi

# Cleanup trap fires on EXIT and propagates SMOKE_EXIT.
exit "${SMOKE_EXIT}"
