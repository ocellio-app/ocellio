"""Puls v3 a44 — edge cases of the entity page from the review: cross badge when
the other side is itself a project (display project = the node itself,
title escaped), „NEU seit dir" without a marker or with one older than 14 days (then
the 14-day window applies as in Puls and graph) and the raw view of a
project node without a project tag pointing at itself."""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



async def _get(client_factory, mint_session, uid, path):
    async with client_factory({COOKIE_NAME: await mint_session(uid), "ocellio_lang": "de"}) as c:
        r = await c.get(path)
    assert r.status_code == 200
    return r.text


async def _age(pool, node_id, days: int):
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET created_at = now() - $2::interval "
                           "WHERE id = $1::uuid", node_id, timedelta(days=days))


async def _marker(pool, uid, delta: timedelta | None):
    async with pool.acquire() as conn:
        if delta is None:
            await conn.execute("UPDATE users SET pulse_seen_prev = NULL "
                               "WHERE id = $1::uuid", uid)
        else:
            await conn.execute("UPDATE users SET pulse_seen_prev = now() + $2::interval "
                               "WHERE id = $1::uuid", uid, delta)


@pytest.mark.asyncio
async def test_cross_badge_names_a_project_peer_by_itself(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    home = await seed_node(kind="project", title="Alpha")
    other = await seed_node(kind="project", title="Beta <b>x</b>")
    n = await seed_node(title="Eintrag")
    await seed_edge(n, home, label="part_of")
    await seed_edge(n, other, label="depends_on")
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{n}")
    row = re.search(rf'data-peer-id="{other}".*?</div>', html, re.S).group(0)
    assert re.search(r'<span class="xbadge pjb-[0-4]">⇄ Beta &lt;b&gt;x&lt;/b&gt;</span>', row)
    assert "<b>x</b>" not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [None, timedelta(days=-30)])
async def test_new_badge_falls_back_to_the_14_day_window(
        client_factory, pool, mint_session, seed_node, seed_user, marker):
    uid = await seed_user()
    await _marker(pool, uid, marker)
    old = await seed_node(title="Vor 20 Tagen")
    fresh = await seed_node(title="Vor 2 Tagen")
    await _age(pool, old, 20)
    await _age(pool, fresh, 2)
    assert "NEU seit dir" not in await _get(client_factory, mint_session, uid,
                                            f"/entities/{old}")
    assert '<span class="new-tag">NEU seit dir</span>' in await _get(
        client_factory, mint_session, uid, f"/entities/{fresh}")


@pytest.mark.asyncio
async def test_raw_project_view_has_no_project_tag_on_itself(
        client_factory, mint_session, seed_node, seed_user):
    p = await seed_node(kind="project", title="Projekt Selbst")
    html = await _get(client_factory, mint_session, await seed_user(),
                      f"/entities/{p}?raw=1")
    assert "pj-tag" not in html                     # the tag pointed at itself
    # the breadcrumb leads back to the project page (different view, no loop)
    assert f'<a class="crumb-back" href="/projects/{p}">← Projekt Selbst</a>' in html
