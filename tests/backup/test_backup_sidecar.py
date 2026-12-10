"""Backup sidecar (ADR-BR 06ad35e1, WP-BR1a): pg_dump | age into a host directory.

Builds backup/Dockerfile and runs it against a throwaway pgvector:pg16 on a
private Docker network, the way it runs next to postgres in Coolify. The
contract under test: never a plaintext dump, every dump decrypts and restores,
a failed run leaves nothing half-written and never touches another run's
file, and pruning only removes dumps older than the retention.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
IMAGE = "ocellio-backup:test"
# Counter-checks build a deliberately broken copy instead of the real sidecar.
CONTEXT = Path(os.environ.get("OCELLIO_BACKUP_TEST_CONTEXT", REPO / "backup"))

pytestmark = pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not available")

# Containers run as the test user: the sidecar writes with umask 027, and plain
# Linux Docker (unlike Docker Desktop on the Mac) keeps the container's uid on
# the bind mount, so files written as uid 70 would be unreadable here.
ME = f"{os.getuid()}:{os.getgid()}"


def _docker(*args: str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory):
    _docker("build", "-q", "-t", IMAGE, str(CONTEXT), timeout=600)
    tag = uuid.uuid4().hex[:8]
    net, pg = f"ocb-net-{tag}", f"ocb-pg-{tag}"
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
                       "insert into nodes select generate_series(1,5); insert into edges select generate_series(1,2);"
                       "insert into events select generate_series(1,7);")
        keydir = tmp_path_factory.mktemp("agekey")
        keygen = _docker("run", "--rm", "--entrypoint", "age-keygen", IMAGE)
        (keydir / "key").write_text(keygen.stdout)
        public = next(line.split(": ", 1)[1] for line in keygen.stderr.splitlines() if line.startswith("Public key: "))
        yield {"net": net, "pg": pg, "keydir": keydir, "public": public}
    finally:
        _docker("rm", "-f", pg, check=False)
        _docker("network", "rm", net, check=False)


def _outdir(tmp_path: Path) -> Path:
    out = tmp_path / "out"
    out.mkdir()
    out.chmod(0o777)  # the container writes as uid 70 (postgres)
    return out


def _run(env, out: Path, *, recipients: str | None = None, password: str = "pw",
         extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    user = () if "--user" in extra else ("--user", ME)
    args = ["run", "--rm", "--network", env["net"], *user, "-v", f"{out}:/backup",
            "-e", "OCELLIO_INSTANCE=one", "-e", f"PGHOST={env['pg']}", "-e", "PGUSER=ocellio",
            "-e", "PGDATABASE=ocellio", "-e", f"PGPASSWORD={password}", *extra]
    if recipients is not None:
        args += ["-e", f"OCELLIO_BACKUP_AGE_RECIPIENTS={recipients}"]
    return _docker(*args, IMAGE, "once", check=False)


def _dumps(out: Path) -> list[Path]:
    return sorted(out.glob("ocellio-one-*.dump.age"))


def _restore_list(env, out: Path, dump: Path) -> str:
    result = _docker("run", "--rm", "--user", ME, "-v", f"{out}:/b", "-v", f"{env['keydir']}:/k",
                     "--entrypoint", "sh", IMAGE,
                     "-c", f"age -d -i /k/key /b/{dump.name} | pg_restore --list")
    return result.stdout


def test_refuses_to_start_without_a_recipient(env, tmp_path):
    out = _outdir(tmp_path)
    result = _run(env, out)
    assert result.returncode == 2
    assert "never a plaintext dump" in result.stderr
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("bad", ["age1xyz", "ssh-ed25519 AAAA", "age1" + "b" * 58])
def test_refuses_an_invalid_recipient(env, tmp_path, bad):
    out = _outdir(tmp_path)
    result = _run(env, out, recipients=f"{env['public']},{bad}")
    assert result.returncode == 2
    assert "invalid age recipient" in result.stderr
    assert list(out.iterdir()) == []


def test_auto_key_backs_up_encrypted_without_a_given_recipient(env, tmp_path):
    """Self-hosting (task 06b09312-1057): OCELLIO_BACKUP_AUTO_KEY=true creates one
    age identity next to the dumps, reuses it on the next run, and the dump
    decrypts with it. Without the flag the no-recipient refusal stays."""
    out = _outdir(tmp_path)
    auto = ("-e", "OCELLIO_BACKUP_AUTO_KEY=true")
    first = _run(env, out, extra=auto)
    assert first.returncode == 0, first.stderr
    key = out / "backup-key.txt"
    assert key.exists() and oct(key.stat().st_mode & 0o777) == "0o600"
    assert "copy it somewhere safe" in first.stdout
    body = key.read_text()
    second = _run(env, out, extra=auto)
    assert second.returncode == 0 and key.read_text() == body   # reused, not replaced
    dump = _dumps(out)[0]
    listed = _docker("run", "--rm", "--user", ME, "-v", f"{out}:/b", "--entrypoint", "sh", IMAGE,
                     "-c", f"age -d -i /b/backup-key.txt /b/{dump.name} | pg_restore --list")
    assert "TABLE public nodes" in listed.stdout


def test_creates_its_instance_directory_below_the_backup_root(env, tmp_path):
    # Compose mounts a fixed backup root and points OCELLIO_BACKUP_DIR at
    # /backup/<instance>; the first run creates that directory itself.
    out = _outdir(tmp_path)
    result = _run(env, out, recipients=env["public"], extra=("-e", "OCELLIO_BACKUP_DIR=/backup/one"))
    assert result.returncode == 0, result.stderr
    assert len(_dumps(out / "one")) == 1
    assert (out / "one" / "latest.json").exists()
    assert _dumps(out) == []


def test_dump_is_encrypted_checksummed_and_restorable(env, tmp_path):
    out = _outdir(tmp_path)
    result = _run(env, out, recipients=env["public"])
    assert result.returncode == 0, result.stderr
    [dump] = _dumps(out)
    data = dump.read_bytes()
    assert data.startswith(b"age-encryption.org/v1\n")
    assert b"PGDMP" not in data  # pg_dump custom-format magic must not appear in clear
    checksum = (out / f"{dump.name}.sha256").read_text().split()
    assert checksum == [hashlib.sha256(data).hexdigest(), dump.name]

    status = json.loads((out / "latest.json").read_text())
    assert status["ok"] is True
    assert status["instance"] == "one"
    assert status["file"] == dump.name
    assert status["bytes"] == len(data)
    assert status["sha256"] == checksum[0]
    assert status["counts"] == {"nodes": 5, "edges": 2, "events": 7}

    listing = _restore_list(env, out, dump)
    for table in ("nodes", "edges", "events"):
        assert f"TABLE DATA public {table} " in listing
    assert not list(out.glob("*.part"))


def test_two_recipients_each_decrypt(env, tmp_path):
    out = _outdir(tmp_path)
    second = tmp_path / "k2"
    second.mkdir()
    keygen = _docker("run", "--rm", "--entrypoint", "age-keygen", IMAGE)
    (second / "key").write_text(keygen.stdout)
    second_public = keygen.stderr.split("Public key: ", 1)[1].strip()
    assert _run(env, out, recipients=f"{env['public']}, {second_public}").returncode == 0
    [dump] = _dumps(out)
    assert "TABLE DATA public nodes " in _restore_list(env, out, dump)
    other = _docker("run", "--rm", "--user", ME, "-v", f"{out}:/b", "-v", f"{second}:/k",
                    "--entrypoint", "sh", IMAGE,
                    "-c", f"age -d -i /k/key /b/{dump.name} | pg_restore --list")
    assert "TABLE DATA public nodes " in other.stdout


def test_failed_run_leaves_no_partial_and_keeps_the_earlier_dump(env, tmp_path):
    out = _outdir(tmp_path)
    assert _run(env, out, recipients=env["public"]).returncode == 0
    [good] = _dumps(out)

    failed = _run(env, out, recipients=env["public"], password="wrong")
    assert failed.returncode == 1
    assert "backup: FAILED: " in failed.stdout
    assert _dumps(out) == [good]
    assert (out / f"{good.name}.sha256").exists()
    assert not list(out.glob("*.part"))
    status = json.loads((out / "latest.json").read_text())
    assert status["ok"] is False
    assert status["file"] is None
    assert "password authentication failed" in status["error"]


def _occupy_next_names(out: Path, seconds: int = 20) -> list[Path]:
    """Files under every name a run starting in the next seconds would pick:
    stands in for another run (the loop) that started in the same second."""
    start = int(time.time())
    taken = []
    for offset in range(seconds):
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(start + offset))
        path = out / f"ocellio-one-{stamp}.dump.age"
        path.write_bytes(b"other run")
        Path(f"{path}.sha256").write_text("other run")
        taken.append(path)
    return taken


def test_failure_in_the_same_second_never_deletes_another_runs_dump(env, tmp_path):
    out = _outdir(tmp_path)
    taken = _occupy_next_names(out)
    failed = _run(env, out, recipients=env["public"], password="wrong")
    assert failed.returncode == 1
    for path in taken:
        assert path.read_bytes() == b"other run"
        assert Path(f"{path}.sha256").read_text() == "other run"


def test_success_in_the_same_second_writes_beside_another_runs_dump(env, tmp_path):
    out = _outdir(tmp_path)
    taken = _occupy_next_names(out)
    assert _run(env, out, recipients=env["public"]).returncode == 0
    for path in taken:
        assert path.read_bytes() == b"other run"
    status = json.loads((out / "latest.json").read_text())
    ours = out / status["file"]
    assert ours not in taken
    assert ours.read_bytes().startswith(b"age-encryption.org/v1\n")


def test_prune_removes_only_dumps_older_than_keep_hours(env, tmp_path):
    out = _outdir(tmp_path)
    old = out / "ocellio-one-20260101T000000Z.dump.age"
    recent = out / "ocellio-one-20260102T000000Z.dump.age"
    foreign = out / "notes.txt"
    for path in (old, Path(f"{old}.sha256"), recent, Path(f"{recent}.sha256"), foreign):
        path.write_text("x")
    now = time.time()
    for path in (old, Path(f"{old}.sha256"), foreign):
        os.utime(path, (now - 49 * 3600, now - 49 * 3600))
    for path in (recent, Path(f"{recent}.sha256")):
        os.utime(path, (now - 47 * 3600, now - 47 * 3600))

    assert _run(env, out, recipients=env["public"], extra=("-e", "OCELLIO_BACKUP_KEEP_HOURS=48")).returncode == 0
    assert not old.exists() and not Path(f"{old}.sha256").exists()
    assert recent.exists() and Path(f"{recent}.sha256").exists()
    assert foreign.exists()  # only our own file pattern is pruned
    assert len(_dumps(out)) == 2  # recent + the new one


def _drill(out: Path, dump: Path, *, key_file: Path, latest: Path | None = None, cwd: Path | None = None):
    args = [str(REPO / "scripts" / "restore_drill.sh"), str(dump)] + ([str(latest)] if latest else [])
    environ = {**os.environ, "OCELLIO_DRILL_KEY_FILE": str(key_file), "OCELLIO_DRILL_IMAGE": IMAGE}
    return subprocess.run(args, capture_output=True, text=True, env=environ, timeout=600, cwd=cwd)


def test_restore_drill_restores_and_matches_latest_json(env, tmp_path):
    out = _outdir(tmp_path)
    assert _run(env, out, recipients=env["public"]).returncode == 0
    [dump] = _dumps(out)
    result = _drill(out, dump, key_file=env["keydir"] / "key", latest=out / "latest.json")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "restored: nodes=5 edges=2 events=7" in result.stdout
    assert result.stdout.rstrip().endswith("PASS")


def test_restore_drill_fails_with_the_wrong_key(env, tmp_path):
    out = _outdir(tmp_path)
    assert _run(env, out, recipients=env["public"]).returncode == 0
    [dump] = _dumps(out)
    wrong = tmp_path / "wrong"
    wrong.write_text(_docker("run", "--rm", "--entrypoint", "age-keygen", IMAGE).stdout)
    result = _drill(out, dump, key_file=wrong)
    assert result.returncode != 0
    assert "PASS" not in result.stdout


def test_restore_drill_fails_when_latest_json_names_another_dump(env, tmp_path):
    out = _outdir(tmp_path)
    assert _run(env, out, recipients=env["public"]).returncode == 0
    [dump] = _dumps(out)
    latest = json.loads((out / "latest.json").read_text())
    latest["file"] = "ocellio-one-19990101T000000Z.dump.age"
    other = tmp_path / "latest.json"
    other.write_text(json.dumps(latest))
    result = _drill(out, dump, key_file=env["keydir"] / "key", latest=other)
    assert result.returncode == 1
    assert "FAIL: latest.json describes" in result.stdout


@pytest.mark.parametrize("field,value", [
    ("events", "nodes[$(touch {canary})]"),   # executed by bash arithmetic before the fix
    ("nodes", -1),
    ("edges", 1.5),
    ("file", "x'; touch {canary}; '.dump.age"),
])
def test_restore_drill_treats_latest_json_as_untrusted(env, tmp_path, field, value):
    out = _outdir(tmp_path)
    assert _run(env, out, recipients=env["public"]).returncode == 0
    [dump] = _dumps(out)
    canary = tmp_path / "canary"
    latest = json.loads((out / "latest.json").read_text())
    if isinstance(value, str):
        value = value.format(canary=canary)
    if field == "file":
        latest["file"] = value
    else:
        latest["counts"][field] = value
    hostile = tmp_path / "latest.json"
    hostile.write_text(json.dumps(latest))
    result = _drill(out, dump, key_file=env["keydir"] / "key", latest=hostile)
    assert result.returncode == 1
    assert "FAIL: latest.json is malformed" in result.stdout
    assert not canary.exists()


def test_restore_drill_refuses_an_unexpected_dump_name(env, tmp_path):
    out = _outdir(tmp_path)
    assert _run(env, out, recipients=env["public"]).returncode == 0
    [dump] = _dumps(out)
    canary = tmp_path / "canary"
    hostile = out / "x'; touch canary; '.dump.age"  # relative: lands in the drill's cwd
    hostile.write_bytes(dump.read_bytes())
    result = _drill(out, hostile, key_file=env["keydir"] / "key", cwd=tmp_path)
    assert result.returncode == 1
    assert "unexpected dump name" in result.stderr
    assert not canary.exists()


@pytest.mark.parametrize("name,value", [("OCELLIO_INSTANCE", ""), ("OCELLIO_INSTANCE", "One/../x"),
                                        ("OCELLIO_BACKUP_INTERVAL_MIN", "0"),
                                        ("OCELLIO_BACKUP_KEEP_HOURS", "48h")])
def test_rejects_bad_configuration(env, tmp_path, name, value):
    out = _outdir(tmp_path)
    result = _run(env, out, recipients=env["public"], extra=("-e", f"{name}={value}"))
    assert result.returncode == 2
    assert list(out.iterdir()) == []


def test_an_instance_uid_writes_only_its_own_directory(env):
    # Task 06ad4907: on a shared server each instance's sidecar runs as its own UID
    # (compose `user:`), its directory is 2750 <uid>:ocellio-backup and the root is
    # not writable for it. A Docker volume, so Linux permissions apply on any host.
    vol = f"ocb-vol-{uuid.uuid4().hex[:8]}"
    old = "ocellio-other-20261001T000000Z.dump.age"

    def root(script: str) -> subprocess.CompletedProcess[str]:
        return _docker("run", "--rm", "--user", "0", "-v", f"{vol}:/v", "--entrypoint", "sh", IMAGE, "-c", script)

    def sidecar(instance: str) -> subprocess.CompletedProcess[str]:
        return _docker("run", "--rm", "--network", env["net"], "--user", "7005:7005", "-v", f"{vol}:/backup",
                       "-e", f"OCELLIO_INSTANCE={instance}", "-e", f"OCELLIO_BACKUP_DIR=/backup/{instance}",
                       "-e", "OCELLIO_BACKUP_KEEP_HOURS=1", "-e", f"OCELLIO_BACKUP_AGE_RECIPIENTS={env['public']}",
                       "-e", f"PGHOST={env['pg']}", "-e", "PGUSER=ocellio", "-e", "PGDATABASE=ocellio",
                       "-e", "PGPASSWORD=pw", IMAGE, "once", check=False)

    _docker("volume", "create", vol)
    try:
        root("chown 0:0 /v && chmod 755 /v && mkdir /v/five /v/other"
             " && chown 7005:7100 /v/five && chown 7006:7100 /v/other && chmod 2750 /v/five /v/other"
             f" && touch -d 2026-10-01 /v/other/{old} && chown 7006:7100 /v/other/{old}")

        own = sidecar("five")
        assert own.returncode == 0, own.stderr
        # Another instance's directory: no write, and its old dump survives the prune.
        assert sidecar("other").returncode == 1
        # The root: no new instance directory either.
        assert sidecar("new").returncode == 1

        listing = root("stat -c '%u:%g %a %n' /v/five/* /v/other/* && ls /v").stdout
        dumps = [line for line in listing.splitlines() if line.endswith(".dump.age")]
        assert any(line.startswith("7005:7100 640 /v/five/ocellio-five-") for line in dumps), listing
        assert f"/v/other/{old}" in listing
        assert "new" not in listing.split()
        assert [line for line in dumps if line.startswith("7005:") and "/v/other/" in line] == []
    finally:
        _docker("volume", "rm", "-f", vol, check=False)
