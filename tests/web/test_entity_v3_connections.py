"""Puls v3 a44 — entity page, connections (spec §5.5 no. 7, plan B9/E):
filter ``?verb=alle|cross|in`` BEFORE group_connections, groups by raw label,
cross badge with the project of the other side (ADR N5: project sets disjoint,
a sub-project belongs to its parent project), who/when per connection from
``edges.created_by``/``created_at``. Secret peers are neither listed nor
counted — not even for an admin."""
from __future__ import annotations

import re

import pytest

from ocellio.auth.sessions import COOKIE_NAME


async def _scene(pool, seed_node, seed_edge, *, actor: str | None = None) -> dict[str, str]:
    """N (document) in project A. Outgoing „mentions" to M (in A and B), K (only
    in B), T (in sub-project SA of A), O (without a project); „depends_on" to the
    secret S in B. Incoming „depends_on" from K2 (only in B)."""
    ids = {
        "A": await seed_node(kind="project", title="Alpha"),
        "B": await seed_node(kind="project", title="Beta"),
        "SA": await seed_node(kind="project", title="Alpha-Sub"),
        "N": await seed_node(kind="document", title="Eintrag N"),
        "M": await seed_node(kind="note", title="In beiden"),
        "K": await seed_node(kind="note", title="Nur Beta"),
        "K2": await seed_node(kind="task", title="Beta-Aufgabe"),
        "T": await seed_node(kind="task", title="Im Sub"),
        "O": await seed_node(kind="note", title="Lose Notiz"),
        "S": await seed_node(kind="secret", title="Tresor-Schluessel"),
    }
    for src, dst in [("SA", "A"), ("N", "A"), ("M", "A"), ("M", "B"), ("K", "B"),
                     ("K2", "B"), ("T", "SA"), ("S", "B")]:
        await seed_edge(ids[src], ids[dst], label="part_of")
    for peer in ("M", "K", "T", "O"):
        await seed_edge(ids["N"], ids[peer], label="mentions")
    await seed_edge(ids["N"], ids["S"], label="depends_on")
    await seed_edge(ids["K2"], ids["N"], label="depends_on")
    if actor is not None:
        async with pool.acquire() as conn:
            await conn.execute("UPDATE edges SET created_by = $1", actor)
    return ids


def _section(html: str) -> str:
    start = html.index('id="verbindungen"')
    return html[start:html.index("</section>", start)]


def _rows(section: str) -> list[tuple[str, str]]:
    """(peer_id, direction) je Verbindungszeile, in Anzeige-Reihenfolge."""
    return re.findall(r'<div class="connection-row[^"]*" data-peer-id="([^"]+)"'
                      r'[^>]*data-direction="(in|out)"', section)


async def _get(client_factory, mint_session, uid, path):
    async with client_factory({COOKIE_NAME: await mint_session(uid), "ocellio_lang": "de"}) as c:
        r = await c.get(path)
    assert r.status_code == 200
    return r.text


@pytest.mark.asyncio
async def test_verb_cross_lists_only_cross_connections(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge)
    html = await _get(client_factory, mint_session, await seed_user(),
                      f"/entities/{ids['N']}?verb=cross")
    rows = _rows(_section(html))
    assert sorted(p for p, _d in rows) == sorted([ids["K"], ids["K2"]])
    section = _section(html)
    # Badge names the project of the other side, in its colour step (pjb-N)
    assert section.count("⇄ Beta") == 2
    assert re.search(r'class="xbadge pjb-[0-4]"', section)


@pytest.mark.asyncio
async def test_verb_in_lists_only_incoming_connections(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge)
    html = await _get(client_factory, mint_session, await seed_user(),
                      f"/entities/{ids['N']}?verb=in")
    assert _rows(_section(html)) == [(ids["K2"], "in")]
    assert "←" in _section(html)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "?verb=alle", "?verb=quatsch"])
async def test_default_and_unknown_verb_show_all(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user, query):
    ids = await _scene(pool, seed_node, seed_edge)
    html = await _get(client_factory, mint_session, await seed_user(),
                      f"/entities/{ids['N']}{query}")
    peers = {p for p, _d in _rows(_section(html))}
    assert peers == {ids[k] for k in ("A", "M", "K", "K2", "T", "O")}
    assert re.search(r'<a class="seg-pill is-on"[^>]*aria-current="true"[^>]*>Alle</a>',
                     html)


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_secret_peer_neither_listed_nor_counted(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user, admin):
    ids = await _scene(pool, seed_node, seed_edge)
    uid = await seed_user(is_admin=admin)
    for query in ("", "?verb=cross"):
        html = await _get(client_factory, mint_session, uid, f"/entities/{ids['N']}{query}")
        assert "Tresor" not in html and ids["S"] not in html
    # Meta line: six connections (part_of A included), two of them
    # cross-project — the edge to the secret in B counts in no number.
    meta = re.search(r'<div class="doc-meta">(.*?)</div>', html, re.S).group(1)
    assert "6 Verbindungen" in meta and "2 zu anderen Projekten" in meta
    assert 'doc-h-n">6<' in html


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_rows_name_who_and_when_from_the_edge(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    uid = await seed_user()
    ids = await _scene(pool, seed_node, seed_edge, actor=uid)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE edges SET created_by = 'curator' "
                           "WHERE dst_id = $1::uuid", ids["O"])
    section = _section(await _get(client_factory, mint_session, uid,
                                  f"/entities/{ids['N']}"))
    metas = dict(re.findall(r'<div class="connection-row[^"]*" data-peer-id="([^"]+)"'
                            r'.*?<span class="conn-meta">(.*?)</span>',
                            section, re.S))
    assert metas[ids["K"]].startswith("note · Human · ")          # user name instead of UUID
    assert metas[ids["O"]].startswith("note · Kurator · ")        # ACTOR_LABEL
    assert "gerade eben" in metas[ids["K"]]                       # timefmt, never ISO
    assert uid not in section


@pytest.mark.asyncio
async def test_groups_carry_the_raw_relation_label(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    """Raw label instead of phrases (spec §4.3/§5.5): outgoing and incoming
    edges of the same relation are in ONE group, the direction is carried by the
    row (→/←). No more invented inverse labels."""
    a = await seed_node(title="Knoten A")
    b = await seed_node(title="Knoten B")
    c = await seed_node(title="Knoten C")
    await seed_edge(a, b, label="depends_on")
    await seed_edge(c, a, label="depends_on")
    section = _section(await _get(client_factory, mint_session, await seed_user(),
                                  f"/entities/{a}"))
    assert re.search(r'class="conn-group-h"><span class="rel-raw">depends_on</span>'
                     r'\s*<span class="conn-group-n">· 2</span>', section)
    assert "Depends on" not in section and "Required by" not in section
    assert _rows(section) == [(b, "out"), (c, "in")]              # → before ←


@pytest.mark.asyncio
async def test_filter_pills_keep_as_of_and_jump_to_the_section(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge)
    html = await _get(client_factory, mint_session, await seed_user(),
                      f"/entities/{ids['N']}?as_of=2030-01-01&verb=in")
    pills = re.findall(r'<a class="seg-pill[^"]*" href="([^"]+)"', html)
    assert len(pills) == 3
    assert all("as_of=2030-01-01" in h and h.endswith("#verbindungen") for h in pills)
    assert any("verb=cross" in h for h in pills)


@pytest.mark.asyncio
@pytest.mark.parametrize(("verb", "text"), [
    ("cross", "Keine Verbindungen zu anderen Projekten."),
    ("in", "Keine eingehenden Verbindungen."),
])
async def test_empty_filter_names_the_filter_and_offers_reset(
        client_factory, mint_session, seed_node, seed_edge, seed_user, verb, text):
    a = await seed_node(title="Allein")
    b = await seed_node(title="Nachbar")
    await seed_edge(a, b, label="mentions")
    section = _section(await _get(client_factory, mint_session, await seed_user(),
                                  f"/entities/{a}?verb={verb}"))
    assert text in section
    assert re.search(r'<a class="conn-reset" href="\?verb=alle#verbindungen">'
                     r'Alle Verbindungen zeigen</a>', section)
    assert _rows(section) == []


@pytest.mark.asyncio
async def test_provenance_rows_carry_the_cross_badge_and_count(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    """Spec §4.3: the cross badge appears wherever an edge is cross — also
    on direct provenance peers. Since the acceptance (q3) they count too: the
    card (and its filter „Andere Projekte") shows them in the provenance group."""
    ids = await _scene(pool, seed_node, seed_edge)
    old = await seed_node(kind="decision", title="Vorgaenger in Beta")
    await seed_edge(old, ids["B"], label="part_of")
    await seed_edge(ids["N"], old, label="supersedes")
    html = await _get(client_factory, mint_session, await seed_user(),
                      f"/entities/{ids['N']}")
    trail = html[html.index("trail-card"):html.index("</ol>", html.index("trail-card"))]
    assert re.search(r'Vorgaenger in Beta</a>\s*<span class="xbadge pjb-[0-4]">⇄ Beta</span>',
                     trail)
    meta = re.search(r'<div class="doc-meta">(.*?)</div>', html, re.S).group(1)
    assert "3 zu anderen Projekten" in meta and "davon 1 Provenienz" in meta
