"""Review a41 (visual), small text findings of the Puls: the stats footer never
wraps in the middle of a figure („· 5" / „Aktionen/7 d"); texts truncated
by ellipsis (tile title, „Was zuletzt", counter sub-line) carry the
full text as a title tooltip."""
from __future__ import annotations

import re

import pytest


async def _page(client_factory, mint_session, seed_user, seed_node, seed_edge, seed_event):
    proj = await seed_node(kind="project", title="Textprojekt mit einem recht langen Namen")
    doc = await seed_node(kind="document", title="Textdokument")
    await seed_edge(doc, proj, label="part_of")
    await seed_event(doc, event_type="node_created", actor="a1")
    async with client_factory(
            cookies={"ocellio_session": await mint_session(await seed_user())}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    return r.text


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_stats_footer_keeps_each_figure_together(
        client_factory, mint_session, seed_user, seed_node, seed_edge, seed_event):
    html = await _page(client_factory, mint_session, seed_user, seed_node, seed_edge,
                       seed_event)
    footer = re.search(r'<footer class="pv-stats">(.*?)</footer>', html, re.S).group(1)
    figures = re.findall(r'<span class="pv-stat">([^<]+)</span>', footer)
    shapes = [re.sub(r"[\d.]+", "N", f) for f in figures]
    patterns = [r"N Entität(en)?", r"N Verbindung(en)?", r"N Art(en)?", r"Kurator: N offen",
                r"N Aktionen/N d"]   # real plurals since a90 (task 06b09311)
    assert len(shapes) == len(patterns)
    assert all(re.fullmatch(p, s) for p, s in zip(patterns, shapes)), shapes
    assert re.sub(r"<[^>]+>", "", footer).startswith(figures[0] + " · " + figures[1])


@pytest.mark.asyncio
async def test_truncated_texts_carry_the_full_text_as_title(
        client_factory, mint_session, seed_user, seed_node, seed_edge, seed_event):
    html = await _page(client_factory, mint_session, seed_user, seed_node, seed_edge,
                       seed_event)
    name = "Textprojekt mit einem recht langen Namen"
    assert f'<b class="tile-title" title="{name}" dir="auto">{name}</b>' in html
    # „Was zuletzt": text and when in separate spans (RC review), the title carries both
    last = re.search(r'<span class="tile-last" title="([^"]+)"><span class="tile-last-t">'
                     r'([^<]+)</span><span class="tile-last-rel">([^<]+)</span></span>', html)
    assert last and last.group(1) == f"{last.group(2)} {last.group(3)}"
    subs = re.findall(r'<span class="ctr-sub" title="([^"]+)">([^<]+)</span>', html)
    assert subs and all(t == v for t, v in subs)
