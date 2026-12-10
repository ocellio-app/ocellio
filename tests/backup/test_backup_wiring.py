"""Guards for how the backup sidecar is wired into Coolify (ADR-BR 06ad35e1, WP-BR1a).

Text checks in the style of tests/test_version.py and tests/test_dockerfile_build.py
(no YAML parser in the dependency set): the backup service only ever gets the
database password and public keys, writes to the host directory another machine pulls
from, and the image stays pinned.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "deploy" / "coolify" / "docker-compose.yml"
DOCKERFILE = REPO / "backup" / "Dockerfile"



def _service(name: str) -> str:
    """The lines of one top-level compose service, comments excluded."""
    block: list[str] = []
    inside = False
    for line in COMPOSE.read_text().splitlines():
        if re.match(r"^  [a-z][a-z0-9_-]*:\s*$", line) or re.match(r"^\S", line):
            inside = line.strip() == f"{name}:"
            continue
        if inside and not line.lstrip().startswith("#"):
            block.append(line)
    assert block, f"service {name!r} not found in {COMPOSE.name}"
    return "\n".join(block)


def test_backup_service_builds_the_pinned_sidecar_and_waits_for_postgres():
    service = _service("backup")
    assert "build: ./backup" in service
    assert re.search(r"depends_on:\s*\n\s+postgres:\s*\n\s+condition: service_healthy", service)
    assert "restart: unless-stopped" in service


def test_backup_service_takes_its_keys_from_the_environment_and_nothing_secret_but_the_db_password():
    service = _service("backup")
    # The public age keys of an instance live in its Coolify environment, not
    # as a default in this public file (open-source cut, 2026-11-28).
    assert "OCELLIO_BACKUP_AGE_RECIPIENTS: ${OCELLIO_BACKUP_AGE_RECIPIENTS}" in service
    assert "age1" not in service
    assert "PGPASSWORD: ${POSTGRES_PASSWORD}" in service
    for secret in ("OCELLIO_SECRET_KEY", "OCELLIO_ADMIN_TOKEN_HASH", "OCELLIO_WEBHOOK_ENC_KEY",
                   "OCELLIO_DATABASE_URL", "OCELLIO_LLM_API_KEY", "AGE-SECRET-KEY"):
        assert secret not in service


def test_backup_service_writes_to_its_instance_directory_and_exposes_nothing():
    service = _service("backup")
    # The host root is fixed (Coolify forbids variables in volume sources); the
    # sidecar picks its own instance directory below it, so several instances
    # can share a server.
    assert "- /srv/ocellio-backup:/backup" in service
    assert "OCELLIO_BACKUP_DIR: /backup/${OCELLIO_INSTANCE}" in service
    assert "ports:" not in service
    assert "expose:" not in service
    assert "SERVICE_FQDN" not in service


def test_backup_service_runs_as_its_instance_uid_defaulting_to_postgres():
    # Task 06ad4907: several instances on one server each write as their own UID,
    # so a compromised sidecar cannot touch another instance's dumps. 70 is the
    # postgres user of the image, which keeps a single-instance server unchanged.
    service = _service("backup")
    assert 'user: "${OCELLIO_BACKUP_UID:-70}:${OCELLIO_BACKUP_UID:-70}"' in service


def _volume_entries() -> list[str]:
    """Every list item under a service-level `volumes:` key of the compose file."""
    entries: list[str] = []
    inside = False
    for line in COMPOSE.read_text().splitlines():
        if re.match(r"^    volumes:\s*$", line):
            inside = True
            continue
        if inside and re.match(r"^      - ", line):
            entries.append(line.strip()[2:])
        elif inside and line.strip() and not line.lstrip().startswith("#"):
            inside = False
    return entries


def test_no_variables_in_volume_sources():
    # Coolify 4.4.6 refuses the whole compose file when a volume source contains
    # "${" (a54 deploy 2026-10-18 stopped before the build). Variables belong in
    # `environment:`, never in `volumes:`.
    entries = _volume_entries()
    assert "/srv/ocellio-backup:/backup" in entries
    assert [entry for entry in entries if "$" in entry] == []


def test_no_private_age_key_anywhere_in_the_repo():
    hits = [
        str(path.relative_to(REPO))
        for path in REPO.rglob("*")
        if path.is_file()
        and ".git" not in path.parts
        and ".venv" not in path.parts[0]
        and path.suffix not in {".pyc", ".png", ".jpg", ".woff2", ".lock"}
        and "AGE-SECRET-KEY-1" in path.read_text(errors="ignore")
    ]
    # This file names the marker only to search for it.
    assert hits == [str(Path(__file__).relative_to(REPO))]


def test_dockerfile_pins_base_digest_and_age_version():
    text = DOCKERFILE.read_text()
    assert re.search(r"^FROM postgres:16-alpine@sha256:[0-9a-f]{64}$", text, re.MULTILINE)
    assert re.search(r"^RUN apk add --no-cache age=\d+\.\d+\.\d+-r\d+$", text, re.MULTILINE)
    assert re.search(r"^USER postgres$", text, re.MULTILINE)
