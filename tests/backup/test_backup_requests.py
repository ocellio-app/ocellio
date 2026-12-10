"""Backup sidecar serves the migration guard's requests (a58, plan 06afdc46 G16)
and reports every scheduled run (task 06b1aa53, Settings → About).

A real sidecar container in loop mode (hourly schedule far away, poll every
second) next to a throwaway Postgres. The app side is simulated with the same
DDL the guard uses: a request row must get a dump and the result written back.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from ocellio.db.migration_guard import _REQUESTS_DDL

REPO = Path(__file__).resolve().parents[2]
IMAGE = "ocellio-backup:test"

pytestmark = pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not available")


def _docker(*args: str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


@pytest.fixture
def stack(tmp_path, request):
    # Indirect parameter: seconds until the first scheduled run (default: far away).
    first_delay = getattr(request, "param", 3600)
    _docker("build", "-q", "-t", IMAGE, str(REPO / "backup"), timeout=600)
    tag = uuid.uuid4().hex[:8]
    net, pg, side = f"obr-net-{tag}", f"obr-pg-{tag}", f"obr-side-{tag}"
    out = tmp_path / "srv"
    out.mkdir()
    _docker("network", "create", net)

    def psql(sql: str, check: bool = True) -> str:
        return _docker("exec", pg, "psql", "-h", "127.0.0.1", "-U", "ocellio", "-d", "ocellio",
                       "-X", "-At", "-v", "ON_ERROR_STOP=1", "-c", sql, check=check).stdout.strip()

    try:
        _docker("run", "-d", "--name", pg, "--network", net, "-e", "POSTGRES_USER=ocellio",
                "-e", "POSTGRES_PASSWORD=pw", "-e", "POSTGRES_DB=ocellio", "pgvector/pgvector:pg16")
        for _ in range(60):
            if _docker("exec", pg, "pg_isready", "-h", "127.0.0.1", "-U", "ocellio", check=False).returncode == 0:
                break
            time.sleep(1)
        psql("create table nodes(id int); create table edges(id int); create table events(id int);"
             "insert into nodes values (1),(2);")
        public = next(line.split(": ", 1)[1] for line in
                      _docker("run", "--rm", "--entrypoint", "age-keygen", IMAGE).stderr.splitlines()
                      if line.startswith("Public key: "))
        _docker("run", "-d", "--name", side, "--network", net, "--user", f"{os.getuid()}:{os.getgid()}",
                "-v", f"{out}:/backup", "-e", "OCELLIO_INSTANCE=one", "-e", "OCELLIO_BACKUP_DIR=/backup/one",
                "-e", f"OCELLIO_BACKUP_FIRST_DELAY_S={first_delay}", "-e", "OCELLIO_BACKUP_POLL_S=1",
                "-e", f"OCELLIO_BACKUP_AGE_RECIPIENTS={public}", "-e", f"PGHOST={pg}", "-e", "PGUSER=ocellio",
                "-e", "PGDATABASE=ocellio", "-e", "PGPASSWORD=pw", IMAGE)
        yield {"psql": psql, "out": out / "one", "side": side}
    finally:
        _docker("rm", "-f", side, pg, check=False)
        _docker("network", "rm", net, check=False)


def _wait_finished(psql, rid: str, seconds: int = 60) -> list[str]:
    for _ in range(seconds * 2):
        row = psql(f"select ok, coalesce(file,''), coalesce(sha256,''), coalesce(error,'') "
                   f"from _backup_requests where id = '{rid}' and finished_at is not null")
        if row:
            return row.split("|")
        time.sleep(0.5)
    raise AssertionError("request not served in time")


def test_a_request_gets_a_fresh_dump(stack):
    psql = stack["psql"]
    time.sleep(3)  # the table does not exist yet: the sidecar must keep running
    assert _docker("inspect", "-f", "{{.State.Running}}", stack["side"]).stdout.strip() == "true"
    psql(_REQUESTS_DDL)
    rid = str(uuid.uuid4())
    psql(f"insert into _backup_requests (id, reason) values ('{rid}', 'pre-migration: 9001_x.sql')")
    ok, file, sha, error = _wait_finished(psql, rid)
    assert ok == "t" and error == ""
    dump = stack["out"] / file
    assert dump.is_file()
    assert hashlib.sha256(dump.read_bytes()).hexdigest() == sha
    # Exactly one dump: the hourly schedule did not run, only the request.
    assert len(list(stack["out"].glob("ocellio-one-*.dump.age"))) == 1


def test_a_failed_dump_is_reported_back(stack):
    psql = stack["psql"]
    psql(_REQUESTS_DDL)
    psql("drop table nodes")  # the sidecar counts nodes first: the run fails
    rid = str(uuid.uuid4())
    psql(f"insert into _backup_requests (id, reason) values ('{rid}', 'pre-migration: 9001_x.sql')")
    ok, file, _, error = _wait_finished(psql, rid)
    assert ok == "f" and file == ""
    assert "nodes" in error
    assert not list(stack["out"].glob("ocellio-one-*.dump.age"))


@pytest.mark.parametrize("stack", [5], indirect=True)
def test_a_scheduled_run_is_reported_and_never_answers_a_request(stack):
    psql = stack["psql"]
    psql(_REQUESTS_DDL)                       # the app creates it on every start
    for _ in range(120):
        row = psql("select ok, coalesce(file,''), coalesce(sha256,''), finished_at is not null "
                   "from _backup_requests where reason = 'scheduled'")
        if row:
            break
        time.sleep(0.5)
    else:
        raise AssertionError("scheduled run not reported")
    ok, file, sha, finished = row.split("|")
    assert ok == "t" and finished == "t"
    assert hashlib.sha256((stack["out"] / file).read_bytes()).hexdigest() == sha
    # No open row: serve_request has nothing to pick up from the report.
    assert psql("select count(*) from _backup_requests where finished_at is null") == "0"
