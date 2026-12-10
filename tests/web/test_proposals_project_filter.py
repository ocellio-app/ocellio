"""Sign-off a43, question 2: the "Decisions" card of the project page leads into
the triage, filtered to the project — ``/proposals?projekt=<id>`` shows only
open proposals with at least one target in the project (the same rule as the
number on the card, sub-project members count, ADR N5). The bulk
button then also decides only this group: the form carries the filter
like the context as a hidden field.
"""
from __future__ import annotations

import json
from http.cookies import SimpleCookie
from uuid import UUID

import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.core.nodes import archive_node, create_node
from ocellio.curator import proposals as P
from ocellio.domain.events import CreateNode


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



def _flash(resp) -> dict | None:
    jar = SimpleCookie()
    for h in resp.headers.get_list("set-cookie"):
        jar.load(h)
    m = jar.get("ocellio_flash")
    return json.loads(m.value) if m else None


async def _node(pool, title, kind="concept"):
    return await create_node(pool, CreateNode(title=title, kind=kind, context="dev"), actor="t")


async def _merge(pool, a, b, conf=0.9):
    return await P.create_proposal(
        pool, action_type="merge", payload={"into_id": a["id"], "from_id": b["id"]},
        confidence=conf, proposed_by="consolidation", target_refs=[a["id"], b["id"]],
        context="dev", rationale="near-dup")


async def _setup(pool, seed_edge):
    """Project "Alpha" with two proposals (one via a sub-project member),
    plus one proposal entirely outside."""
    alpha = await _node(pool, "Alpha", kind="project")
    sub = await _node(pool, "Alpha Sub", kind="project")
    await seed_edge(str(sub["id"]), str(alpha["id"]), label="part_of")
    a1, a2 = await _node(pool, "Report A"), await _node(pool, "Report A Kopie")
    s1, s2 = await _node(pool, "Report S"), await _node(pool, "Report S Kopie")
    o1, o2 = await _node(pool, "Report O"), await _node(pool, "Report O Kopie")
    await seed_edge(str(a1["id"]), str(alpha["id"]), label="part_of")
    await seed_edge(str(s1["id"]), str(sub["id"]), label="part_of")
    pa, ps, po = await _merge(pool, a1, a2), await _merge(pool, s1, s2), await _merge(pool, o1, o2)
    return str(alpha["id"]), pa, ps, po


@pytest.mark.asyncio
async def test_project_filter_lists_only_its_proposals(
        pool, client_factory, seed_user, mint_session, seed_edge):
    alpha, pa, ps, po = await _setup(pool, seed_edge)
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/proposals?projekt={alpha}")
        everything = await c.get("/proposals")
    assert r.status_code == 200
    assert f"/proposals/{pa['id']}/approve" in r.text
    assert f"/proposals/{ps['id']}/approve" in r.text          # sub-project counts too
    assert f"/proposals/{po['id']}/approve" not in r.text
    assert "2 offen." in r.text and "Alle 2 annehmen" in r.text
    assert f'<a href="/projects/{alpha}">Alpha</a>' in r.text
    assert 'href="/proposals">alle Projekte zeigen</a>' in r.text
    assert f'name="projekt" value="{alpha}"' in r.text
    assert f'name="next" value="/proposals?projekt={alpha}"' in r.text
    assert f"/proposals/{po['id']}/approve" in everything.text
    assert 'name="projekt" value=""' in everything.text


@pytest.mark.asyncio
async def test_unknown_project_shows_everything(
        pool, client_factory, seed_user, mint_session, seed_edge):
    _alpha, _pa, _ps, po = await _setup(pool, seed_edge)
    other = await _node(pool, "Kein Projekt")
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        for raw in ("kaputt", str(other["id"])):
            r = await c.get(f"/proposals?projekt={raw}")
            assert r.status_code == 200
            assert f"/proposals/{po['id']}/approve" in r.text
            assert "alle Projekte zeigen" not in r.text


@pytest.mark.asyncio
async def test_bulk_honours_the_project_filter(
        pool, client_factory, seed_user, mint_session, seed_edge):
    alpha, pa, ps, po = await _setup(pool, seed_edge)
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        r = await c.post("/proposals/bulk", data={
            "action": "reject", "action_type": "merge", "projekt": alpha,
            "next": f"/proposals?projekt={alpha}", "csrf_token": "t"})
    assert r.status_code == 303
    assert r.headers["location"] == f"/proposals?projekt={alpha}"
    assert _flash(r)["msg"] == "2 abgelehnt, 0 fehlgeschlagen."
    assert (await P.get_proposal(pool, pa["id"]))["status"] == "rejected"
    assert (await P.get_proposal(pool, ps["id"]))["status"] == "rejected"
    assert (await P.get_proposal(pool, po["id"]))["status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", ["archived", "kaputt"])
async def test_bulk_with_an_inactive_project_decides_nothing(
        pool, client_factory, seed_user, mint_session, seed_edge, stale):
    """Review a43: if the project was not (or no longer) active at the click — stale
    tab, meanwhile archived or merged, a broken value —, the bulk silently fell
    back to ALL projects and decided their whole group. Now it
    aborts loudly and decides nothing."""
    alpha, pa, ps, po = await _setup(pool, seed_edge)
    projekt = alpha
    if stale == "archived":
        async with pool.acquire() as conn:
            version = await conn.fetchval("SELECT version FROM nodes WHERE id = $1::uuid", alpha)
        await archive_node(pool, UUID(alpha), version, actor="t")
    else:
        projekt = stale
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        r = await c.post("/proposals/bulk", data={
            "action": "reject", "action_type": "merge", "projekt": projekt,
            "next": f"/proposals?projekt={projekt}", "csrf_token": "t"})
    assert r.status_code == 303
    assert _flash(r)["msg"] == "Projekt nicht gefunden oder nicht mehr aktiv — nichts entschieden."
    for p in (pa, ps, po):
        assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"


@pytest.mark.asyncio
async def test_project_filter_applies_before_the_cap(
        pool, client_factory, seed_user, mint_session, seed_edge, monkeypatch):
    """Review a43: the filter ran in Python AFTER the limit — with more open
    proposals than the cap, older ones of the project silently dropped out, card and
    triage counted differently. Now SQL filters before the limit."""
    monkeypatch.setattr("ocellio.web.proposals.PROPOSALS_MAX", 2)
    alpha, pa, ps, _po = await _setup(pool, seed_edge)
    for i in range(2):                      # the two newest are outside
        await _merge(pool, await _node(pool, f"Neu {i}"), await _node(pool, f"Neu {i} Kopie"))
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/proposals?projekt={alpha}")
    assert f"/proposals/{pa['id']}/approve" in r.text
    assert f"/proposals/{ps['id']}/approve" in r.text
    assert "2 offen." in r.text
    # Separate client: the page sets a new CSRF cookie.
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        b = await c.post("/proposals/bulk", data={
            "action": "reject", "action_type": "merge", "projekt": alpha,
            "next": f"/proposals?projekt={alpha}", "csrf_token": "t"})
    assert _flash(b)["msg"] == "2 abgelehnt, 0 fehlgeschlagen."
