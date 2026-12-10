"""UX wave A — grouped connections, provenance, breadcrumb, keyboard affordances.

First sanctioned post-parity UI divergence (plexus ADR vq4g5mb5qxsgu4gxgo0x):
the entity page groups edges by relation, surfaces provenance relations in
their own section, collapses incoming mentions into backlinks, resolves the
part_of chain into the breadcrumb, and carries data attributes for the cmd-k
neighbor mode and keyboard navigation. Since Puls v3 (a44) the groups carry
the raw stored relation label (Spec §4.3/§5.5), the provenance card sits in
the side column and the UI labels are German (WP-4 F009).
"""
import re

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.templates import ASSET_V


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



def _card(html: str) -> str:
    """The Verbindungen section (Puls v3: id="verbindungen")."""
    start = html.index('id="verbindungen"')
    return html[start:html.index("</section>", start)]


def _trail(html: str) -> str:
    start = html.index("trail-card")
    return html[start:html.index("</ol>", start)]


def _group(html: str, rel: str, n: int) -> bool:
    return bool(re.search(rf'<span class="rel-raw">{rel}</span>\s*'
                          rf'<span class="conn-group-n">· {n}</span>', html))


@pytest.mark.asyncio
async def test_connections_grouped_by_raw_relation(client_factory, seed_user,
                                                   mint_session, seed_node, seed_edge):
    """Out- and in-edges of the same relation share one raw-label group; the
    rows carry the direction."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    b = await seed_node(title="Node B")
    c = await seed_node(title="Node C")
    await seed_edge(a, b, label="depends_on")   # A depends_on B  → out on A
    await seed_edge(c, a, label="depends_on")   # C depends_on A  → in on A
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert r.status_code == 200
    assert _group(r.text, "depends_on", 2)
    assert 'data-direction="out"' in r.text and 'data-direction="in"' in r.text
    # both peers still link out
    assert f'href="/entities/{b}"' in r.text
    assert f'href="/entities/{c}"' in r.text


@pytest.mark.asyncio
async def test_provenance_renders_in_trail_card(client_factory, seed_user,
                                                mint_session, seed_node, seed_edge):
    """derived_from / triggered_by / supersedes render in the Provenienz trail
    card (wave B). Since the a44 sign-off (q3) the connections card counts them
    too, folded into its own closed group — never among the plain groups."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Decision v2")
    src = await seed_node(title="Research doc")
    newer = await seed_node(title="Decision v3")
    await seed_edge(a, src, label="derived_from")    # out on A
    await seed_edge(newer, a, label="supersedes")    # in on A → superseded by
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert "Provenienz" in r.text
    trail = _trail(r.text)
    assert "abgeleitet von" in trail and f'href="/entities/{src}"' in trail
    assert "ersetzt durch" in trail and f'href="/entities/{newer}"' in trail
    # in the card, provenance peers sit only in the closed Provenienz fold
    card = _card(r.text)
    fold = card[card.index('<details class="conn-fold conn-prov">'):]
    fold = fold[:fold.index("</details>")]
    for peer in (src, newer):
        assert card.count(f'href="/entities/{peer}"') == fold.count(f'href="/entities/{peer}"') == 1


@pytest.mark.asyncio
async def test_incoming_mentions_are_collapsed_backlinks(client_factory, seed_user,
                                                         mint_session, seed_node,
                                                         seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Popular node")
    m = await seed_node(title="Some note")
    await seed_edge(m, a, label="mentions")          # in on A
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert "Erwähnt in (1)" in r.text
    assert '<details class="backlinks">' in r.text
    assert f'href="/entities/{m}"' in r.text
    # outgoing mentions stay a normal group, not a backlink
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r_m = await cl.get(f"/entities/{m}")
    assert _group(r_m.text, "mentions", 1)
    assert "Erwähnt in" not in r_m.text


@pytest.mark.asyncio
async def test_large_group_is_collapsed(client_factory, seed_user, mint_session,
                                        seed_node, seed_edge):
    """Groups with more than 8 rows collapse into a native details element."""
    uid = await seed_user()
    tok = await mint_session(uid)
    p = await seed_node(title="Hub project", kind="project")
    for i in range(9):
        child = await seed_node(title=f"Child {i}")
        await seed_edge(child, p, label="part_of")   # in on P
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        # active project-Nodes redirect to /projects/{id} (S5-B Task 4);
        # ?raw=1 keeps this test on the plain entity view it's exercising.
        r = await cl.get(f"/entities/{p}?raw=1")
    assert _group(r.text, "part_of", 9)
    # the group header is a <summary> inside a collapsed <details>
    assert re.search(r'<details>\s*<summary class="conn-group-h"><span class="rel-raw">'
                     r'part_of</span>', r.text)


@pytest.mark.asyncio
async def test_unknown_relation_renders_its_raw_label(client_factory, seed_user,
                                                     mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    b = await seed_node(title="Node B")
    await seed_edge(a, b, label="frobnicates")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert _group(r.text, "frobnicates", 1)


@pytest.mark.asyncio
async def test_connection_rows_carry_data_attributes(client_factory, seed_user,
                                                     mint_session, seed_node, seed_edge):
    """cmdk neighbor mode + keys.js read the neighborhood from the DOM."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    b = await seed_node(title="Node B", kind="task")
    await seed_edge(a, b, label="depends_on")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert f'data-peer-id="{b}"' in r.text
    assert 'data-peer-title="Node B"' in r.text
    assert 'data-relation="depends_on"' in r.text
    assert 'data-direction="out"' in r.text
    assert 'data-peer-kind="task"' in r.text
    # the full-row link keys.js walks (WP-1 F018)
    assert f'<a class="conn-link" href="/entities/{b}"' in r.text


@pytest.mark.asyncio
async def test_breadcrumb_resolves_part_of_chain(client_factory, seed_user,
                                                 mint_session, seed_node, seed_edge):
    """Breadcrumb shows the part_of ancestry root-first instead of the UUID."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Leaf task")
    epic = await seed_node(title="Epic Y")
    proj = await seed_node(title="Project X", kind="project")
    await seed_edge(a, epic, label="part_of")
    await seed_edge(epic, proj, label="part_of")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert f'<span class="mono">{a}</span>' not in r.text      # raw UUID gone
    crumb = r.text[r.text.index('class="ph-crumb"'):r.text.index("doc-title")]
    assert f'href="/entities/{proj}"' in crumb
    assert f'href="/entities/{epic}"' in crumb
    assert crumb.index(str(proj)) < crumb.index(str(epic))     # root first
    assert "Leaf task" in crumb                                # current as leaf


@pytest.mark.asyncio
async def test_breadcrumb_is_cycle_safe(client_factory, seed_user, mint_session,
                                        seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Cycle A")
    b = await seed_node(title="Cycle B")
    await seed_edge(a, b, label="part_of")
    await seed_edge(b, a, label="part_of")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert r.status_code == 200
    crumb = r.text[r.text.index('class="ph-crumb"'):r.text.index("doc-title")]
    assert crumb.count(f'href="/entities/{b}"') == 1


@pytest.mark.asyncio
async def test_breadcrumb_cuts_secret_ancestor(client_factory, seed_user,
                                               mint_session, seed_node, seed_edge):
    """A secret ancestor must not leak its title — chain is cut there."""
    uid = await seed_user()                                    # non-admin
    tok = await mint_session(uid)
    a = await seed_node(title="Public child")
    s = await seed_node(title="Hidden vault", kind="secret")
    await seed_edge(a, s, label="part_of")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert r.status_code == 200
    assert "Hidden vault" not in r.text


@pytest.mark.asyncio
async def test_origin_line_under_badges(client_factory, seed_user, mint_session,
                                        seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="ADR v1")
    doc = await seed_node(title="Challenge doc")
    inc = await seed_node(title="Incident 42")
    await seed_edge(a, doc, label="derived_from")
    await seed_edge(a, inc, label="triggered_by")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert 'class="origin-row' in r.text
    origin = r.text[r.text.index("origin-row"):r.text.index("doc-body")]
    assert "abgeleitet von" in origin and "Challenge doc" in origin
    assert "ausgelöst durch" in origin and "Incident 42" in origin


@pytest.mark.asyncio
async def test_body_tag_carries_entity_id(client_factory, seed_user, mint_session,
                                          seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
        r_dash = await cl.get("/projects")
    # Body carries the entity id (keys.js/cmdk neighbourhood); since S5-C additionally
    # data-entity-title/-kind for the "recently viewed" push (knowledge.js).
    assert '<body class="doc"' in r.text
    assert f'data-entity-id="{a}"' in r.text
    assert "data-entity-id" not in r_dash.text                 # detail page only


@pytest.mark.asyncio
async def test_keys_js_included_and_served(client_factory, seed_user, mint_session,
                                           seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
        asset = await cl.get(f"/assets/{ASSET_V}/keys.js")
    assert "/keys.js" in r.text
    assert asset.status_code == 200


@pytest.mark.asyncio
async def test_help_documents_keyboard(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get("/help")
    assert "j / k" in r.text
    assert "[ / ]" in r.text
    assert "supersedes-Kette" in r.text


@pytest.mark.asyncio
async def test_empty_state_still_renders(client_factory, seed_user, mint_session,
                                         seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Lonely node")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert "Noch keine Verbindungen" in r.text
    assert 'doc-h-n">0<' in r.text


# --- review-pass regressions (adversarial review 2026-06-11) -----------------


@pytest.mark.asyncio
async def test_breadcrumb_never_mixes_branches(client_factory, seed_user,
                                               mint_session, seed_node, seed_edge):
    """One connected chain only: an ancestor reachable solely via a sibling
    branch must not appear (DISTINCT-ON-per-depth regression)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    x = await seed_node(title="Leaf X")
    alpha = await seed_node(title="Alpha parent")      # title-min → chosen branch
    zeta = await seed_node(title="Zeta parent")
    bluebird = await seed_node(title="Bluebird grandparent")  # only above Zeta
    await seed_edge(x, alpha, label="part_of")
    await seed_edge(x, zeta, label="part_of")
    await seed_edge(zeta, bluebird, label="part_of")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{x}")
    crumb = r.text[r.text.index('class="ph-crumb"'):r.text.index("doc-title")]
    assert f'href="/entities/{alpha}"' in crumb
    assert "Bluebird grandparent" not in crumb         # other branch's ancestor


@pytest.mark.asyncio
async def test_breadcrumb_no_structure_leak_behind_secret(client_factory, seed_user,
                                                          mint_session, seed_node,
                                                          seed_edge):
    """An ancestor reachable only through a secret node must never render,
    even when a public sibling parent wins the per-hop pick."""
    uid = await seed_user()                            # non-admin
    tok = await mint_session(uid)
    x = await seed_node(title="Child X")
    alpha = await seed_node(title="Alpha public")
    s = await seed_node(title="Zecret vault", kind="secret")
    beta = await seed_node(title="Beta behind secret")
    await seed_edge(x, alpha, label="part_of")
    await seed_edge(x, s, label="part_of")
    await seed_edge(s, beta, label="part_of")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{x}")
    assert "Zecret vault" not in r.text
    assert "Beta behind secret" not in r.text          # hidden structure stays hidden
    crumb = r.text[r.text.index('class="ph-crumb"'):r.text.index("doc-title")]
    assert f'href="/entities/{alpha}"' in crumb        # public chain still works


@pytest.mark.asyncio
async def test_breadcrumb_secret_sibling_does_not_shadow_public_parent(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    """A secret parent whose title sorts first must be skipped in favor of a
    visible parent, not empty the breadcrumb."""
    uid = await seed_user()
    tok = await mint_session(uid)
    x = await seed_node(title="Child X")
    s = await seed_node(title="AAA vault", kind="secret")   # sorts before the public one
    pub = await seed_node(title="ZZZ project", kind="project")
    await seed_edge(x, s, label="part_of")
    await seed_edge(x, pub, label="part_of")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{x}")
    assert "AAA vault" not in r.text
    crumb = r.text[r.text.index('class="ph-crumb"'):r.text.index("doc-title")]
    assert f'href="/entities/{pub}"' in crumb


@pytest.mark.asyncio
async def test_breadcrumb_ignores_self_edge(client_factory, seed_user,
                                            mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Self-contained")
    await seed_edge(a, a, label="part_of")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert r.status_code == 200
    crumb = r.text[r.text.index('class="ph-crumb"'):r.text.index("doc-title")]
    assert f'href="/entities/{a}"' not in crumb        # not its own parent


@pytest.mark.asyncio
async def test_breadcrumb_depth_capped_at_four(client_factory, seed_user,
                                               mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    nodes = [await seed_node(title=f"Level {i}") for i in range(7)]
    for child, parent in zip(nodes, nodes[1:]):
        await seed_edge(child, parent, label="part_of")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{nodes[0]}")
    crumb = r.text[r.text.index('class="ph-crumb"'):r.text.index("doc-title")]
    # exactly 4 ancestor links (the /entities root link has no trailing slash)
    assert crumb.count('href="/entities/') == 4


@pytest.mark.asyncio
async def test_superseded_by_label_lands_in_provenance(client_factory, seed_user,
                                                       mint_session, seed_node,
                                                       seed_edge):
    """The inverse label is first-class: superseded_by-out == supersedes-in."""
    uid = await seed_user()
    tok = await mint_session(uid)
    old = await seed_node(title="Decision v1")
    new = await seed_node(title="Decision v2")
    await seed_edge(old, new, label="superseded_by")   # out on old
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{old}")
    assert "Provenienz" in r.text
    trail = _trail(r.text)
    assert "ersetzt durch" in trail and f'href="/entities/{new}"' in trail


@pytest.mark.asyncio
async def test_origin_line_picks_alphabetically_first_peer(client_factory, seed_user,
                                                           mint_session, seed_node,
                                                           seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="ADR")
    z = await seed_node(title="Zulu source")
    b = await seed_node(title="Alpha source")
    await seed_edge(a, z, label="derived_from")        # inserted first
    await seed_edge(a, b, label="derived_from")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    origin = r.text[r.text.index("origin-row"):r.text.index("doc-body")]
    assert "Alpha source" in origin
    assert "Zulu source" not in origin


@pytest.mark.asyncio
async def test_inverse_relations_keep_their_raw_groups(client_factory, seed_user,
                                                       mint_session, seed_node, seed_edge):
    """part_of-in and contains-out are two stored relations: no invented
    inverse phrase merges them any more (Puls v3 §4.3)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    p = await seed_node(title="Project P", kind="project")
    c1 = await seed_node(title="Child via part_of")
    c2 = await seed_node(title="Child via contains")
    await seed_edge(c1, p, label="part_of")            # in on P
    await seed_edge(p, c2, label="contains")           # out on P
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        # active project-Nodes redirect to /projects/{id} (S5-B Task 4);
        # ?raw=1 keeps this test on the plain entity view it's exercising.
        r = await cl.get(f"/entities/{p}?raw=1")
    assert _group(r.text, "part_of", 1) and _group(r.text, "contains", 1)
    assert r.text.count('<span class="rel-raw">') == 2


@pytest.mark.asyncio
async def test_code_block_highlighted_and_copy_assets_wired(
        client_factory, seed_user, mint_session, seed_node):
    """A fenced code body renders as a server-highlighted <pre> (Pygments,
    class-based spans → CSP-clean) and the detail page ships the highlight CSS +
    the copy-button JS."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Runbook", body="```sql\nSELECT 1;\n```")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as cl:
        r = await cl.get(f"/entities/{a}")
    assert r.status_code == 200
    assert '<pre class="highlight">' in r.text          # highlighted code block
    assert 'class="language-sql"' in r.text
    assert 'class="k"' in r.text                          # Pygments keyword span (SELECT)
    assert f"/assets/{ASSET_V}/code.css" in r.text        # highlight CSS linked
    assert f"/assets/{ASSET_V}/codecopy.js" in r.text     # copy-button JS wired
