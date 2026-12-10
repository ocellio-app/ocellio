"""UX wave B — provenance trail timeline + ego-graph API + graph page markup.

Second slice of the post-parity UX divergence (plexus ADR vq4g5mb5qxsgu4gxgo0x):
the entity page renders a transitive provenance trail (supersedes chain walked
hop by hop, plus direct derived_from/triggered_by origins and descendants) as
its own card, and /api/graph gains ?focus=<uuid>&depth=1..3 returning the
complete induced k-hop subgraph (secret-safe BFS). Since Puls v3 (a44) the
card („Provenienz") sits in the side column after the article and its verbs
are German (WP-4 F009).
"""
import re
import uuid

import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



def _trail(html: str) -> str:
    """The provenance card's list (Puls v3: side column, after the article)."""
    start = html.index("trail-card")
    return html[start:html.index("</ol>", start)]


# --- provenance trail card ----------------------------------------------------


@pytest.mark.asyncio
async def test_trail_shows_supersedes_chain_with_current_marker(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    """v1 ← v2 ← v3; the page of v2 shows both ends with verbs, v2 marked."""
    uid = await seed_user()
    tok = await mint_session(uid)
    v1 = await seed_node(title="ADR v1", kind="decision", status="archived")
    v2 = await seed_node(title="ADR v2", kind="decision")
    v3 = await seed_node(title="ADR v3", kind="decision")
    await seed_edge(v2, v1, label="supersedes")
    await seed_edge(v3, v2, label="supersedes")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{v2}")
    assert "Provenienz" in r.text
    trail = _trail(r.text)
    assert f'href="/entities/{v1}"' in trail          # archived member included
    assert f'href="/entities/{v3}"' in trail
    assert "ersetzt<" in trail                        # verb on the older row
    assert "ersetzt durch" in trail                   # verb on the newer row
    assert "trail-current" in trail                   # v2 marked, not linked
    assert f'href="/entities/{v2}"' not in trail


@pytest.mark.asyncio
async def test_trail_walks_multi_hop_and_orders_oldest_first(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    v1 = await seed_node(title="Gen one", status="archived")
    v2 = await seed_node(title="Gen two", status="archived")
    v3 = await seed_node(title="Gen three")
    await seed_edge(v2, v1, label="supersedes")
    await seed_edge(v3, v2, label="supersedes")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{v3}")           # newest looks back 2 hops
    trail = _trail(r.text)
    assert f'href="/entities/{v1}"' in trail
    assert f'href="/entities/{v2}"' in trail
    assert trail.index("Gen one") < trail.index("Gen two")    # oldest first


@pytest.mark.asyncio
async def test_trail_origins_and_descendants_with_verbs(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    x = await seed_node(title="The decision", kind="decision")
    doc = await seed_node(title="Research doc")
    inc = await seed_node(title="Incident 42")
    child = await seed_node(title="Follow-up ADR")
    await seed_edge(x, doc, label="derived_from")
    await seed_edge(x, inc, label="triggered_by")
    await seed_edge(child, x, label="derived_from")   # in → descendant
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{x}")
    trail = _trail(r.text)
    assert "abgeleitet von" in trail and "Research doc" in trail
    assert "ausgelöst durch" in trail and "Incident 42" in trail
    assert "Grundlage für" in trail and "Follow-up ADR" in trail


@pytest.mark.asyncio
async def test_trail_is_cycle_safe(client_factory, seed_user, mint_session,
                                   seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Loop A")
    b = await seed_node(title="Loop B")
    await seed_edge(a, b, label="supersedes")
    await seed_edge(b, a, label="supersedes")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert r.status_code == 200
    trail = _trail(r.text)
    assert trail.count(f'href="/entities/{b}"') <= 2  # at most once per side


@pytest.mark.asyncio
async def test_trail_stops_at_secret_chain_member(client_factory, seed_user,
                                                  mint_session, seed_node,
                                                  seed_edge):
    """A secret chain member and everything beyond it stays invisible."""
    uid = await seed_user()                            # non-admin
    tok = await mint_session(uid)
    x = await seed_node(title="Current decision")
    s = await seed_node(title="Hidden link", kind="secret")
    old = await seed_node(title="Ancient decision")
    await seed_edge(x, s, label="supersedes")
    await seed_edge(s, old, label="supersedes")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{x}")
    assert r.status_code == 200
    assert "Hidden link" not in r.text
    assert "Ancient decision" not in r.text


@pytest.mark.asyncio
async def test_no_trail_card_without_provenance_edges(client_factory, seed_user,
                                                      mint_session, seed_node,
                                                      seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Plain node")
    b = await seed_node(title="Dependency")
    await seed_edge(a, b, label="depends_on")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert "trail-card" not in r.text
    assert "Provenienz" not in r.text


@pytest.mark.asyncio
async def test_provenance_edges_fold_in_the_connections_card(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    """Provenance lives in the trail card; since the a44 sign-off (q3) the
    connections card counts it too and folds it into its own group."""
    uid = await seed_user()
    tok = await mint_session(uid)
    x = await seed_node(title="Node X")
    src = await seed_node(title="Origin doc")
    await seed_edge(x, src, label="derived_from")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{x}")
    assert 'doc-h-n">1<' in r.text
    start = r.text.index('id="verbindungen"')
    card = r.text[start:r.text.index("</section>", start)]
    assert '<details class="conn-fold conn-prov">' in card
    assert card.count(f'href="/entities/{src}"') == 1
    assert "Noch keine Verbindungen" not in card


@pytest.mark.asyncio
async def test_trail_steps_point_at_nearest_chain_members(client_factory,
                                                          seed_user, mint_session,
                                                          seed_node, seed_edge):
    """keys.js [ / ] walks via data-trail-step: prev = the DIRECT older peer,
    next = the DIRECT newer peer — not the chain ends."""
    uid = await seed_user()
    tok = await mint_session(uid)
    chain = [await seed_node(title=f"Version {i}") for i in range(1, 6)]
    for newer, older in zip(chain[1:], chain):
        await seed_edge(newer, older, label="supersedes")
    v2, v3, v4 = chain[1], chain[2], chain[3]
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{v3}")
    assert r.text.count("data-trail-step=") == 2          # exactly one prev/next
    prev_tag = re.search(r'<li[^>]*data-trail-step="prev"[^>]*>', r.text)
    next_tag = re.search(r'<li[^>]*data-trail-step="next"[^>]*>', r.text)
    assert prev_tag and f'data-peer-id="{v2}"' in prev_tag.group(0)
    assert next_tag and f'data-peer-id="{v4}"' in next_tag.group(0)


@pytest.mark.asyncio
async def test_branching_supersedes_renders_all_direct_peers(client_factory,
                                                             seed_user,
                                                             mint_session,
                                                             seed_node, seed_edge):
    """Two direct supersedes targets: BOTH must render (the walk picks one
    primary chain, the sibling renders as a branch row)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    x = await seed_node(title="Merged decision")
    p_alpha = await seed_node(title="Alpha predecessor")
    p_zeta = await seed_node(title="Zeta predecessor")
    await seed_edge(x, p_alpha, label="supersedes")
    await seed_edge(x, p_zeta, label="supersedes")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{x}")
    trail = _trail(r.text)
    assert f'href="/entities/{p_alpha}"' in trail
    assert f'href="/entities/{p_zeta}"' in trail          # branch not swallowed
    prev_tag = re.search(r'<li[^>]*data-trail-step="prev"[^>]*>', r.text)
    assert prev_tag and f'data-peer-id="{p_alpha}"' in prev_tag.group(0)


@pytest.mark.asyncio
async def test_trail_triggered_in_direction_verb(client_factory, seed_user,
                                                 mint_session, seed_node,
                                                 seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    x = await seed_node(title="Root cause")
    child = await seed_node(title="Follow-up incident")
    await seed_edge(child, x, label="triggered_by")       # in on X
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{x}")
    trail = _trail(r.text)
    assert "löste aus" in trail and "Follow-up incident" in trail


# --- ego-graph API ------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_graph_focus_returns_induced_subgraph(client_factory, seed_user,
                                                        mint_session, seed_node,
                                                        seed_edge):
    """focus=A depth=2 over chain A-B-C-D plus far node F → exactly {A,B,C}."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Ego A")
    b = await seed_node(title="Hop B")
    c = await seed_node(title="Hop C")
    d = await seed_node(title="Hop D")
    f = await seed_node(title="Far F")
    await seed_edge(a, b, label="relates_to")
    await seed_edge(b, c, label="relates_to")
    await seed_edge(c, d, label="relates_to")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/api/graph?focus={a}&depth=2")
    assert r.status_code == 200
    data = r.json()
    ids = {n["id"] for n in data["nodes"]}
    assert ids == {a, b, c}
    assert f not in ids and d not in ids
    assert data["meta"]["focus"] == a
    assert data["meta"]["depth"] == 2
    # induced subgraph: both chain edges present, nothing dropped silently
    assert data["meta"]["total_edges"] == 2
    assert data["meta"]["dropped_edges"] == 0


@pytest.mark.asyncio
async def test_api_graph_focus_depth_clamped_to_three(client_factory, seed_user,
                                                      mint_session, seed_node,
                                                      seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    chain = [await seed_node(title=f"Hop {i}") for i in range(6)]
    for x, y in zip(chain, chain[1:]):
        await seed_edge(x, y, label="relates_to")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/api/graph?focus={chain[0]}&depth=9")
    ids = {n["id"] for n in r.json()["nodes"]}
    assert ids == set(chain[:4])                      # focus + 3 hops max
    assert r.json()["meta"]["depth"] == 3


@pytest.mark.asyncio
async def test_api_graph_focus_never_traverses_secret_nodes(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    """A → S(secret) → B: neither S nor B may appear (no structure leak)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Public A")
    s = await seed_node(title="Secret S", kind="secret")
    b = await seed_node(title="Behind secret B")
    await seed_edge(a, s, label="relates_to")
    await seed_edge(s, b, label="relates_to")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/api/graph?focus={a}&depth=3")
    ids = {n["id"] for n in r.json()["nodes"]}
    assert ids == {a}
    assert "Secret S" not in r.text and "Behind secret B" not in r.text


@pytest.mark.asyncio
async def test_api_graph_secret_focus_yields_empty_graph(client_factory,
                                                         seed_user, mint_session,
                                                         seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    s = await seed_node(title="Secret hub", kind="secret")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/api/graph?focus={s}&depth=2")
    assert r.status_code == 200
    assert r.json()["nodes"] == []
    assert "Secret hub" not in r.text


@pytest.mark.asyncio
async def test_api_graph_invalid_focus_falls_back_to_global(client_factory,
                                                            seed_user,
                                                            mint_session,
                                                            seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(title="Some node")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get("/api/graph?focus=not-a-uuid")
        r_missing = await cl.get(f"/api/graph?focus={uuid.uuid4()}&depth=2")
    assert r.status_code == 200
    assert r.json()["meta"]["focus"] is None          # param ignored
    assert len(r.json()["nodes"]) == 1
    # well-formed but nonexistent focus → empty subgraph, not a 500
    assert r_missing.status_code == 200
    assert r_missing.json()["nodes"] == []


@pytest.mark.asyncio
async def test_api_graph_focus_canonicalises_uuid_forms(client_factory,
                                                        seed_user, mint_session,
                                                        seed_node, seed_edge):
    """Forms Python's uuid accepts (urn:, braces, uppercase) must neither 500
    nor produce a duplicate orphan focus — they canonicalise to lowercase."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Canon A")
    b = await seed_node(title="Canon B")
    await seed_edge(a, b, label="relates_to")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        for form in (f"urn:uuid:{a}", "{" + a + "}", a.upper()):
            r = await cl.get(f"/api/graph?focus={form}&depth=2")
            assert r.status_code == 200, form
            data = r.json()
            assert data["meta"]["focus"] == a, form               # canonical
            assert {n["id"] for n in data["nodes"]} == {a, b}, form
            assert data["meta"]["dropped_edges"] == 0, form
            assert data["meta"]["total_edges"] == 1, form


@pytest.mark.asyncio
async def test_entity_detail_tolerates_urn_uuid_form(client_factory, seed_user,
                                                     mint_session, seed_node):
    """Pre-existing gap closed alongside: urn-form must 200/404, never 500."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Plain node")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/urn:uuid:{a}")
    assert r.status_code in (200, 404)


@pytest.mark.asyncio
async def test_api_graph_ego_honors_limit_and_reports_truncation(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    hub = await seed_node(title="Hub")
    for i in range(6):
        n = await seed_node(title=f"Spoke {i}")
        await seed_edge(hub, n, label="relates_to")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r_capped = await cl.get(f"/api/graph?focus={hub}&depth=1&limit=4")
        r_full = await cl.get(f"/api/graph?focus={hub}&depth=1")
    capped = r_capped.json()
    assert capped["meta"]["total_entities"] == 4          # hub + 3 spokes
    assert capped["meta"]["truncated"] is True
    full = r_full.json()
    assert full["meta"]["total_entities"] == 7
    assert full["meta"]["truncated"] is False


@pytest.mark.asyncio
async def test_api_graph_focus_respects_context_filter(client_factory,
                                                       seed_user, mint_session,
                                                       seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Dev node", context="dev")
    other = await seed_node(title="Work node", context="work")
    await seed_edge(a, other, label="relates_to")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r_dev = await cl.get(f"/api/graph?focus={a}&depth=2&context=dev")
        r_work = await cl.get(f"/api/graph?focus={a}&depth=2&context=work")
    assert {n["id"] for n in r_dev.json()["nodes"]} == {a}    # work peer filtered
    assert r_work.json()["nodes"] == []                       # focus outside ctx


# --- page wiring --------------------------------------------------------------


@pytest.mark.asyncio
async def test_entity_detail_links_into_ego_graph(client_factory, seed_user,
                                                  mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    # a44 review: the neighbourhood (with full-graph link) needs an edge.
    await seed_edge(a, await seed_node(title="Node B"), label="depends_on")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert f'href="/graph?focus={a}&amp;depth=2"' in r.text \
        or f'href="/graph?focus={a}&depth=2"' in r.text


@pytest.mark.asyncio
async def test_graph_page_carries_panel_and_relation_filter_markup(
        client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get("/graph")
    assert 'id="graph-panel"' in r.text
    assert 'id="graph-relation-filters"' in r.text


@pytest.mark.asyncio
async def test_trail_names_a_predecessor_stored_as_inverse_pair_once(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    """Review a44: "v2 supersedes v1" and "v1 superseded_by v2" are one
    statement. The chain names v1 once — previously twice, the copy as a branch."""
    tok = await mint_session(await seed_user())
    v1 = await seed_node(title="Regel v1", kind="decision", status="archived")
    v2 = await seed_node(title="Regel v2", kind="decision")
    await seed_edge(v2, v1, label="supersedes")
    await seed_edge(v1, v2, label="superseded_by")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{v2}")
    trail = _trail(r.text)
    assert trail.count(f'href="/entities/{v1}"') == 1
    assert "trail-branch" not in trail
