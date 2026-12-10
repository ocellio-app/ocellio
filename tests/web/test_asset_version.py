"""Tripwire: static assets ↔ ASSET_V coupling (lesson 2026-08-01).

Cloudflare caches assets PATH-based (/assets/<ASSET_V>/…). If a
CSS/JS file changes without an ASSET_V bump, prod serves new markup with the old stylesheet
from the edge cache — invisible locally, broken live (happened with the
selector grid fix 9425f8b; found on prod by the owner).

This test ties a fingerprint of all static/ files to the current
ASSET_V. Every static change turns it red until BOTH are updated:
bump ASSET_V in templates.py AND update the fixture below —
`python tests/web/test_asset_version.py` prints the new entry.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

_STATIC = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"

# Nach jedem bewussten Asset-Release aktualisieren (siehe Docstring).
PINNED_ASSET_V = "r87-neutral"
PINNED_STATIC_SHA256 = "fb68fbba4d1c74b0df377fc3274d5e2cea2237b0b81401c8863ecaa03b34d7f9"


def _static_fingerprint() -> str:
    h = hashlib.sha256()
    for f in sorted(_STATIC.rglob("*")):
        if f.is_file():
            h.update(f.name.encode())
            h.update(f.read_bytes())
    return h.hexdigest()


def test_static_changes_require_asset_v_bump():
    from ocellio.web.templates import ASSET_V

    fingerprint = _static_fingerprint()
    assert ASSET_V == PINNED_ASSET_V and fingerprint == PINNED_STATIC_SHA256, (
        "static/ changed or ASSET_V was bumped without updating this fixture. "
        "Cloudflare caches by path: a CSS/JS change WITHOUT an ASSET_V bump never "
        "reaches production. Fix: (1) bump ASSET_V in src/ocellio/web/templates.py, "
        "(2) update PINNED_ASSET_V and PINNED_STATIC_SHA256 here "
        f"(now: ASSET_V={ASSET_V!r}, fingerprint={fingerprint!r})."
    )


if __name__ == "__main__":
    from ocellio.web.templates import ASSET_V

    print(f'PINNED_ASSET_V = "{ASSET_V}"')
    print(f'PINNED_STATIC_SHA256 = "{_static_fingerprint()}"')
