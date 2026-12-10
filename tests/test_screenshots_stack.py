"""scripts/screenshots.py starts its own throwaway Postgres container; like the
pytest fixture (tests/e2e/conftest.py) it must allow that container's host for
the seed's host guard — outside Docker Desktop the host is not localhost
(e.g. 172.17.0.1) and the seed would refuse. Standard suite: no Docker, no
browser, the stack is faked."""
from __future__ import annotations

import importlib.util
import sys
from contextlib import contextmanager
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests" / "e2e"))
import e2e_stack  # noqa: E402

_spec = importlib.util.spec_from_file_location("screenshots_stack_under_test",
                                               REPO / "scripts" / "screenshots.py")
shots = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = shots     # dataclasses resolve annotations via sys.modules
_spec.loader.exec_module(shots)


def test_capture_stack_allows_its_own_container_host(monkeypatch, tmp_path):
    seen: dict = {}

    @contextmanager
    def fake_postgres():
        yield "postgresql://ocellio:x@172.17.0.1:32771/ocellio"

    @contextmanager
    def fake_demo_stack(admin_dsn, log_dir, **kwargs):
        seen.update(admin_dsn=admin_dsn, **kwargs)
        yield "stack"

    monkeypatch.setattr(e2e_stack, "postgres", fake_postgres)
    monkeypatch.setattr(e2e_stack, "demo_stack", fake_demo_stack)
    with shots._demo_stack(tmp_path, port=18765) as stack:
        assert stack == "stack"
    assert seen["extra_hosts"] == {"172.17.0.1"}
    assert seen["port"] == 18765
