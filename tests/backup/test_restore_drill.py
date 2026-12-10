"""Restore drill + pre-deploy migration probe (ADR-BR 06ad35e1, a57).

A real sidecar dump of a throwaway database goes through scripts/restore_drill.sh.
The probe runs a release image's migrations against the restored copy; stand-in
"release images" execute a given SQL as their migration, so the test can show
that an additive migration passes and one that loses rows fails the gate.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BACKUP_IMAGE = "ocellio-backup:test"
DRILL = REPO / "scripts" / "restore_drill.sh"

pytestmark = pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not available")

# Stands in for the release image: the drill calls `python -m <module>`.
FAKE_PYTHON = """#!/bin/sh
case "$2" in
  ocellio.db.migrate)
    psql "$OCELLIO_DATABASE_URL" -X -q -v ON_ERROR_STOP=1 -f /fake.sql || exit 1
    echo "migrate: applied 1 migration(s)" ;;
  ocellio.ops.canonicalize_scopes)
    echo "[dry-run] checked 0 row(s), 0 change(s)" ;;
  *) echo "unexpected: $*" >&2; exit 3 ;;
esac
"""


def _docker(*args: str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


@pytest.fixture(scope="module")
def dump(tmp_path_factory: pytest.TempPathFactory):
    _docker("build", "-q", "-t", BACKUP_IMAGE, str(REPO / "backup"), timeout=600)
    tag = uuid.uuid4().hex[:8]
    net, pg = f"ocd-net-{tag}", f"ocd-pg-{tag}"
    _docker("network", "create", net)
    try:
        _docker("run", "-d", "--name", pg, "--network", net,
                "-e", "POSTGRES_USER=ocellio", "-e", "POSTGRES_PASSWORD=pw", "-e", "POSTGRES_DB=ocellio",
                "pgvector/pgvector:pg16")
        for _ in range(60):
            if _docker("exec", pg, "pg_isready", "-h", "127.0.0.1", "-U", "ocellio", "-d", "ocellio",
                       check=False).returncode == 0:
                break
            time.sleep(1)
        _docker("exec", pg, "psql", "-h", "127.0.0.1", "-U", "ocellio", "-d", "ocellio", "-v", "ON_ERROR_STOP=1",
                "-qc", "create table nodes(id int); create table edges(id int); create table events(id int);"
                       "create table share_tokens(id int);"
                       "insert into nodes select generate_series(1,5); insert into edges select generate_series(1,3);"
                       "insert into events select generate_series(1,7); insert into share_tokens values (1),(2);")
        work = tmp_path_factory.mktemp("drill")
        keygen = _docker("run", "--rm", "--entrypoint", "age-keygen", BACKUP_IMAGE)
        (work / "key").write_text(keygen.stdout)
        public = next(line.split(": ", 1)[1] for line in keygen.stderr.splitlines()
                      if line.startswith("Public key: "))
        out = work / "out"
        out.mkdir()
        # Run as the test user so the dump stays readable here (umask 027 inside).
        _docker("run", "--rm", "--network", net, "--user", f"{os.getuid()}:{os.getgid()}",
                "-v", f"{out}:/backup",
                "-e", "OCELLIO_INSTANCE=one", "-e", f"PGHOST={pg}", "-e", "PGUSER=ocellio",
                "-e", "PGDATABASE=ocellio", "-e", "PGPASSWORD=pw",
                "-e", f"OCELLIO_BACKUP_AGE_RECIPIENTS={public}", BACKUP_IMAGE, "once")
        latest = out / "latest.json"
        name = json.loads(latest.read_text())["file"]
        yield {"dump": out / name, "latest": latest, "key": work / "key", "work": work}
    finally:
        _docker("rm", "-f", pg, check=False)
        _docker("network", "rm", net, check=False)


@pytest.fixture(scope="module")
def release_image(dump):
    """Builds a stand-in release image whose migration is the given SQL."""
    built: list[str] = []

    def _build(sql: str) -> str:
        ctx = dump["work"] / f"img-{len(built)}"
        ctx.mkdir()
        (ctx / "python").write_text(FAKE_PYTHON)
        (ctx / "fake.sql").write_text(sql)
        (ctx / "Dockerfile").write_text(
            f"FROM {BACKUP_IMAGE}\n"
            "COPY --chmod=0755 python /usr/local/bin/python\n"
            "COPY fake.sql /fake.sql\n"
            "ENTRYPOINT []\n")
        tag = f"ocellio-drill-release:{uuid.uuid4().hex[:8]}"
        _docker("build", "-q", "-t", tag, str(ctx), timeout=300)
        built.append(tag)
        return tag

    yield _build
    for tag in built:
        _docker("rmi", "-f", tag, check=False)


def _drill(dump, **env: str) -> subprocess.CompletedProcess[str]:
    full = {k: v for k, v in os.environ.items()
            if k not in ("OCELLIO_DRILL_APP_IMAGE", "OCELLIO_DRILL_ALLOW_SHRINK")}
    full.update({"OCELLIO_DRILL_KEY_FILE": str(dump["key"]), "OCELLIO_DRILL_IMAGE": BACKUP_IMAGE, **env})
    return subprocess.run(["bash", str(DRILL), str(dump["dump"]), str(dump["latest"])],
                          env=full, capture_output=True, text=True, timeout=600)


def test_drill_restores_a_sidecar_dump_and_passes(dump):
    done = _drill(dump)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "restored: nodes=5 edges=3 events=7" in done.stdout
    assert done.stdout.strip().endswith("PASS")
    assert "probe:" not in done.stdout


def test_probe_passes_an_additive_migration(dump, release_image):
    image = release_image("alter table nodes add column title text; create table principals(id int);")
    done = _drill(dump, OCELLIO_DRILL_APP_IMAGE=image)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "migrate: applied 1 migration(s)" in done.stdout
    assert "probe: tables before=4 after=5 new=['principals']" in done.stdout
    assert done.stdout.strip().endswith("PASS")


def test_probe_fails_a_migration_that_loses_rows(dump, release_image):
    image = release_image("delete from share_tokens; drop table edges;")
    done = _drill(dump, OCELLIO_DRILL_APP_IMAGE=image)
    assert done.returncode == 1
    assert "probe: LOST edges: dropped" in done.stdout
    assert "probe: LOST share_tokens: 2 -> 0 rows" in done.stdout
    assert "FAIL: the migration lost rows on the restored copy" in done.stdout
    assert "PASS" not in done.stdout


def test_probe_accepts_a_loss_only_for_listed_tables(dump, release_image):
    image = release_image("delete from share_tokens; drop table edges;")
    only_one = _drill(dump, OCELLIO_DRILL_APP_IMAGE=image, OCELLIO_DRILL_ALLOW_SHRINK="edges")
    assert only_one.returncode == 1
    assert "probe: allowed edges: dropped" in only_one.stdout
    assert "probe: LOST share_tokens: 2 -> 0 rows" in only_one.stdout
    both = _drill(dump, OCELLIO_DRILL_APP_IMAGE=image, OCELLIO_DRILL_ALLOW_SHRINK="edges,share_tokens")
    assert both.returncode == 0, both.stdout + both.stderr
    assert both.stdout.strip().endswith("PASS")


def test_probe_fails_when_the_migration_errors(dump, release_image):
    image = release_image("alter table no_such_table add column x int;")
    done = _drill(dump, OCELLIO_DRILL_APP_IMAGE=image)
    assert done.returncode == 1
    assert "FAIL: migration failed on the restored copy" in done.stdout
    assert "PASS" not in done.stdout
