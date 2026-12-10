"""ADR addendum 06abbdf3 point 4 as a page contract (review a41, finding 3): the
tile badge "+N" of the selected project is exactly the number of feed rows with a
new dot below it. Badge (``new_since.per_project`` or ``pulse_tiles._new_rows``)
and new dot (``pulse_feed_view.decorate``) compute on separate paths — this
test holds them together: several events of one actor on the same day after the
marker (one condensed row), a second actor, an event before the marker."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest


async def _events(seed_node, seed_edge, seed_event, proj: str | None, tag: str) -> None:
    now = datetime.now(timezone.utc)
    docs = []
    for i in range(4):
        d = await seed_node(kind="document", title=f"{tag} {i}")
        if proj:
            await seed_edge(d, proj, label="part_of")
        docs.append(d)
    for i, minutes in enumerate((5, 6, 7)):                  # one row, three events
        await seed_event(docs[i], event_type="node_updated", actor="a1",
                         created_at=now - timedelta(minutes=minutes))
    await seed_event(docs[3], event_type="node_created", actor="a2",
                     created_at=now - timedelta(minutes=8))
    await seed_event(docs[0], event_type="node_updated", actor="a1",
                     created_at=now - timedelta(hours=3))    # before the marker


def _badge_and_dots(html: str, tile_cls: str) -> tuple[int, int]:
    tile = re.search(rf'<a class="{tile_cls}[^"]*"[^>]*aria-current="true">(.*?)</a>',
                     html, re.S)
    assert tile, tile_cls
    badge = re.search(r'class="new-badge"[^>]*>\+(\d+)<', tile.group(1))
    feed = html.split('id="verlauf"', 1)[1].split("</section>", 1)[0]
    return (int(badge.group(1)) if badge else 0), feed.count('class="new-dot"')


@pytest.mark.asyncio
@pytest.mark.parametrize("orphan", [False, True], ids=["projekt", "ohne-projekt"])
async def test_tile_badge_equals_new_rows_of_the_selected_feed(
        orphan, client_factory, pool, mint_session, seed_user, seed_node, seed_edge,
        seed_event):
    proj = None if orphan else await seed_node(kind="project", title="Badgeprojekt")
    await _events(seed_node, seed_edge, seed_event, proj, "Badge")
    if orphan:                       # a project tile next to it so that "ohne" is not alone
        other = await seed_node(kind="project", title="Nachbar")
        await _events(seed_node, seed_edge, seed_event, other, "Nachbar")
    uid = await seed_user()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET pulse_seen_last = now() - interval '1 hour' "
                           "WHERE id = $1::uuid", uid)
    async with client_factory(cookies={"ocellio_session": await mint_session(uid)}) as c:
        r = await c.get(f"/pulse?projekt={'ohne' if orphan else proj}")
    assert r.status_code == 200
    badge, dots = _badge_and_dots(r.text, "tile tile-orphan" if orphan else "tile")
    assert badge == dots == 2
