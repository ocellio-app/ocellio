"""UX waves C+D — as_of time travel, entity history, preview API, peek partial.

Third/fourth slice of the post-parity UX divergence (plexus ADR
vq4g5mb5qxsgu4gxgo0x): edge reads accept ?as_of= (shared temporal clause,
built for reuse by MCP get_related as_of), the entity page grows a history
card fed from the event log, /api/entities/{id}/preview powers hover cards,
and ?partial=1 renders the entity innards for the peek slide-over.
"""
import json
import uuid as uuid_mod
from datetime import datetime, timedelta, timezone

import pytest
from uuid_extensions import uuid7

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.templates import ASSET_V


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


async def _age_edge(pool, edge_id, *, from_days_ago: float, to_days_ago: float | None):
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE edges SET valid_from = now() - ($2::float || ' days')::interval, "
            "valid_to = CASE WHEN $3::float IS NULL THEN NULL "
            "ELSE now() - ($3::float || ' days')::interval END "
            "WHERE id = $1::uuid", edge_id, from_days_ago, to_days_ago)


# --- as_of time travel --------------------------------------------------------


@pytest.mark.asyncio
async def test_as_of_hides_edges_created_later(client_factory, seed_user,
                                               mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    b = await seed_node(title="Node B")
    await seed_edge(a, b, label="depends_on")          # valid_from = now
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r_now = await cl.get(f"/entities/{a}")
        r_past = await cl.get(f"/entities/{a}?as_of={_iso(2)}")
    assert "Node B" in r_now.text
    assert 'doc-h-n">0<' in r_past.text            # edge did not exist yet
    assert f'href="/entities/{b}' not in r_past.text


@pytest.mark.asyncio
async def test_as_of_resurrects_invalidated_edges(client_factory, seed_user,
                                                  mint_session, seed_node,
                                                  seed_edge, pool):
    """An edge valid 3d→1d ago shows at as_of=2d but not now."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    b = await seed_node(title="Old peer")
    eid = await seed_edge(a, b, label="depends_on")
    await _age_edge(pool, eid, from_days_ago=3, to_days_ago=1)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r_now = await cl.get(f"/entities/{a}")
        r_past = await cl.get(f"/entities/{a}?as_of={_iso(2)}")
    assert "Old peer" not in r_now.text
    assert "Old peer" in r_past.text
    assert 'doc-h-n">1<' in r_past.text


@pytest.mark.asyncio
async def test_as_of_banner_and_back_link(client_factory, seed_user,
                                          mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}?as_of={_iso(1)}")
        r_now = await cl.get(f"/entities/{a}")
    assert "asof-banner" in r.text
    assert "zurück zu jetzt" in r.text
    assert f'href="/entities/{a}"' in r.text           # banner back link
    assert "asof-banner" not in r_now.text
    # the date input for entering time travel is always offered
    assert 'name="as_of"' in r_now.text


@pytest.mark.asyncio
async def test_as_of_invalid_value_ignored(client_factory, seed_user,
                                           mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}?as_of=garbage")
    assert r.status_code == 200
    assert "asof-banner" not in r.text


@pytest.mark.asyncio
async def test_as_of_propagates_into_entity_links(client_factory, seed_user,
                                                  mint_session, seed_node,
                                                  seed_edge, pool):
    """Time travel is sticky: peer links carry the as_of param."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    b = await seed_node(title="Sticky peer")
    eid = await seed_edge(a, b, label="depends_on")
    await _age_edge(pool, eid, from_days_ago=3, to_days_ago=None)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}?as_of={_iso(1)}")
    assert f'href="/entities/{b}?as_of=' in r.text


@pytest.mark.asyncio
async def test_api_graph_respects_as_of(client_factory, seed_user, mint_session,
                                        seed_node, seed_edge, pool):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    b = await seed_node(title="Node B")
    eid = await seed_edge(a, b, label="relates_to")
    await _age_edge(pool, eid, from_days_ago=3, to_days_ago=1)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r_now = await cl.get("/api/graph")
        r_past = await cl.get(f"/api/graph?as_of={_iso(2)}")
    assert r_now.json()["meta"]["total_edges"] == 0
    assert r_now.json()["meta"]["as_of"] is None
    past = r_past.json()
    assert past["meta"]["total_edges"] == 1
    assert past["meta"]["as_of"] is not None


@pytest.mark.asyncio
async def test_api_graph_ego_respects_as_of(client_factory, seed_user,
                                            mint_session, seed_node, seed_edge,
                                            pool):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Ego A")
    b = await seed_node(title="Past peer")
    eid = await seed_edge(a, b, label="relates_to")
    await _age_edge(pool, eid, from_days_ago=3, to_days_ago=1)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r_now = await cl.get(f"/api/graph?focus={a}&depth=2")
        r_past = await cl.get(f"/api/graph?focus={a}&depth=2&as_of={_iso(2)}")
    assert {n["id"] for n in r_now.json()["nodes"]} == {a}
    assert {n["id"] for n in r_past.json()["nodes"]} == {a, b}


@pytest.mark.asyncio
async def test_graph_page_offers_as_of_input(client_factory, seed_user,
                                             mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get("/graph")
    assert 'name="as_of"' in r.text


# --- entity history card --------------------------------------------------------


async def _seed_event_with_payload(pool, node_id, event_type, payload, actor="agent-x"):
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source)
               VALUES ($1::uuid, $2, 'node', $3::uuid, $4::jsonb, 'dev', $5, 'test')""",
            str(uuid7()), event_type, node_id, json.dumps(payload), actor)


@pytest.mark.asyncio
async def test_history_card_lists_events_with_versions_and_keys(
        client_factory, seed_user, mint_session, seed_node, pool):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Versioned node")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET version = 3 WHERE id = $1::uuid", a)
    await _seed_event_with_payload(pool, a, "node_created", {})
    await _seed_event_with_payload(pool, a, "node_updated",
                                   {"patch": {"title": "x"}, "pre_image": {}})
    await _seed_event_with_payload(pool, a, "node_updated",
                                   {"patch": {"body": "y", "title": "z"},
                                    "pre_image": {}})
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert "Verlauf dieser Entität" in r.text
    hist = r.text[r.text.index('id="history"'):]
    assert "v3" in hist and "v2" in hist and "v1" in hist
    assert "body, title" in hist                       # changed keys, sorted
    assert "agent-x" in hist
    assert hist.index("v3") < hist.index("v1")         # newest first


@pytest.mark.asyncio
async def test_no_history_card_without_events(client_factory, seed_user,
                                              mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Quiet node")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert 'id="history"' not in r.text


@pytest.mark.asyncio
async def test_version_badge_anchors_history(client_factory, seed_user,
                                             mint_session, seed_node, pool):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Anchored node")
    await _seed_event_with_payload(pool, a, "node_created", {})
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert 'href="#history"' in r.text


# --- preview API ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_preview_returns_summary_payload(client_factory, seed_user,
                                               mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Preview node", body="## Heading\n\nSome **bold** text.")
    b = await seed_node(title="Peer")
    await seed_edge(a, b, label="relates_to")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/api/entities/{a}/preview")
    assert r.status_code == 200
    d = r.json()
    assert d["title"] == "Preview node"
    assert d["kind"] == "concept" and d["context"] == "dev"
    assert d["status"] == "active" and d["version"] == 1
    assert d["edge_count"] == 1
    assert "Heading" in d["excerpt"] and "**" not in d["excerpt"]  # markdown stripped


@pytest.mark.asyncio
async def test_preview_404s_for_secret_missing_and_malformed(
        client_factory, seed_user, mint_session, seed_node):
    uid = await seed_user(is_admin=True)
    tok = await mint_session(uid)
    s = await seed_node(title="Vault", kind="secret")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r_secret = await cl.get(f"/api/entities/{s}/preview")
        r_missing = await cl.get(f"/api/entities/{uuid_mod.uuid4()}/preview")
        r_bad = await cl.get("/api/entities/not-a-uuid/preview")
    assert r_secret.status_code == 404                 # even for admins
    assert "Vault" not in r_secret.text
    assert r_missing.status_code == 404
    assert r_bad.status_code == 404


@pytest.mark.asyncio
async def test_preview_requires_session(client_factory, seed_node):
    a = await seed_node(title="Hidden without session")
    async with client_factory({"ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/api/entities/{a}/preview")
    assert r.status_code in (302, 303, 401)
    assert "Hidden without session" not in r.text


# --- peek partial ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_renders_innards_without_chrome(client_factory, seed_user,
                                                      mint_session, seed_node,
                                                      seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Peeked node", body="peek body text")
    b = await seed_node(title="Peer node")
    await seed_edge(a, b, label="depends_on")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}?partial=1")
    assert r.status_code == 200
    assert "Peeked node" in r.text and "peek body text" in r.text
    assert "depends_on (1)" in r.text                  # connections included (raw label)
    assert "<!doctype" not in r.text.lower()           # no base chrome
    assert 'class="nav"' not in r.text
    assert "share-entity-btn" not in r.text            # no share affordance
    assert "<script" not in r.text                     # CSP-safe for innerHTML


@pytest.mark.asyncio
async def test_partial_secret_stays_redacted(client_factory, seed_user,
                                             mint_session, seed_node):
    uid = await seed_user(is_admin=True)
    tok = await mint_session(uid)
    s = await seed_node(title="Secret thing", kind="secret")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{s}?partial=1")
    assert r.status_code == 200
    assert 'class="secret-flag"' in r.text      # "secret — redacted" / „Secret — verborgen“


@pytest.mark.asyncio
async def test_peek_and_preview_assets_wired(client_factory, seed_user,
                                             mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
        a_preview = await cl.get(f"/assets/{ASSET_V}/preview.js")
        a_peek = await cl.get(f"/assets/{ASSET_V}/peek.js")
    assert 'id="peek"' in r.text
    assert "/preview.js" in r.text and "/peek.js" in r.text
    assert a_preview.status_code == 200
    assert a_peek.status_code == 200


# --- review-pass regressions (adversarial review 2026-06-11) -----------------


@pytest.mark.asyncio
async def test_history_versions_correct_after_revert(client_factory, seed_user,
                                                     mint_session, seed_node,
                                                     pool):
    """revert events bump nodes.version too — labels must not skew (bottom-up
    counting anchored at v1)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Reverted node")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET version = 3 WHERE id = $1::uuid", a)
    await _seed_event_with_payload(pool, a, "node_created", {})
    await _seed_event_with_payload(pool, a, "node_updated",
                                   {"patch": {"title": "x"}, "pre_image": {}})
    await _seed_event_with_payload(pool, a, "revert", {"reverted_event": "abc"})
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    hist = r.text[r.text.index('id="history"'):]
    assert "v3" in hist and "v2" in hist and "v1" in hist
    # the revert row carries the newest label, created the oldest
    assert hist.index("v3") < hist.index("Rückgängig") + len(hist)  # revert labeled
    first_row = hist[:hist.index("hist-row", hist.index("hist-row") + 1)]
    assert "v3" in first_row and "Rückgängig" in first_row


@pytest.mark.asyncio
async def test_partial_secret_404_for_non_admin(client_factory, seed_user,
                                                mint_session, seed_node):
    uid = await seed_user()                            # non-admin
    tok = await mint_session(uid)
    s = await seed_node(title="Hidden secret thing", kind="secret")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{s}?partial=1")
    assert r.status_code == 404
    assert "Hidden secret thing" not in r.text


@pytest.mark.asyncio
async def test_ego_combines_context_and_as_of(client_factory, seed_user,
                                              mint_session, seed_node,
                                              seed_edge, pool):
    """Param renumbering guard: focus + context + as_of together."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Dev focus", context="dev")
    dev_peer = await seed_node(title="Dev peer", context="dev")
    work_peer = await seed_node(title="Work peer", context="work")
    e1 = await seed_edge(a, dev_peer, label="relates_to")
    e2 = await seed_edge(a, work_peer, label="relates_to")
    await _age_edge(pool, e1, from_days_ago=3, to_days_ago=1)
    await _age_edge(pool, e2, from_days_ago=3, to_days_ago=1)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r_now = await cl.get(f"/api/graph?focus={a}&depth=2&context=dev")
        r_past = await cl.get(
            f"/api/graph?focus={a}&depth=2&context=dev&as_of={_iso(2)}")
    assert {n["id"] for n in r_now.json()["nodes"]} == {a}
    assert {n["id"] for n in r_past.json()["nodes"]} == {a, dev_peer}


@pytest.mark.asyncio
async def test_preview_edge_count_excludes_secret_peers(client_factory,
                                                        seed_user, mint_session,
                                                        seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Counted node")
    pub = await seed_node(title="Public peer")
    sec = await seed_node(title="Secret peer", kind="secret")
    await seed_edge(a, pub, label="relates_to")
    await seed_edge(a, sec, label="relates_to")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/api/entities/{a}/preview")
    assert r.json()["edge_count"] == 1                 # secret edge invisible


@pytest.mark.asyncio
async def test_peek_js_guards_href_and_races(client_factory, seed_user,
                                             mint_session):
    """Served peek.js carries the strict uuid-href guard and the request
    generation guard (review findings: traversal injection, stale races)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/assets/{ASSET_V}/peek.js")
    assert "0-9a-f" in r.text                          # uuid shape validation
    assert "seq" in r.text or "reqId" in r.text        # generation guard
