"""Guards for the lock-based production build (F053).

Production installs exactly what uv.lock pins, so the lock is the security
surface Dependabot reports on. These tests keep it honest without a uv binary:

- the ocellio entry in uv.lock records the same requirements as
  pyproject.toml (a stale lock would ship old specifiers — `uv lock --check`
  failed that way on 2026-09-29, the lock still carried 2.0.0a19),
- no locked version sits below the fix versions of the 2026-09-29 alerts,
- direct dependencies whose next major is untested carry an upper bound.
"""
from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

REPO = Path(__file__).resolve().parents[1]

# Dependabot alerts 2026-09-29 (all from uv.lock, scope runtime) → first fixed version.
FIX_FLOORS: dict[str, str] = {
    "anyio": "4.14.2",
    "starlette": "1.3.1",
    "cryptography": "50.0.0",
    "pyasn1": "0.6.4",
    "mcp": "1.28.1",
    "pydantic-settings": "2.14.2",
    "python-multipart": "0.0.31",
}

# Next major never ran against the suite → must stay capped until it has.
MAJOR_CAPPED = ("mcp", "webauthn")

ReqKey = tuple[str, frozenset[str], str | None]


# Projects whose image installs from their own uv.lock: the app (F053) and the
# embedding sidecar (a69, incident 06b045ce — unpinned transformers crashed it).
LOCKED_PROJECTS = {"app": REPO, "sidecar": REPO / "sidecar"}


def _pyproject(root: Path = REPO) -> dict[str, Any]:
    with open(root / "pyproject.toml", "rb") as fh:
        return tomllib.load(fh)


def _lock(root: Path = REPO) -> dict[str, Any]:
    with open(root / "uv.lock", "rb") as fh:
        return tomllib.load(fh)


def _lock_package(lock: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [p for p in lock["package"] if p["name"] == canonicalize_name(name)]
    assert len(matches) == 1, f"{name}: expected exactly one entry in uv.lock, got {len(matches)}"
    return matches[0]


def _pyproject_requirements(root: Path = REPO) -> dict[ReqKey, SpecifierSet]:
    project = _pyproject(root)["project"]
    groups: dict[str | None, list[str]] = {None: project["dependencies"]}
    groups.update(project.get("optional-dependencies", {}))
    result: dict[ReqKey, SpecifierSet] = {}
    for extra, lines in groups.items():
        for line in lines:
            req = Requirement(line)
            assert req.marker is None, (
                f"{line!r}: environment markers are not compared by this guard — extend it"
            )
            key = (canonicalize_name(req.name), frozenset(req.extras), extra)
            result[key] = req.specifier
    return result


def _extra_of(marker: str | None) -> str | None:
    if marker is None:
        return None
    prefix = "extra == '"
    assert marker.startswith(prefix) and marker.endswith("'"), (
        f"unexpected marker in uv.lock requires-dist: {marker!r} — extend the guard"
    )
    return marker[len(prefix):-1]


def _locked_requirements(root: Path = REPO) -> dict[ReqKey, SpecifierSet]:
    project_name = _pyproject(root)["project"]["name"]
    entry = _lock_package(_lock(root), project_name)
    result: dict[ReqKey, SpecifierSet] = {}
    for req in entry["metadata"]["requires-dist"]:
        key = (
            canonicalize_name(req["name"]),
            frozenset(req.get("extras", [])),
            _extra_of(req.get("marker")),
        )
        result[key] = SpecifierSet(req.get("specifier", ""))
    return result


@pytest.mark.parametrize("project", LOCKED_PROJECTS)
def test_lock_requirements_match_pyproject(project: str) -> None:
    root = LOCKED_PROJECTS[project]
    declared = _pyproject_requirements(root)
    locked = _locked_requirements(root)
    assert declared.keys() == locked.keys(), (
        f"only in pyproject: {sorted(map(str, declared.keys() - locked.keys()))}; "
        f"only in uv.lock: {sorted(map(str, locked.keys() - declared.keys()))} — run `uv lock`"
    )
    drift = {
        key[0]: (str(declared[key]), str(locked[key]))
        for key in declared
        if declared[key] != locked[key]
    }
    assert not drift, f"specifier drift (pyproject, uv.lock): {drift} — run `uv lock`"


@pytest.mark.parametrize("name", LOCKED_PROJECTS)
def test_lock_records_the_pyproject_version(name: str) -> None:
    # uv writes the static [project].version into the lock and `uv lock --check`
    # fails when they differ — so a release bump without `uv lock` is caught here.
    root = LOCKED_PROJECTS[name]
    project = _pyproject(root)["project"]
    entry = _lock_package(_lock(root), project["name"])
    assert Version(entry["version"]) == Version(project["version"]), (
        f"uv.lock records {entry['version']}, pyproject says {project['version']} — run `uv lock`"
    )


def test_locked_versions_are_not_below_the_alert_fixes() -> None:
    lock = _lock()
    too_old = {
        name: _lock_package(lock, name)["version"]
        for name, floor in FIX_FLOORS.items()
        if Version(_lock_package(lock, name)["version"]) < Version(floor)
    }
    assert not too_old, f"locked below the fix version: {too_old} (floors: {FIX_FLOORS})"


def test_untested_majors_are_capped() -> None:
    specs = {
        canonicalize_name(Requirement(line).name): Requirement(line).specifier
        for line in _pyproject()["project"]["dependencies"]
    }
    uncapped = [
        name for name in MAJOR_CAPPED
        if not any(spec.operator in ("<", "<=", "==", "~=") for spec in specs[name])
    ]
    assert not uncapped, f"no upper bound for {uncapped} — an untested major could ship"


def test_directly_imported_cryptography_is_declared() -> None:
    # src/ocellio/crypto.py imports cryptography.fernet (F053): relying on it
    # arriving transitively via webauthn/pyjwt would break silently if they drop it.
    names = {canonicalize_name(Requirement(line).name)
             for line in _pyproject()["project"]["dependencies"]}
    assert "cryptography" in names
