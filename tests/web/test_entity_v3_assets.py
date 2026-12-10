"""Puls v3 a44 — static parts of the entity page: keys.js runs over the new
connection rows (WP-1 F018: the dead selector ``a.entity-card`` is gone,
knowledge hits and provenance remain), knowledge.js remembers the timestamp ``ts``
of every viewed entity (spec §7, no new recent.js). The
round kind badge with a white initial (spec §4.3) has been supplied since the acceptance
solely by ``.kb`` from explorer.css (test_entity_kind_badge_source.py)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import ocellio.web
from ocellio.auth.sessions import COOKIE_NAME

_STATIC = Path(ocellio.web.__file__).parent / "static"


def _read(name: str) -> str:
    return (_STATIC / name).read_text(encoding="utf-8")


def _selector() -> str:
    m = re.search(r'var SELECTOR = "([^"]+)";', _read("keys.js"))
    assert m, "keys.js ohne SELECTOR"
    return m.group(1)


def test_keys_selector_targets_the_v3_rows_and_drops_the_dead_card():
    parts = [p.strip() for p in _selector().split(",")]
    assert "a.entity-card" not in parts
    assert ".connection-row > a.conn-link" in parts
    assert "a.wsn-hit" in parts
    assert ".trail-row > a" in parts


@pytest.mark.asyncio
async def test_rendered_rows_match_the_keys_selector(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    a = await seed_node(title="Tastatur A")
    b = await seed_node(title="Tastatur B")
    await seed_edge(a, b, label="depends_on")
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user())}) as c:
        html = (await c.get(f"/entities/{a}")).text
    # .connection-row > a.conn-link: the link is a direct child of the row
    assert re.search(r'<div class="connection-row[^"]*"[^>]*>\s*<a class="conn-link" '
                     rf'href="/entities/{b}"', html)


def test_seen_list_stores_a_timestamp():
    js = _read("knowledge.js")
    entry = re.search(r"var entry = \{(.*?)\};", js, re.S)
    assert entry and re.search(r"\bts:\s*Date\.now\(\)", entry.group(1))

