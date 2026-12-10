"""Graph v3 review a47: a pure date as the fixed point (the date field
„Fester Stand“, ``/graph?as_of=2026-09-22``) means the END of that Berlin day
(ADR N7) — the same moment as the slider stage of that day
(``stages[k].at − ε``, graph_timeline). Before, parse_as_of read it as UTC
midnight (22.09. 02:00 Berlin, in effect the end of the 21st), so the same
slider position showed two different graphs. Timestamps stay as they are."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web import timefmt


def _t(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


async def _client(client_factory, mint_session, seed_user):
    return client_factory({COOKIE_NAME: await mint_session(await seed_user())})


@pytest.mark.asyncio
async def test_a_date_is_the_end_of_its_berlin_day(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    a = await seed_node(kind="concept", title="Anker")
    b = await seed_node(kind="note", title="Nachbar")
    at = {"e_21": "2026-09-21 12:00+00", "e_22": "2026-09-22 12:00+00",       # 14:00 Berlin
          "e_23": "2026-09-22 22:30+00"}                                      # 23.09. 00:30
    ids = {}
    async with pool.acquire() as conn:
        for key, ts in at.items():
            ids[key] = await seed_edge(a, b, label="mentions")
            await conn.execute("UPDATE edges SET created_at = $2::timestamptz, "
                               "valid_from = $2::timestamptz WHERE id = $1::uuid",
                               ids[key], datetime.fromisoformat(ts.replace(" ", "T") + ":00"))
        now = await conn.fetchval("SELECT now()")
    async with await _client(client_factory, mint_session, seed_user) as c:
        data = (await c.get("/api/graph", params={"as_of": "2026-09-22"})).json()
        ego = (await c.get("/api/graph", params={"as_of": "2026-09-22", "focus": a,
                                                 "depth": "1"})).json()
    end = datetime(2026, 9, 22, 21, 59, 59, 999999, tzinfo=timezone.utc)   # 23:59:59.999999 CEST
    for payload in (data, ego):
        assert _t(payload["meta"]["as_of"]) == end
        assert payload["meta"]["as_of_label"] == timefmt.fmt_datetime(end, now=now)
        assert payload["meta"]["as_of_label"].endswith(" 23:59")
        edges = {e["id"] for e in payload["edges"]}
        assert {ids["e_21"], ids["e_22"]} <= edges and ids["e_23"] not in edges


@pytest.mark.asyncio
async def test_a_date_in_the_window_is_its_slider_stage(
        client_factory, mint_session, seed_node, seed_user):
    await seed_node(kind="concept", title="Anker")
    async with await _client(client_factory, mint_session, seed_user) as c:
        stages = (await c.get("/api/graph?timeline=1")).json()["meta"]["timeline"]["stages"]
        for stage in (stages[0], stages[6], stages[12]):
            at = _t(stage["at"])
            day = (at.astimezone(timefmt.TZ) - timedelta(days=1)).date()
            data = (await c.get("/api/graph", params={"as_of": day.isoformat()})).json()
            assert _t(data["meta"]["as_of"]) == at - timedelta(microseconds=1), stage
            assert data["meta"]["as_of_label"].startswith(stage["label"]), stage


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["9999-12-31", "2026-02-30", "2026-9-2"])
async def test_edge_dates_answer(client_factory, mint_session, seed_node, seed_user, raw):
    await seed_node(kind="concept", title="Anker")
    async with await _client(client_factory, mint_session, seed_user) as c:
        r = await c.get("/api/graph", params={"as_of": raw})
    assert r.status_code == 200
    as_of = r.json()["meta"]["as_of"]
    if raw == "9999-12-31":           # no day after it: parse_as_of's UTC midnight
        assert as_of.startswith("9999-12-31T00:00:00")
    else:                             # unparseable → no time travel, as before
        assert as_of is None
