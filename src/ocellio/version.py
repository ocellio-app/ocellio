"""Release identity surfaced at runtime (GET /health) so the deployed version is
verifiable without shelling into the container or querying the deploy platform.

version: the packaged version (pyproject) baked into the image at build time.
commit:  the deployed git SHA — OCELLIO_GIT_SHA if set, else a hosting platform's
         per-deploy SOURCE_COMMIT (see settings.git_sha); 'unknown' in a plain
         source-tree run.
release: a human release tag (OCELLIO_RELEASE) or 'v<version>' as a fallback.
"""
from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version as _pkg_version

from ocellio.settings import settings

# Fallback when package metadata is absent (e.g. a bare source-tree run without
# an installed dist). Kept in sync with pyproject [project].version.
_FALLBACK_VERSION = "2.0.0a13"


def app_version() -> str:
    try:
        return _pkg_version("ocellio")
    except PackageNotFoundError:
        return _FALLBACK_VERSION


def build_commit() -> str:
    return settings.git_sha or "unknown"


def release_tag() -> str:
    return settings.release or f"v{app_version()}"


def release_info() -> dict:
    return {
        "version": app_version(),
        "commit": build_commit(),
        "release": release_tag(),
    }
