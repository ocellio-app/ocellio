"""Pulse v3 B1: the visit marker is only advanced on /pulse — and there
BEFORE counting (touch delivers prev). All other pages only read it
(``read_pulse_seen``), so that "neu" stays consistent across pages. A marker
older than 14 days counts like "no marker" (window 14 days)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ocellio.web import pulse as pulse_page
from ocellio.web import pulse_data
from ocellio.web.pulse_data import marker_since, read_pulse_seen, touch_pulse_seen

_NOW = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)


async def _marker_cols(pool, uid: str) -> tuple:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT pulse_seen_prev, pulse_seen_last FROM users WHERE id = $1::uuid", uid)
    return row["pulse_seen_prev"], row["pulse_seen_last"]


@pytest.mark.asyncio
async def test_read_pulse_seen_returns_prev_without_moving_it(pool, seed_user):
    uid = await seed_user()
    async with pool.acquire() as conn:
        assert await read_pulse_seen(conn, uid) is None        # never visited
        await conn.execute(
            "UPDATE users SET pulse_seen_prev = now() - interval '3 days', "
            "pulse_seen_last = now() - interval '2 hours' WHERE id = $1::uuid", uid)
    before = await _marker_cols(pool, uid)
    async with pool.acquire() as conn:
        seen = await read_pulse_seen(conn, uid)
        again = await read_pulse_seen(conn, uid)
    assert seen == before[0] and again == before[0]
    assert await _marker_cols(pool, uid) == before             # nothing written


@pytest.mark.asyncio
async def test_read_pulse_seen_unknown_user_is_none(pool):
    async with pool.acquire() as conn:
        assert await read_pulse_seen(conn, "00000000-0000-0000-0000-000000000000") is None


@pytest.mark.asyncio
async def test_touch_still_moves_the_marker(pool, seed_user):
    uid = await seed_user()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET pulse_seen_last = now() - interval '2 hours' "
            "WHERE id = $1::uuid", uid)
        old_last = (await _marker_cols(pool, uid))[1]
        prev = await touch_pulse_seen(conn, uid)
    new_prev, new_last = await _marker_cols(pool, uid)
    assert prev == old_last == new_prev
    assert new_last > old_last


def test_marker_since_caps_at_fourteen_days():
    assert marker_since(None, _NOW) is None
    fresh = _NOW - timedelta(days=13, hours=23)
    assert marker_since(fresh, _NOW) == fresh
    assert marker_since(_NOW - timedelta(days=14, minutes=1), _NOW) is None
    assert marker_since(_NOW - timedelta(days=40), _NOW) is None


@pytest.mark.asyncio
async def test_pulse_touches_the_marker_before_resolving(
        client_factory, seed_user, mint_session, monkeypatch):
    """Order on /pulse: touch_pulse_seen first (delivers prev), then the
    event resolution — counters and feed see the same marker."""
    uid = await seed_user()
    sid = await mint_session(uid)
    calls: list[str] = []
    real_touch, real_resolve = pulse_data.touch_pulse_seen, pulse_data.resolve_events

    async def spy_touch(*a, **kw):
        calls.append("touch")
        return await real_touch(*a, **kw)

    async def spy_resolve(*a, **kw):
        calls.append("resolve")
        return await real_resolve(*a, **kw)

    monkeypatch.setattr(pulse_page, "touch_pulse_seen", spy_touch)
    monkeypatch.setattr(pulse_page, "resolve_events", spy_resolve)
    async with client_factory(cookies={"ocellio_session": sid}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    assert calls == ["touch", "resolve"]


@pytest.mark.asyncio
async def test_other_pages_do_not_move_the_marker(
        client_factory, seed_user, mint_session, pool, seed_node):
    uid = await seed_user()
    sid = await mint_session(uid)
    proj = await seed_node(kind="project", title="P")
    note = await seed_node(kind="concept", title="Notiz")
    before = await _marker_cols(pool, uid)
    async with client_factory(cookies={"ocellio_session": sid}) as c:
        for path in ("/projects", f"/projects/{proj}", "/entities",
                     f"/entities/{note}", "/graph", "/api/graph"):
            r = await c.get(path)
            assert r.status_code == 200, path
    assert await _marker_cols(pool, uid) == before
    async with client_factory(cookies={"ocellio_session": sid}) as c:
        await c.get("/pulse")
    assert (await _marker_cols(pool, uid))[1] is not None
