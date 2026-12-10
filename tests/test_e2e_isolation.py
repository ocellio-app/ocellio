"""Guards for the browser test net (Release T): Playwright is an opt-in extra.

- the `e2e` extra carries pytest-playwright, the `dev` extra does not — the
  shared dev venv and the standard suite never need Playwright or Chromium,
- the default collection skips tests/e2e (norecursedirs) while keeping
  pytest's own defaults; `pytest tests/e2e` still collects it explicitly,
- the production image exports the lock without extras, and in uv.lock the
  runtime dependency closure of ocellio contains no Playwright package.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO = Path(__file__).resolve().parents[1]
PLAYWRIGHT = {"playwright", "pytest-playwright", "pyee"}
PYTEST_DEFAULT_NORECURSE = {"*.egg", ".*", "_darcs", "build", "CVS", "dist",
                            "node_modules", "venv", "{arch}"}


def _pyproject() -> dict:
    with open(REPO / "pyproject.toml", "rb") as fh:
        return tomllib.load(fh)


def _names(lines: list[str]) -> set[str]:
    return {canonicalize_name(Requirement(line).name) for line in lines}


def test_playwright_lives_in_the_e2e_extra_only() -> None:
    extras = _pyproject()["project"]["optional-dependencies"]
    assert "pytest-playwright" in _names(extras["e2e"])
    assert not _names(extras["dev"]) & PLAYWRIGHT
    assert not _names(_pyproject()["project"]["dependencies"]) & PLAYWRIGHT


def test_default_collection_skips_tests_e2e() -> None:
    ini = _pyproject()["tool"]["pytest"]["ini_options"]
    norecurse = set(ini["norecursedirs"])
    assert "e2e" in norecurse
    assert PYTEST_DEFAULT_NORECURSE <= norecurse
    assert any(m.startswith("e2e:") for m in ini["markers"])


def test_dockerfile_exports_the_lock_without_extras() -> None:
    dockerfile = (REPO / "Dockerfile").read_text()
    exports = re.findall(r"uv export[^\n]*(?:\\\n[^\n]*)*", dockerfile)
    assert exports, "Dockerfile no longer runs uv export — extend this guard"
    for command in exports:
        assert "--extra" not in command and "--all-extras" not in command, command


def test_runtime_closure_in_the_lock_has_no_playwright() -> None:
    with open(REPO / "uv.lock", "rb") as fh:
        packages = {p["name"]: p for p in tomllib.load(fh)["package"]}
    root = packages["ocellio"]
    assert "e2e" in root.get("optional-dependencies", {})
    seen: set[str] = set()
    todo = [d["name"] for d in root.get("dependencies", [])]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        todo += [d["name"] for d in packages[name].get("dependencies", [])]
    assert not seen & PLAYWRIGHT, seen & PLAYWRIGHT
