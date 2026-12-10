"""Counter 1 "New entities" and ``/entities?seit=besuch`` show the same set
on the demo seed (acceptance a43–a47, question 5, ADR 06ac77fd): only
entities that were created after the marker and are still active and
visible now. The comparison reads the demo database and pages through the
whole list.

Two readers: the admin (marker about three days ago; nothing archived
follows in the seed) and a fresh reader without a marker — their window is the
last 14 days, which contain one archived and one merged
entity. They appear neither in the counter nor in the list, and the earlier hint
"n more since archived or merged" no longer appears.
The fresh reader writes only one user row and one session row, no
node — the other e2e tests see the same graph.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import pytest

from e2e_stack import page_problems
from ocellio.auth.scope import is_secret_kind
from ocellio.auth.sessions import COOKIE_NAME, create_session
from ocellio.auth.users import create_user
from ocellio.web.pulse_data import window_start


def _run(coro):
    """Own thread: Playwright's sync API already holds a loop in the test thread."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _new_nodes(dsn: str, user_id: str, now) -> tuple[set[str], dict[str, str]]:
    """Visible nodes without commits, created after the reader's effective
    marker: (active ids, no longer active id → status)."""
    conn = await asyncpg.connect(dsn)
    try:
        marker = await conn.fetchval(
            "SELECT pulse_seen_prev FROM users WHERE id = $1::uuid", user_id)
        rows = await conn.fetch(
            "SELECT id::text AS id, kind, status FROM nodes "
            "WHERE created_at > $1 AND kind IS DISTINCT FROM 'commit'",
            window_start(marker, now))
    finally:
        await conn.close()
    visible = [r for r in rows if not is_secret_kind(r["kind"])]
    return ({r["id"] for r in visible if r["status"] == "active"},
            {r["id"]: r["status"] for r in visible if r["status"] != "active"})


async def _fresh_reader(dsn: str) -> tuple[str, str]:
    conn = await asyncpg.connect(dsn)
    try:
        user = await create_user(conn, name="Leser ohne Marker", is_admin=False)
        return str(user["id"]), await create_session(conn, str(user["id"]))
    finally:
        await conn.close()


def _all_listed(page) -> list[str]:
    ids: list[str] = []
    while True:
        ids += page.locator("#wx-hits details.wx-hit [data-nb-for]").evaluate_all(
            "els => els.map(e => e.dataset.nbFor)")
        nxt = page.locator(".wx-pager a[rel=next]")
        if not nxt.count():
            return ids
        nxt.click()
        page.wait_for_load_state("networkidle")


@pytest.mark.parametrize("reader", ["admin", "ohne Marker"])
def test_counter_one_and_seit_besuch_list_the_active_new_entities(
        open_page, demo_stack, reader):
    s = demo_stack.summary
    if reader == "admin":
        page, watch = open_page()
        user_id = s.admin_id
    else:
        page, watch = open_page(authed=False)
        user_id, token = _run(_fresh_reader(demo_stack.dsn))
        page.context.add_cookies([{"name": COOKIE_NAME, "value": token,
                                   "url": demo_stack.base_url, "httpOnly": True,
                                   "secure": True, "sameSite": "Lax"}])
    page.goto("/pulse", wait_until="networkidle")      # sets the marker as in daily use
    card = page.locator(".pv-counters .ctr-created")
    n = int(card.locator(".ctr-n").inner_text().replace(".", ""))
    sub = card.locator(".ctr-sub").inner_text()
    active, gone = _run(_new_nodes(demo_stack.dsn, user_id, s.now))
    assert n == len(active) > 0
    if reader != "admin":
        assert sorted(gone.values()) == ["archived", "merged"]

    page.goto("/entities?seit=besuch", wait_until="networkidle")
    line = page.locator(".wx-resultline").inner_text()
    # "in n projects" = the projects of the facet (without "No project").
    projects = page.locator(".wx-fproj[href*='projekt=']:not([href*='projekt=ohne'])").count()
    assert sub == ("in 1 project" if projects == 1 else f"in {projects} projects")
    assert line.startswith(f"{n} new entr")
    listed = _all_listed(page)
    assert len(listed) == n and set(listed) == active
    assert not set(listed) & gone.keys()
    assert page_problems(page, watch, s, width=1440) == []
