"""Unit tests for _resolve_migrations_dir — no DB required."""
import os
from pathlib import Path


def test_resolve_uses_env_var(tmp_path, monkeypatch):
    """When OCELLIO_MIGRATIONS_DIR is set it must be returned as-is."""
    monkeypatch.setenv("OCELLIO_MIGRATIONS_DIR", str(tmp_path))
    # Re-import so the function runs with the patched env
    from importlib import reload
    import ocellio.db.migrate as m
    reload(m)
    result = m._resolve_migrations_dir()
    assert result == tmp_path


def test_resolve_finds_source_tree_path(monkeypatch):
    """Without env var, resolver must find the migrations dir that contains *.sql files."""
    monkeypatch.delenv("OCELLIO_MIGRATIONS_DIR", raising=False)
    from importlib import reload
    import ocellio.db.migrate as m
    reload(m)
    result = m._resolve_migrations_dir()
    assert result.is_dir(), f"Expected a directory, got: {result}"
    sql_files = list(result.glob("*.sql"))
    assert sql_files, f"No *.sql files found in resolved dir: {result}"
