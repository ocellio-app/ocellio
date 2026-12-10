"""Knowledge v3 (a45, spec §5.2 A, plan B8) — data of the start view without search.

- ``recent_by_project``: active, non-secret nodes with ``updated_at`` after
  the marker, grouped by project (at most three projects, four rows each),
  ``is_new`` = created after the marker, per group ``new_n``/``changed_n``;
  nodes without a project as their own group at the end, commits not (pushes).
- ``hubs`` (ADR G4 „Gut vernetzt"): by active edges to visible peers,
  without project nodes, secret peers not counted, no visit component.
- ``latest``: „Zuletzt geändert" without a marker or without a change.
- ``skills``: count and the three most recently changed skills.
"""
from __future__ import annotations

from datetime import timedelta

from ocellio.web.pulse_data import project_color_idx
from ocellio.web.knowledge_start import hubs, latest, recent_by_project, skills


async def _ago(pool, nid, *, created=None, updated=None):
    async with pool.acquire() as conn:
        if created is not None:
            await conn.execute("UPDATE nodes SET created_at = now() - $2::interval "
                               "WHERE id = $1::uuid", nid, created)
        if updated is not None:
            await conn.execute("UPDATE nodes SET updated_at = now() - $2::interval "
                               "WHERE id = $1::uuid", nid, updated)


async def _since(pool, days: int):
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT now() - make_interval(days => $1)", days)


async def _member(seed_node, seed_edge, project, **kw):
    nid = await seed_node(**kw)
    await seed_edge(nid, project, label="part_of")
    return nid


async def test_recent_groups_by_project_with_new_and_changed(pool, seed_node, seed_edge):
    p1 = await seed_node(kind="project", title="Werkbank")
    p2 = await seed_node(kind="project", title="Leitstand")
    for p in (p1, p2):
        await _ago(pool, p, created=timedelta(days=40), updated=timedelta(days=40))
    n1 = await _member(seed_node, seed_edge, p1, title="Neu eins")
    n2 = await _member(seed_node, seed_edge, p1, title="Neu zwei", kind="task")
    ch = await _member(seed_node, seed_edge, p1, title="Geändert")
    await _ago(pool, ch, created=timedelta(days=20))
    old = await _member(seed_node, seed_edge, p1, title="Ruhig")
    await _ago(pool, old, created=timedelta(days=20), updated=timedelta(days=9))
    await _member(seed_node, seed_edge, p1, kind="secret", title="Geheim frisch")
    await _member(seed_node, seed_edge, p1, kind="commit", title="fix: frisch")
    await _member(seed_node, seed_edge, p2, title="Leitstand neu")
    orphan = await seed_node(title="Waise")
    await _ago(pool, orphan, created=timedelta(days=30))

    async with pool.acquire() as conn:
        r = await recent_by_project(conn, since=await _since(pool, 3))

    assert [g["title"] for g in r["groups"]] == ["Werkbank", "Leitstand"]
    wb = r["groups"][0]
    assert (wb["new_n"], wb["changed_n"], wb["total"]) == (2, 1, 3)
    assert wb["id"] == p1 and wb["pj_idx"] == project_color_idx(p1)
    assert {row["id"] for row in wb["rows"]} == {n1, n2, ch}
    assert {row["id"]: row["is_new"] for row in wb["rows"]} == {n1: True, n2: True, ch: False}
    assert r["orphan"]["total"] == 1 and r["orphan"]["rows"][0]["title"] == "Waise"
    assert r["orphan"]["changed_n"] == 1
    titles = {row["title"] for g in r["groups"] for row in g["rows"]}
    assert not {"Ruhig", "Geheim frisch", "fix: frisch"} & titles
    assert r["total"] == 5


async def test_recent_caps_rows_and_projects(pool, seed_node, seed_edge):
    ps = []
    for i in range(5):
        p = await seed_node(kind="project", title=f"Projekt {i}")
        await _ago(pool, p, updated=timedelta(days=30))
        ps.append(p)
    for i in range(6):
        await _member(seed_node, seed_edge, ps[0], title=f"Viel {i}")
    for n, p in zip((3, 2, 1, 1), ps[1:]):
        for i in range(n):
            await _member(seed_node, seed_edge, p, title=f"Etwas {n}.{i}")

    async with pool.acquire() as conn:
        r = await recent_by_project(conn, since=await _since(pool, 1))

    assert [g["title"] for g in r["groups"]] == ["Projekt 0", "Projekt 1", "Projekt 2"]
    assert len(r["groups"][0]["rows"]) == 4 and r["groups"][0]["more_n"] == 2
    assert r["more_projects"] == 2
    # rows newest change first
    ups = [row["updated_at"] for row in r["groups"][0]["rows"]]
    assert ups == sorted(ups, reverse=True)


async def test_recent_is_empty_without_changes(pool, seed_node):
    n = await seed_node(title="Alt")
    await _ago(pool, n, created=timedelta(days=9), updated=timedelta(days=9))
    async with pool.acquire() as conn:
        r = await recent_by_project(conn, since=await _since(pool, 2))
    assert r["groups"] == [] and r["orphan"] is None and r["total"] == 0


async def test_hubs_count_visible_peers_without_projects_and_secrets(pool, seed_node,
                                                                    seed_edge):
    hub = await seed_node(title="Drehkreuz")
    zweit = await seed_node(title="Zweiter")
    peers = [await seed_node(title=f"Peer {i}") for i in range(3)]
    secrets = [await seed_node(kind="secret", title=f"Geheim {i}") for i in range(4)]
    proj = await seed_node(kind="project", title="Projekt-Knoten")
    geheim_hub = await seed_node(kind="secret", title="Geheimer Hub")
    for p in peers:
        await seed_edge(hub, p)
    for s in secrets:
        await seed_edge(s, zweit)          # secret peers do not count
        await seed_edge(geheim_hub, s)
    await seed_edge(zweit, peers[0])
    for p in peers + [hub, zweit]:
        await seed_edge(p, proj, label="part_of")
    for p in peers:
        await seed_edge(geheim_hub, p)
    # An ended edge does not count.
    eid = await seed_edge(zweit, peers[1])
    async with pool.acquire() as conn:
        await conn.execute("UPDATE edges SET valid_to = now() WHERE id = $1::uuid", eid)
        rows = await hubs(conn, limit=10)
        top4 = await hubs(conn, limit=4)

    titles = [r["title"] for r in rows]
    assert titles[0] == "Drehkreuz" and rows[0]["n"] == 4      # 3 peers + part_of
    assert "Projekt-Knoten" not in titles
    assert not any("Geheim" in t for t in titles)
    by = {r["title"]: r["n"] for r in rows}
    # "Zweiter": peer 0 + part_of; four secret peers and the ended edge do not count
    assert by == {"Drehkreuz": 4, "Peer 0": 3, "Peer 1": 2, "Peer 2": 2, "Zweiter": 2}
    # tie: by title
    assert titles == ["Drehkreuz", "Peer 0", "Peer 1", "Peer 2", "Zweiter"]
    assert [r["title"] for r in top4] == titles[:4]
    assert all(r["kind"] for r in rows) and all(r["id"] for r in rows)


async def test_latest_lists_newest_changes(pool, seed_node):
    a = await seed_node(title="Älter")
    await _ago(pool, a, updated=timedelta(days=2))
    await seed_node(title="Neuer")
    await seed_node(kind="secret", title="Geheim")
    async with pool.acquire() as conn:
        rows = await latest(conn, limit=10)
    assert [r["title"] for r in rows] == ["Neuer", "Älter"]


async def test_skills_summary(pool, seed_node):
    for i, name in enumerate(["5-Whys", "Runbook", "Post-Mortem", "STRIDE"]):
        s = await seed_node(kind="skill", title=name)
        await _ago(pool, s, updated=timedelta(hours=i))
    await seed_node(kind="skill", title="Archiviert", status="archived")
    async with pool.acquire() as conn:
        r = await skills(conn)
    assert r == {"n": 4, "names": ["5-Whys", "Runbook", "Post-Mortem"]}
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM nodes WHERE kind = 'skill'")
        assert await skills(conn) is None


async def test_commit_with_many_refs_is_no_hub(pool, seed_node, seed_edge):
    """Commits are missing from the start view lists (pushes appear in the Puls) —
    also under „Gut vernetzt", even if a commit references many targets.
    Its edges still count for the targets (counting as in the preview)."""
    commit = await seed_node(kind="commit", title="feat: grosser Commit")
    ziele = [await seed_node(title=f"Ziel {i}") for i in range(8)]
    for z in ziele:
        await seed_edge(commit, z, label="implements")
    async with pool.acquire() as conn:
        rows = await hubs(conn, limit=10)
    assert "commit" not in {r["kind"] for r in rows}
    assert {r["title"]: r["n"] for r in rows} == {f"Ziel {i}": 1 for i in range(8)}
