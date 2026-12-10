import json
from http.cookies import SimpleCookie

import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.canon.registry import observe
from ocellio.core.nodes import create_node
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
    """Decode the one-shot flash cookie from a 303 response (round-trips the
    SimpleCookie quoting Starlette applied on the way out)."""
    jar = SimpleCookie()
    for h in resp.headers.get_list("set-cookie"):
        jar.load(h)
    m = jar.get("ocellio_flash")
    return json.loads(m.value) if m else None


async def _node(pool, title):
    return await create_node(pool, CreateNode(title=title, context="dev"), actor="t")


async def _pending_merge_conf(pool, conf, suffix):
    """A pending merge proposal over a fresh node pair, at a given confidence."""
    a = await _node(pool, f"Report {suffix}")
    b = await _node(pool, f"Report {suffix} Kopie")
    p = await P.create_proposal(
        pool, action_type="merge",
        payload={"into_id": a["id"], "from_id": b["id"]},
        confidence=conf, proposed_by="consolidation",
        target_refs=[a["id"], b["id"]], context="dev", rationale="near-dup")
    return a, b, p


async def _pending_promote(pool):
    async with pool.acquire() as conn:
        for _ in range(10):
            await observe(conn, "kind", "idea")
    return await P.create_proposal(
        pool, action_type="promote",
        payload={"scope": "kind", "name": "idea", "from_status": "emerging",
                 "to_status": "established", "observed_count": 10},
        confidence=0.5, proposed_by="promotion", target_refs=[],
        context="_schema", target_strings=["kind", "idea"],
        rationale="'idea' (kind) observed 10× — promote emerging → established.")


async def _pending_merge(pool):
    a = await _node(pool, "Alpha Report")
    b = await _node(pool, "Alpha Report (dup)")
    p = await P.create_proposal(
        pool, action_type="merge",
        payload={"into_id": a["id"], "from_id": b["id"]},
        confidence=0.97, proposed_by="consolidation",
        target_refs=[a["id"], b["id"]], context="dev", rationale="near-duplicate")
    return a, b, p


@pytest.mark.asyncio
async def test_proposals_requires_session(client_factory):
    async with client_factory({"ocellio_lang": "de"}) as c:
        r = await c.get("/proposals")
    assert r.status_code == 302 and r.headers["location"].startswith("/login")


@pytest.mark.asyncio
async def test_proposals_forbidden_for_non_admin(client_factory, seed_user, mint_session):
    uid = await seed_user(is_admin=False)
    async with client_factory({COOKIE_NAME: await mint_session(uid), "ocellio_lang": "de"}) as c:
        r = await c.get("/proposals")
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_proposals_groups_with_explain_and_erklaerzeile(
        pool, client_factory, seed_user, mint_session):
    """Triage groups by type: the merge group carries GROUP_INFO's German title +
    explanation line, and each card shows the deterministic explain() sentence."""
    await _pending_merge(pool)
    admin = await seed_user(is_admin=True)
    async with client_factory({COOKIE_NAME: await mint_session(admin), "ocellio_lang": "de"}) as c:
        r = await c.get("/proposals")
    assert r.status_code == 200
    assert "Zusammenführen (1)" in r.text          # GROUP_INFO title + counter
    assert "nichts geht verloren, umkehrbar" in r.text  # explanation line
    assert "scheint dasselbe wie" in r.text and "Alpha Report" in r.text  # explain()
    assert 'name="action_type" value="merge"' in r.text  # bulk form wired


@pytest.mark.asyncio
async def test_approve_applies_merge(pool, client_factory, seed_user, mint_session):
    a, b, p = await _pending_merge(pool)
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        r = await c.post(f"/proposals/{p['id']}/approve", data={"csrf_token": "t"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status, merged_into FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "merged" and brow["merged_into"] == a["id"]
    assert (await P.get_proposal(pool, p["id"]))["status"] == "approved"


@pytest.mark.asyncio
async def test_reject_sets_rejected_and_changes_nothing(pool, client_factory, seed_user, mint_session):
    a, b, p = await _pending_merge(pool)
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        r = await c.post(f"/proposals/{p['id']}/reject", data={"csrf_token": "t"})
    assert r.status_code == 303
    assert (await P.get_proposal(pool, p["id"]))["status"] == "rejected"
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "active"


@pytest.mark.asyncio
async def test_proposals_renders_promote_group(pool, client_factory, seed_user,
                                               mint_session):
    """A promote proposal (no target_refs) is reviewable via explain() built from
    its payload, under the 'Art etablieren' group."""
    await _pending_promote(pool)
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user(is_admin=True)), "ocellio_lang": "de"}) as c:
        r = await c.get("/proposals")
    assert r.status_code == 200
    assert "Art etablieren (1)" in r.text
    # Jinja HTML-escapes the closing apostrophe (' → &#39;), so assert around it.
    assert "Die Art ‚idea" in r.text
    assert "wurde 10× genutzt und kann offiziell werden" in r.text
    assert 'name="action_type" value="promote"' in r.text


@pytest.mark.asyncio
async def test_approve_applies_promote(pool, client_factory, seed_user, mint_session):
    """The admin session satisfies the promote admin-gate (decider_is_admin is
    threaded through apply) — approving flips the registry status."""
    p = await _pending_promote(pool)
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        r = await c.post(f"/proposals/{p['id']}/approve", data={"csrf_token": "t"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        status = await conn.fetchval(
            "SELECT status FROM schema_registry WHERE scope='kind' AND name='idea'")
    assert status == "established"
    assert (await P.get_proposal(pool, p["id"]))["status"] == "approved"


@pytest.mark.asyncio
async def test_approve_requires_csrf(pool, client_factory, seed_user, mint_session):
    a, b, p = await _pending_merge(pool)
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user(is_admin=True)), "ocellio_lang": "de"}) as c:
        r = await c.post(f"/proposals/{p['id']}/approve", data={"csrf_token": "x"})  # no CSRF cookie
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_proposals_page_csp_and_no_inline_style(pool, client_factory, seed_user, mint_session):
    await _pending_merge(pool)
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user(is_admin=True)), "ocellio_lang": "de"}) as c:
        r = await c.get("/proposals")
    assert 'style="' not in r.text
    assert "Content-Security-Policy" in r.headers


@pytest.mark.asyncio
async def test_proposals_left_the_account_menu(client_factory, seed_user, mint_session):
    """Decision 06b17bf7: proposals are work, reached from Pulse ("Review"),
    not from the account menu; the page itself stays admin-only."""
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user(is_admin=True)), "ocellio_lang": "de"}) as c:
        admin_nav = (await c.get("/projects")).text
        page = await c.get("/proposals")
    assert 'href="/proposals"' not in admin_nav
    assert page.status_code == 200


@pytest.mark.asyncio
async def test_bulk_approve_filters_by_min_confidence(pool, client_factory, seed_user,
                                                      mint_session):
    """3 pending merges (conf 0.9 / 0.85 / 0.7); bulk approve with min 0.8 applies
    exactly the two above the threshold and leaves the third pending."""
    _, hi_b, hi = await _pending_merge_conf(pool, 0.90, "A")
    _, mid_b, mid = await _pending_merge_conf(pool, 0.85, "B")
    _, lo_b, lo = await _pending_merge_conf(pool, 0.70, "C")
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        r = await c.post("/proposals/bulk", data={
            "action": "approve", "action_type": "merge",
            "min_confidence": "0.8", "csrf_token": "t"})
    assert r.status_code == 303
    assert _flash(r)["msg"] == "2 angenommen, 0 fehlgeschlagen."
    assert (await P.get_proposal(pool, hi["id"]))["status"] == "approved"
    assert (await P.get_proposal(pool, mid["id"]))["status"] == "approved"
    assert (await P.get_proposal(pool, lo["id"]))["status"] == "pending"
    async with pool.acquire() as conn:
        rows = {r_["id"]: r_["status"] for r_ in await conn.fetch(
            "SELECT id, status FROM nodes WHERE id = ANY($1::uuid[])",
            [hi_b["id"], mid_b["id"], lo_b["id"]])}
    assert rows[hi_b["id"]] == "merged" and rows[mid_b["id"]] == "merged"
    assert rows[lo_b["id"]] == "active"  # below threshold → untouched


@pytest.mark.asyncio
async def test_bulk_approve_respects_active_context_filter(pool, client_factory, seed_user,
                                                            mint_session):
    """Bulk carries the page's active context filter through (hidden form field →
    list_proposals(context=...)) — a pending merge in a different context must
    survive an 'approve all' triggered from a context-filtered triage view."""
    _, dev_b1, dev_p1 = await _pending_merge_conf(pool, 0.90, "A")
    _, dev_b2, dev_p2 = await _pending_merge_conf(pool, 0.85, "B")
    a3 = await create_node(pool, CreateNode(title="Report C", context="other"), actor="t")
    b3 = await create_node(pool, CreateNode(title="Report C Kopie", context="other"), actor="t")
    other_p = await P.create_proposal(
        pool, action_type="merge",
        payload={"into_id": a3["id"], "from_id": b3["id"]},
        confidence=0.90, proposed_by="consolidation",
        target_refs=[a3["id"], b3["id"]], context="other", rationale="near-dup")
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        r = await c.post("/proposals/bulk", data={
            "action": "approve", "action_type": "merge",
            "context": "dev", "csrf_token": "t"})
    assert r.status_code == 303
    assert _flash(r)["msg"] == "2 angenommen, 0 fehlgeschlagen."
    assert (await P.get_proposal(pool, dev_p1["id"]))["status"] == "approved"
    assert (await P.get_proposal(pool, dev_p2["id"]))["status"] == "approved"
    assert (await P.get_proposal(pool, other_p["id"]))["status"] == "pending"
    async with pool.acquire() as conn:
        assert (await conn.fetchval(
            "SELECT status FROM nodes WHERE id=$1", b3["id"])) == "active"


@pytest.mark.asyncio
async def test_bulk_reject_rejects_group_and_changes_nothing(pool, client_factory,
                                                             seed_user, mint_session):
    _, b1, p1 = await _pending_merge_conf(pool, 0.90, "A")
    _, b2, p2 = await _pending_merge_conf(pool, 0.60, "B")
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        r = await c.post("/proposals/bulk", data={
            "action": "reject", "action_type": "merge", "csrf_token": "t"})
    assert r.status_code == 303
    assert _flash(r)["msg"] == "2 abgelehnt, 0 fehlgeschlagen."
    assert (await P.get_proposal(pool, p1["id"]))["status"] == "rejected"
    assert (await P.get_proposal(pool, p2["id"]))["status"] == "rejected"
    async with pool.acquire() as conn:
        for b in (b1, b2):
            assert (await conn.fetchval(
                "SELECT status FROM nodes WHERE id=$1", b["id"])) == "active"


@pytest.mark.asyncio
async def test_bulk_reject_counts_concurrently_decided_as_failure(
        pool, client_factory, seed_user, mint_session, monkeypatch):
    """Bulk-reject race: the snapshot lists both as pending, but one is decided
    (auto_applied) before its per-item reject runs. reject_proposal's status guard
    raises DomainError → that item counts as a failure (the other is still rejected),
    the flash reports the exact counts, and the applied merge is NOT clobbered."""
    from ocellio.curator import apply as A
    from ocellio.web import proposals as web_props

    _, pend_b, pend = await _pending_merge_conf(pool, 0.90, "A")
    _, gone_b, gone = await _pending_merge_conf(pool, 0.90, "B")
    # concurrent decision on `gone` AFTER the (soon-to-be-stale) snapshot was formed
    await A.apply_proposal(pool, gone, decided_by="curator", status="auto_applied")

    # Force the bulk endpoint to see the STALE all-pending snapshot (both dicts still
    # carry status='pending'), reproducing the check-then-act window deterministically.
    async def _stale_list(*_a, **_kw):
        return [pend, gone]
    monkeypatch.setattr(web_props.curator_proposals, "list_proposals", _stale_list)

    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        r = await c.post("/proposals/bulk", data={
            "action": "reject", "action_type": "merge", "csrf_token": "t"})
    assert r.status_code == 303
    assert _flash(r)["msg"] == "1 abgelehnt, 1 fehlgeschlagen."
    assert (await P.get_proposal(pool, pend["id"]))["status"] == "rejected"
    # the concurrently auto-applied one is untouched (not overwritten to 'rejected')
    assert (await P.get_proposal(pool, gone["id"]))["status"] == "auto_applied"
    async with pool.acquire() as conn:
        # its merge still stands — the failed reject did not revert it
        assert (await conn.fetchval(
            "SELECT status FROM nodes WHERE id=$1", gone_b["id"])) == "merged"
        assert (await conn.fetchval(
            "SELECT status FROM nodes WHERE id=$1", pend_b["id"])) == "active"


@pytest.mark.asyncio
async def test_bulk_forbidden_for_non_admin(pool, client_factory, seed_user, mint_session):
    await _pending_merge_conf(pool, 0.90, "A")
    tok = await mint_session(await seed_user(is_admin=False))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        r = await c.post("/proposals/bulk", data={
            "action": "approve", "action_type": "merge", "csrf_token": "t"})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_bulk_requires_csrf(pool, client_factory, seed_user, mint_session):
    await _pending_merge_conf(pool, 0.90, "A")
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user(is_admin=True)), "ocellio_lang": "de"}) as c:
        r = await c.post("/proposals/bulk", data={  # no CSRF cookie
            "action": "approve", "action_type": "merge", "csrf_token": "x"})
    assert r.status_code == 403


async def _typed_merge(pool, kind_into, kind_from, props_into=None, props_from=None):
    a = await create_node(pool, CreateNode(title="Gamma", kind=kind_into, context="dev",
                                           properties=props_into or {}), actor="t")
    b = await create_node(pool, CreateNode(title="Gamma (dup)", kind=kind_from, context="dev",
                                           properties=props_from or {}), actor="t")
    p = await P.create_proposal(
        pool, action_type="merge", payload={"into_id": a["id"], "from_id": b["id"]},
        confidence=0.97, proposed_by="consolidation",
        target_refs=[a["id"], b["id"]], context="dev", rationale="near-duplicate")
    return a, b, p


@pytest.mark.asyncio
async def test_admin_session_cannot_merge_a_bound_project(pool, client_factory, seed_user,
                                                          mint_session):
    """ADR-AZ 06aca125 fixture 6 over the web: single approve flashes the
    refusal, bulk counts it as failed, the proposal stays pending and the
    binding stays where it was."""
    a, b, p = await _typed_merge(pool, "project", "project",
                                 props_from={"agent_user_id": "bot"})
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        single = await c.post(f"/proposals/{p['id']}/approve", data={"csrf_token": "t"})
        bulk = await c.post("/proposals/bulk", data={
            "action": "approve", "action_type": "merge", "csrf_token": "t"})
    assert _flash(single)["msg"] == (
        "Nicht angewendet: agent binding cannot be merged; move it with update_entity")
    assert _flash(bulk)["msg"] == "0 angenommen, 1 fehlgeschlagen."
    assert (await P.get_proposal(pool, p["id"]))["status"] == "pending"
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT status, properties FROM nodes WHERE id=$1", b["id"])
        into = await conn.fetchrow("SELECT version, properties FROM nodes WHERE id=$1", a["id"])
    assert row["status"] == "active" and json.loads(row["properties"])["agent_user_id"] == "bot"
    assert into["version"] == 1 and "agent_user_id" not in json.loads(into["properties"])


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
async def test_admin_session_merges_two_skills(pool, client_factory, seed_user,
                                               mint_session, bulk):
    _, b, p = await _typed_merge(pool, "skill", "skill", {"name": "g"}, {"name": "g"})
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t", "ocellio_lang": "de"}) as c:
        if bulk:
            await c.post("/proposals/bulk", data={
                "action": "approve", "action_type": "merge", "csrf_token": "t"})
        else:
            await c.post(f"/proposals/{p['id']}/approve", data={"csrf_token": "t"})
    assert (await P.get_proposal(pool, p["id"]))["status"] == "approved"
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT status FROM nodes WHERE id=$1", b["id"]) == "merged"
