"""Readability a43: the neighbourhood of the project page places ring 2 (nodes in
other projects) next to its neighbours on ring 1 — evenly distributed,
the coloured edges ran straight across the circle. The calculation lives in its
own file (ego.js has a line budget, test_ego.py); ego.js calls it only
with marking, the entity page stays unchanged. The geometry is checked by
tests/e2e/test_projekt_ego_lesbar.py in the browser."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.templates import ASSET_V

_STATIC = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"


@pytest.mark.asyncio
async def test_ring2_module_is_served_and_csp_clean(client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as cl:
        r = await cl.get(f"/assets/{ASSET_V}/ego-ring2.js")
    assert r.status_code == 200
    src = r.text
    assert "window.OcellioEgo.alignRing2 = alignRing2" in src
    for banned in ("innerHTML", "eval(", "document.write", "fetch(", "style."):
        assert banned not in src


def test_ego_js_aligns_ring2_only_with_marks():
    src = (_STATIC / "ego.js").read_text()
    calls = re.findall(r".*OcellioEgo\.alignRing2\(.*", src)
    assert len(calls) == 1
    assert calls[0].strip().startswith("if (marks && window.OcellioEgo)")
    # Call directly after the even distribution of ring 2.
    assert src.index("placeRing(shown2, R2, pos);") < src.index("OcellioEgo.alignRing2(")


@pytest.mark.asyncio
async def test_project_page_loads_ring2_before_ego(client_factory, seed_user, mint_session,
                                                   seed_node):
    tok = await mint_session(await seed_user())
    p = await seed_node(kind="project", title="Alpha")
    e = await seed_node(kind="document", title="Doku")
    async with client_factory({COOKIE_NAME: tok}) as cl:
        project = await cl.get(f"/projects/{p}")
        entity = await cl.get(f"/entities/{e}")
    ring2 = f'<script src="/assets/{ASSET_V}/ego-ring2.js"></script>'
    ego = f'<script src="/assets/{ASSET_V}/ego.js"></script>'
    assert ring2 in project.text and project.text.index(ring2) < project.text.index(ego)
    assert ring2 not in entity.text            # entity page: ego without marking


def test_ring2_spacing_keeps_the_tap_circles_apart():
    """Review a43: SEP 32 let the invisible 44 px tap circles of two
    ring-2 nodes overlap — a tap next to one selected the other.
    SEP is coupled to HIT from ego.js."""
    hit = int(re.search(r"var HIT = (\d+);", (_STATIC / "ego.js").read_text()).group(1))
    sep = int(re.search(r"var SEP = (\d+);", (_STATIC / "ego-ring2.js").read_text()).group(1))
    assert sep == 2 * hit
    # On a phone the tap radius grows (hitRadius, a44): ego.js passes it along.
    ego = (_STATIC / "ego.js").read_text()
    assert re.search(r"alignRing2\(shown2, on1, edges, pos, C, R2, 2 \* hitR\)", ego)
