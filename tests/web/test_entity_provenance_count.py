"""a44 after the acceptance (ADR 06ac77fd, q3): the entity page counts provenance
edges (supersedes, superseded_by, derived_from, triggered_by) in the
connection count and names them — „7 Verbindungen, davon 2 Provenienz · 2 zu
anderen Projekten". Counting as in „Gut vernetzt" and the hover preview
(``edge_count``): every active edge to a visible peer, whatever its
status, a self-edge once, secret peers never. Ego and graph panel
draw only active nodes — an archived predecessor counts here, the
neighbourhood is then omitted instead of standing empty next to the number. The
filter „Andere Projekte" lists exactly the counted cross edges —
including the provenance edge into another project."""
from __future__ import annotations

import re

import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



async def _scene(seed_node, seed_edge) -> dict[str, str]:
    """N (decision) in Alpha. Card: part_of Alpha, mentions M (Alpha) and
    K (Beta, cross), incoming mentions from Q (Alpha), one self-edge.
    Provenance: supersedes Old (Beta, cross), derived_from R (Alpha).
    depends_on to the secret S in Beta counts nowhere."""
    ids = {
        "A": await seed_node(kind="project", title="Alpha"),
        "B": await seed_node(kind="project", title="Beta"),
        "N": await seed_node(kind="decision", title="Eintrag N"),
        "M": await seed_node(kind="note", title="Notiz Alpha"),
        "K": await seed_node(kind="note", title="Notiz Beta"),
        "Q": await seed_node(kind="task", title="Aufgabe Q"),
        "Old": await seed_node(kind="decision", title="Vorgaenger Beta"),
        "R": await seed_node(kind="document", title="Recherche Alpha"),
        "S": await seed_node(kind="secret", title="Tresor-Schluessel"),
    }
    for src, dst in [("N", "A"), ("M", "A"), ("K", "B"), ("Q", "A"), ("Old", "B"),
                     ("R", "A"), ("S", "B")]:
        await seed_edge(ids[src], ids[dst], label="part_of")
    await seed_edge(ids["N"], ids["M"], label="mentions")
    await seed_edge(ids["N"], ids["K"], label="mentions")
    await seed_edge(ids["Q"], ids["N"], label="mentions")
    await seed_edge(ids["N"], ids["N"], label="relates_to")
    await seed_edge(ids["N"], ids["Old"], label="supersedes")
    await seed_edge(ids["N"], ids["R"], label="derived_from")
    await seed_edge(ids["N"], ids["S"], label="depends_on")
    return ids


def _section(html: str) -> str:
    start = html.index('id="verbindungen"')
    return html[start:html.index("</section>", start)]


def _peers(section: str) -> list[str]:
    return re.findall(r'<div class="connection-row[^"]*" data-peer-id="([^"]+)"', section)


def _meta(html: str) -> str:
    return re.sub(r"<[^>]+>|\s+", " ",
                  re.search(r'<div class="doc-meta">(.*?)</div>', html, re.S).group(1))


async def _get(client, path: str) -> str:
    r = await client.get(path)
    assert r.status_code == 200
    return r.text


@pytest.mark.asyncio
async def test_meta_counts_provenance_and_names_it(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(seed_node, seed_edge)
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user()), "ocellio_lang": "de"}) as c:
        html = await _get(c, f"/entities/{ids['N']}")
        preview = (await c.get(f"/api/entities/{ids['N']}/preview")).json()
        ego = (await c.get(f"/api/graph?focus={ids['N']}&depth=1")).json()
    meta = " ".join(_meta(html).split())
    assert "7 Verbindungen, davon 2 Provenienz" in meta
    assert "2 zu anderen Projekten" in meta
    assert re.search(r'id="verbindungen-h">Verbindungen <span class="doc-h-n">7<', html)
    # The same number as the hover preview and the edge list of the graph
    # panel (a self-edge once; the „n Kanten" number in the panel counts it
    # twice, graph_payload as in v1).
    assert preview["edge_count"] == 7
    incident = [e for e in ego["edges"] if ids["N"] in (e["source"], e["target"])]
    assert len(incident) == 7
    assert "Tresor" not in html and ids["S"] not in html


@pytest.mark.asyncio
async def test_card_lists_every_counted_connection(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    """The card shows what it counts: provenance as its own group, collapsed under „Alle"
    (the chain is on the right), next to it groups and backlinks."""
    ids = await _scene(seed_node, seed_edge)
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user()), "ocellio_lang": "de"}) as c:
        section = _section(await _get(c, f"/entities/{ids['N']}"))
    assert sorted(_peers(section)) == sorted(ids[k] for k in ("A", "M", "K", "Q", "N", "Old", "R"))
    prov = re.search(r'<details class="conn-fold conn-prov"(?P<open> open)?>\s*'
                     r'<summary>Provenienz \((?P<n>\d+)\)</summary>(?P<body>.*?)</details>',
                     section, re.S)
    assert prov and prov["n"] == "2" and prov["open"] is None
    assert sorted(_peers(prov["body"])) == sorted([ids["Old"], ids["R"]])


@pytest.mark.asyncio
async def test_cross_filter_lists_exactly_the_counted_cross_edges(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(seed_node, seed_edge)
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user()), "ocellio_lang": "de"}) as c:
        html = await _get(c, f"/entities/{ids['N']}?verb=cross")
    section = _section(html)
    assert sorted(_peers(section)) == sorted([ids["K"], ids["Old"]])
    # Under the filter the provenance group is open, the number in the header stays.
    assert '<details class="conn-fold conn-prov" open>' in section
    assert "2 zu anderen Projekten" in _meta(html)


@pytest.mark.asyncio
async def test_without_provenance_the_meta_line_names_none(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    a = await seed_node(title="Allein")
    b = await seed_node(title="Nachbar")
    await seed_edge(a, b, label="mentions")
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user()), "ocellio_lang": "de"}) as c:
        html = await _get(c, f"/entities/{a}")
    meta = " ".join(_meta(html).split())
    assert "1 Verbindung · 0 zu anderen Projekten" in meta
    assert "Provenienz" not in meta and "conn-prov" not in html


@pytest.mark.asyncio
async def test_archived_predecessor_counts_but_draws_no_empty_neighbourhood(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    """Review a44: versioning means supersedes + archive. The only edge
    of a new entry often points to the archived predecessor — the page
    counts it („1 Verbindung, davon 1 Provenienz"), the ego draws only
    active nodes. Then the neighbourhood is omitted instead of standing empty
    next to it; likewise on the page of the archived predecessor itself."""
    new = await seed_node(kind="decision", title="Regel v2")
    old = await seed_node(kind="decision", title="Regel v1", status="archived")
    await seed_edge(new, old, label="supersedes")
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user()), "ocellio_lang": "de"}) as c:
        html = await _get(c, f"/entities/{new}")
        old_html = await _get(c, f"/entities/{old}")
    assert "1 Verbindung, davon 1 Provenienz" in " ".join(_meta(html).split())
    assert "data-ego-focus" not in html and 'id="nachbarschaft-h"' not in html
    assert "data-ego-focus" not in old_html
    # With an active neighbour the neighbourhood is back.
    peer = await seed_node(kind="note", title="Notiz aktiv")
    await seed_edge(new, peer, label="mentions")
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user()), "ocellio_lang": "de"}) as c:
        html = await _get(c, f"/entities/{new}")
    assert f'data-ego-focus="{new}"' in html


@pytest.mark.asyncio
async def test_provenance_rows_carry_the_trail_verbs_for_cmdk(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    """Review a44: ⌘K (cmdk.js) takes the first row in the DOM per peer — since q3
    the provenance group of the card, before the chain. Their rows therefore carry
    the German, direction-dependent verb and the normalised relation of the
    chain; otherwise „superseded_by" appeared without a direction."""
    n = await seed_node(kind="decision", title="Regel v2")
    old = await seed_node(kind="decision", title="Regel v1")
    newer = await seed_node(kind="decision", title="Regel v3")
    src = await seed_node(kind="document", title="Quelle")
    await seed_edge(old, n, label="superseded_by")       # stored inversely: N replaces v1
    await seed_edge(newer, n, label="supersedes")        # v3 replaces N
    await seed_edge(n, src, label="derived_from")
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user()), "ocellio_lang": "de"}) as c:
        section = _section(await _get(c, f"/entities/{n}"))

    def row(peer: str) -> str:
        return re.search(rf'<div class="connection-row[^"]*" data-peer-id="{peer}"[^>]*>',
                         section).group(0)
    assert 'data-relation="supersedes" data-phrase="ersetzt"' in row(old)
    assert 'data-relation="supersedes" data-phrase="ersetzt durch"' in row(newer)
    assert 'data-relation="derived_from" data-phrase="abgeleitet von"' in row(src)


@pytest.mark.asyncio
async def test_peek_partial_counts_and_folds_provenance(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    """Review a44: the peek preview (?partial=1) counts the provenance and
    shows it as its own collapsible group — without „Noch keine Verbindungen." under
    „Verbindungen (1)" when the only edge is a provenance edge."""
    n = await seed_node(kind="decision", title="Nur abgeleitet")
    src = await seed_node(kind="document", title="Grundlage")
    await seed_edge(n, src, label="derived_from")
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user()), "ocellio_lang": "de"}) as c:
        part = await _get(c, f"/entities/{n}?partial=1")
    assert "Verbindungen (1)" in part
    fold = re.search(r'<details class="backlinks">\s*<summary>Provenienz \(1\)</summary>(.*?)</details>',
                     part, re.S)
    assert fold and f"/entities/{src}" in fold.group(1)
    assert "Noch keine Verbindungen." not in part
