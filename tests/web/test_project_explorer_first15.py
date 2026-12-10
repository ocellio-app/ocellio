"""Acceptance a43, question 1 (owner 2026-10-08): the edge explorer shows 15 rows first
on desktop too, below it „N weitere Kanten zeigen" — the same
:target mechanism as on the phone with ten rows. This moves the history
up; filters, „weitere 50 laden" and expanding stay unchanged.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from ocellio.auth.sessions import COOKIE_NAME

_CSS = (Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"
        / "explorer.css").read_text()


async def _page(client_factory, seed_user, mint_session, seed_node, seed_edge, n_edges):
    proj = await seed_node(kind="project", title="Projekt")
    ids = []
    for i in range(n_edges + 1):
        nid = await seed_node(kind="document", title=f"Doku {i:02d}")
        await seed_edge(nid, proj, label="part_of")
        ids.append(nid)
    for i in range(n_edges):
        await seed_edge(ids[i], ids[i + 1], label="mentions")
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        return await c.get(f"/projects/{proj}")


def _more(html: str, cls: str) -> str | None:
    m = re.search(rf'<p class="kx-foot {cls}"><a href="#kanten-alle">([^<]+)</a></p>', html)
    return m.group(1) if m else None


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_desktop_and_phone_each_name_their_rest(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    r = await _page(client_factory, seed_user, mint_session, seed_node, seed_edge, 20)
    assert r.text.count('<details class="kx-row') == 20
    assert _more(r.text, "kx-desk-more") == "5 weitere Kanten zeigen"
    assert _more(r.text, "kx-mobile-more") == "10 weitere Kanten zeigen"


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_sixteen_rows_say_one_more_edge(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    r = await _page(client_factory, seed_user, mint_session, seed_node, seed_edge, 16)
    assert _more(r.text, "kx-desk-more") == "1 weitere Kante zeigen"


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_up_to_fifteen_rows_need_no_desktop_link(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    r = await _page(client_factory, seed_user, mint_session, seed_node, seed_edge, 15)
    assert _more(r.text, "kx-desk-more") is None
    assert _more(r.text, "kx-mobile-more") == "5 weitere Kanten zeigen"


def _media(css: str, query: str) -> str:
    """All blocks of a media query one after another (without nested ones)."""
    out = []
    for m in re.finditer(re.escape(query) + r"\s*\{", css):
        depth, i = 1, m.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(css[i], 0)
            i += 1
        out.append(css[m.end():i - 1])
    return "\n".join(out)


def test_css_hides_rows_after_fifteen_on_desktop_until_target():
    desk = _media(_CSS, "@media (min-width: 768px)")
    assert re.search(r"\.kx-card \.kx-row:nth-of-type\(n\+16\)\s*\{\s*display:\s*none", desk)
    assert re.search(r"\.kx-card:target \.kx-row\s*\{\s*display:\s*block", desk)
    assert re.search(r"\.kx-card:target \.kx-desk-more\s*\{\s*display:\s*none", desk)
    assert re.search(r"(^|\n)\s*\.kx-desk-more\s*\{\s*display:\s*block", desk)
    phone = _media(_CSS, "@media (max-width: 767px)")
    assert ".kx-card .kx-row:nth-of-type(n+11)" in phone
    assert ".kx-desk-more" not in phone             # on the phone only the ten-row link applies
