"""Guard against the package-data gap class of bug.

The app runs from site-packages in the Docker image (pip install in the
builder stage) while tests import via pythonpath=src — so a template or
static asset missing from [tool.setuptools.package-data] serves fine in
every test and 404s ONLY in production (hit live 2026-06-10: the new
static/icons/ subdirectory was not covered by "static/*", which does not
recurse).

This test mirrors setuptools' path-aware glob semantics (* does not cross
'/'; ** does) and asserts every file that exists under the packaged data
directories is matched by at least one declared pattern.
"""
from __future__ import annotations

import tomllib
from fnmatch import fnmatchcase
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PKG_DIRS = {
    "ocellio.web": REPO / "src" / "ocellio" / "web",
    "ocellio.seeds": REPO / "src" / "ocellio" / "seeds",
}
# Only these trees inside the packages carry data files the app serves.
DATA_SUBDIRS = {"templates", "static", "skills"}


def _path_matches(pattern: str, rel_path: str) -> bool:
    """Path-aware glob match: '*' stays within one segment, '**' crosses."""
    pseg, fseg = pattern.split("/"), rel_path.split("/")

    def match(pi: int, fi: int) -> bool:
        if pi == len(pseg):
            return fi == len(fseg)
        if pseg[pi] == "**":
            return any(match(pi + 1, k) for k in range(fi, len(fseg) + 1))
        if fi == len(fseg):
            return False
        return fnmatchcase(fseg[fi], pseg[pi]) and match(pi + 1, fi + 1)

    return match(0, 0)


def test_all_data_files_are_covered_by_package_data():
    with open(REPO / "pyproject.toml", "rb") as fh:
        config = tomllib.load(fh)
    package_data = config["tool"]["setuptools"]["package-data"]

    missing: list[str] = []
    for pkg, pkg_dir in PKG_DIRS.items():
        patterns = package_data.get(pkg, [])
        for sub in DATA_SUBDIRS:
            root = pkg_dir / sub
            if not root.is_dir():
                continue
            for f in sorted(root.rglob("*")):
                if not f.is_file() or f.name == ".DS_Store":
                    continue
                rel = f.relative_to(pkg_dir).as_posix()
                if not any(_path_matches(p, rel) for p in patterns):
                    missing.append(f"{pkg}: {rel}")

    assert not missing, (
        "Files exist on disk but are NOT covered by [tool.setuptools.package-data] "
        "— they will be silently dropped from the wheel/Docker image and 404 in "
        "production:\n  " + "\n  ".join(missing)
    )
