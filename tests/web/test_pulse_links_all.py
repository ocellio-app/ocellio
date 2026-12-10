"""Review a41, finding 2: ``?alle=1`` („letzte 14 Tage laden") is preserved on the
filter links — actor/type dropdowns, tiles and „+N weitere" —, otherwise
a click on an older group lands on a page that hides exactly this
group again behind „Ältere Tage ausgeblendet". „+N weitere" leads
to the type filter; there the expander shows all captured entries of the
group instead of three again, and a link to the same page is dropped."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest


async def _scene(pool, seed_user, seed_node, seed_edge, seed_event) -> tuple[str, str]:
    """Project with a fresh group and a six-day-old group of
    six created documents (one actor, one day); marker one hour ago."""
    proj = await seed_node(kind="project", title="Archivprojekt")
    now = datetime.now(timezone.utc)
    fresh = await seed_node(kind="document", title="Frisch")
    await seed_edge(fresh, proj, label="part_of")
    await seed_event(fresh, event_type="node_updated", actor="neu",
                     created_at=now - timedelta(minutes=5))
    for i in range(6):
        d = await seed_node(kind="document", title=f"AltDoc {i}")
        await seed_edge(d, proj, label="part_of")
        await seed_event(d, event_type="node_created", actor="alt",
                         created_at=now - timedelta(days=6, minutes=i))
    uid = await seed_user()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET pulse_seen_last = now() - interval '1 hour' "
                           "WHERE id = $1::uuid", uid)
    return proj, uid


async def _get(client_factory, mint_session, uid, path):
    async with client_factory(cookies={"ocellio_session": await mint_session(uid), "ocellio_lang": "de"}) as c:
        r = await c.get(path)
    assert r.status_code == 200
    return r.text


def _old_panel(html: str) -> str:
    return html.split("AltDoc", 1)[1].split("</details>", 1)[0]


@pytest.mark.asyncio
async def test_more_link_and_filters_keep_alle(
        client_factory, pool, mint_session, seed_user, seed_node, seed_edge, seed_event):
    proj, uid = await _scene(pool, seed_user, seed_node, seed_edge, seed_event)
    html = await _get(client_factory, mint_session, uid, f"/pulse?projekt={proj}&alle=1")
    base = f"/pulse?projekt={proj}"
    more = re.search(r'<a class="fx-more-link" href="([^"]+)">\+3 weitere</a>',
                     _old_panel(html))
    assert more and more.group(1) == f"{base}&amp;typ=created&amp;alle=1#verlauf"
    assert f'href="{base}&amp;alle=1#verlauf">Alle</a>' in html            # actor/type: Alle
    assert f'href="{base}&amp;typ=merged&amp;alle=1#verlauf">Merges</a>' in html
    assert f'href="{base}&amp;akteur=alt&amp;alle=1#verlauf"' in html
    assert f'href="{base}&amp;alle=1#verlauf" aria-current="true"' in html  # tile
    # The link really leads to the group: it is there, not behind it.
    typed = await _get(client_factory, mint_session, uid,
                       f"/pulse?projekt={proj}&typ=created&alle=1")
    assert "AltDoc 0" in typed and "Ältere Tage ausgeblendet" not in typed


@pytest.mark.asyncio
async def test_type_filtered_panel_shows_every_captured_entry(
        client_factory, pool, mint_session, seed_user, seed_node, seed_edge, seed_event):
    proj, uid = await _scene(pool, seed_user, seed_node, seed_edge, seed_event)
    html = await _get(client_factory, mint_session, uid,
                      f"/pulse?projekt={proj}&typ=created&alle=1")
    panel = html.split('<div class="fx-panel">', 1)[1].split("</details>", 1)[0]
    assert len(re.findall(r'<a href="/entities/[^"]+">AltDoc \d</a>', panel)) == 6
    assert "weitere" not in panel                                     # no link to itself
