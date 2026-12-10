"""Leak guard rules (task 06b09312-01e1): what counts as internal, what not.

The real internal domains live in the CI secret LEAK_GUARD_PRIVATE_DOMAINS,
never in this repository; these tests use made-up ones."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "leak_guard.py"
_spec = importlib.util.spec_from_file_location("leak_guard", _PATH)
leak_guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(leak_guard)

FAKE = ("internal.example", "app.corp.test", "buildbox")


def _cats(text: str, domains: tuple[str, ...] = FAKE) -> list[str]:
    return [cat for _, cat in leak_guard.scan_text(text, domains)]


@pytest.mark.parametrize("text,cat", [
    ("see https://wiki.internal.example/entities", "internal-domain"),
    ("deploy to app.corp.test", "internal-domain"),
    ("ssh buildbox", "internal-domain"),
    ("node at 192.168.1.237", "private-ip"),
    ("mail ops@somecompany.de", "email"),
])
def test_internal_names_are_found(text, cat):
    assert _cats(text) == [cat]


@pytest.mark.parametrize("text", [
    "brand site ocellio.app and ocellio.com",
    "other.corp.test is not on the list, corp.test neither",
    "trust 10.0.0.0/8 and 172.16.0.0/12 and 192.168.0.0/16",
    "docker bridge 172.17.0.1",
    "dsn postgres://u:p@10.0.0.7/db",
    "user@example.com, a@b.test, x@db.internal, admin@internal.ocellio",
    "git@github.com:org/repo.git",
    "pip install pkg==1.0 # pkg@0.12.20",
])
def test_generic_values_pass(text):
    assert _cats(text) == []


def test_without_a_list_no_domain_is_internal():
    assert _cats("see https://wiki.internal.example", domains=()) == []


def test_the_list_comes_from_the_environment():
    env = {leak_guard.ENV_DOMAINS: " Internal.Example, app.corp.test ,, buildbox "}
    assert leak_guard.private_domains(env) == FAKE
    assert leak_guard.private_domains({}) is None
    assert leak_guard.private_domains({leak_guard.ENV_DOMAINS: " , "}) is None


def test_a_malformed_entry_is_refused_without_repeating_it():
    env = {leak_guard.ENV_DOMAINS: "internal.example, not a/domain"}
    with pytest.raises(leak_guard.ConfigError) as err:
        leak_guard.private_domains(env)
    assert "entry 2" in str(err.value) and "not a/domain" not in str(err.value)


def _run(extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items()
           if k not in (leak_guard.ENV_DOMAINS, "CI", "GITHUB_ACTIONS")}
    return subprocess.run([sys.executable, str(_PATH), "--count"], env={**env, **extra_env},
                          capture_output=True, text=True, timeout=60)


def test_ci_fails_closed_without_the_list():
    out = _run({"GITHUB_ACTIONS": "true"})
    assert out.returncode == 2
    assert leak_guard.ENV_DOMAINS in out.stderr and "fail closed" in out.stderr


def test_local_run_only_warns_without_the_list():
    out = _run({})
    assert out.returncode in (0, 1)              # findings decide, not the missing list
    assert "warning" in out.stderr and leak_guard.ENV_DOMAINS in out.stderr


def test_ci_with_the_list_scans():
    out = _run({"GITHUB_ACTIONS": "true", leak_guard.ENV_DOMAINS: ",".join(FAKE)})
    assert out.returncode in (0, 1) and "warning" not in out.stderr


def test_private_paths_are_skipped():
    files = leak_guard._public_files()
    assert "deploy/coolify/docker-compose.yml" in files          # public, sanitized (2026-11-28)
    assert not any(f.startswith(("nas/", "docs/plans/")) for f in files)
    assert "README.md" in files


def test_public_tree_is_clean():
    """No tracked public file names internal infrastructure; the internal
    domains count only where LEAK_GUARD_PRIVATE_DOMAINS is set. Run
    `python scripts/leak_guard.py` for the list."""
    domains = leak_guard.private_domains() or ()
    findings = []
    for f in leak_guard._public_files():
        try:
            text = (leak_guard.ROOT / f).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        findings += [f"{f}:{n}: {cat}" for n, cat in leak_guard.scan_text(text, domains)]
    assert findings == []
