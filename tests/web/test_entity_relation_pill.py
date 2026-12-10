"""Readability entity page (acceptance a44, ADR 06ac77fd): group heads carry the
raw label of the relation (spec §4.3) as a calm pill; the colour comes from the
family of the relation (``connections.rel_family``) via a class on the
group — no inline style (CSP), unknown relations stay neutral."""
from __future__ import annotations

import re

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.connections import group_connections, rel_family


@pytest.mark.parametrize(("relation", "family"), [
    ("part_of", "struct"), ("contains", "struct"), ("supersedes", "prov"),
    ("derived_from", "prov"), ("depends_on", "dep"), ("blocks", "dep"),
    ("implements", "work"), ("mentions", "other"), ("relates_to", "other"),
    ("frisch_erfunden", "other"),
])
def test_rel_family(relation, family):
    assert rel_family(relation) == family


def test_groups_carry_their_family():
    rows = [{"relation": rel, "direction": "out", "peer_title": rel, "peer_id": rel}
            for rel in ("depends_on", "mentions", "derived_from")]
    out = group_connections(rows)
    assert [(g["rel"], g["family"]) for g in out["groups"]] == [
        ("depends_on", "dep"), ("mentions", "other")]
    assert [(g["rel"], g["family"]) for g in out["provenance_groups"]] == [
        ("derived_from", "prov")]


@pytest.mark.asyncio
async def test_rendered_group_has_the_family_class(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    a = await seed_node(title="Pill A")
    b = await seed_node(title="Pill B")
    await seed_edge(a, b, label="depends_on")
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user())}) as c:
        html = (await c.get(f"/entities/{a}")).text
    assert re.search(r'<div class="conn-group rf-dep">\s*<h3 class="conn-group-h">'
                     r'<span class="rel-raw">depends_on</span>', html)
    assert "style=" not in html[html.index('id="verbindungen"'):]
