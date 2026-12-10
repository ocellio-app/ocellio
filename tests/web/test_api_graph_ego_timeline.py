"""Graph v3 review a47: the time travel of the ego graph (/graph?focus=)
answers each stage like ``as_of`` at that moment (Spec §5.6, Plan B7:
"Grenzen wie beim as_of-Weg"). Before, the ego BFS ran over the edges of
"now" only, so a former neighbour — reachable only over an edge that ended
in the 14-day window — was missing on every stage.

With ``?timeline=1`` the ego payload therefore carries the nodes reachable
within ``depth`` over the edges of the window (running or ended in the last
14 days) and those edges; the client shows at stage k what is reachable from
the focus over the edges of that stage. v1 fields and counts stay those of
"now" (the extra nodes and edges are appended, like the ended edges)."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from ocellio.auth.sessions import COOKIE_NAME


def _t(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def _stage_view(data: dict, focus: str, depth: int, at: datetime | None):
    """What the client shows at a stage (graph-time.js / graph-legend.js):
    edges of that moment, nodes created before it and reachable from the
    focus within depth over those edges. at=None is "jetzt"."""
    def edge_on(e):
        if at is None:
            return not e["valid_to"]
        return _t(e["valid_from"]) < at and (not e["valid_to"] or _t(e["valid_to"]) >= at)

    born = {n["id"] for n in data["nodes"] if at is None or _t(n["created_at"]) < at}
    live = [e for e in data["edges"] if edge_on(e)
            and e["source"] in born and e["target"] in born]
    reach, frontier = {focus}, {focus}
    for _ in range(depth):
        nxt = set()
        for e in live:
            for a, b in ((e["source"], e["target"]), (e["target"], e["source"])):
                if a in frontier and b not in reach:
                    nxt.add(b)
        reach |= nxt
        frontier = nxt
    edges = {e["id"] for e in live if e["source"] in reach and e["target"] in reach}
    return reach, edges


def _as_of_view(data: dict, as_of: datetime):
    """The as_of payload as the client shows it: nodes created after the
    fixed point step back, edges are that moment's already."""
    nodes = {n["id"] for n in data["nodes"] if _t(n["created_at"]) <= as_of}
    edges = {e["id"] for e in data["edges"] if e["source"] in nodes and e["target"] in nodes}
    return nodes, edges


async def _scene(pool, seed_node, seed_edge) -> dict[str, str]:
    """A (focus) — B running; A — M ended 2 days ago; M — X running
    (X only over M, depth 2); B — Y running; A — L starts 1 day ago."""
    ids = {k: await seed_node(kind="note", title=f"Knoten {k}") for k in "ABMXYL"}
    spans = {("A", "B"): (20, None), ("A", "M"): (6, 2), ("M", "X"): (6, None),
             ("B", "Y"): (20, None), ("A", "L"): (1, None)}
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET created_at = now() - interval '30 days' "
                           "WHERE id = ANY($1::uuid[])", list(ids.values()))
        for (src, dst), (start, end) in spans.items():
            eid = await seed_edge(ids[src], ids[dst], label="mentions")
            ids[src + dst] = eid
            await conn.execute(
                "UPDATE edges SET created_at = now() - make_interval(days => $2), "
                "valid_from = now() - make_interval(days => $2), "
                "valid_to = CASE WHEN $3::int IS NULL THEN NULL "
                "ELSE now() - make_interval(days => $3) END WHERE id = $1::uuid",
                eid, start, end)
    return ids


async def _fetch(client_factory, mint_session, seed_user, urls):
    uid = await seed_user()
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        out = []
        for url, params in urls:
            r = await c.get(url, params=params)
            assert r.status_code == 200, (url, params, r.text[:200])
            out.append(r.json())
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [1, 2])
async def test_every_ego_stage_shows_what_as_of_shows(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user, depth):
    ids = await _scene(pool, seed_node, seed_edge)
    a = ids["A"]
    (tl,) = await _fetch(client_factory, mint_session, seed_user,
                         [("/api/graph", {"focus": a, "depth": depth, "timeline": "1"})])
    stages = tl["meta"]["timeline"]["stages"]
    urls = [("/api/graph", {"focus": a, "depth": depth,
                            "as_of": (_t(s["at"]) - timedelta(microseconds=1)).isoformat()})
            for s in stages[:-1]]
    past = await _fetch(client_factory, mint_session, seed_user, urls)
    for k, (stage, as_of) in enumerate(zip(stages[:-1], past)):
        at = _t(stage["at"])
        assert _stage_view(tl, a, depth, at) == _as_of_view(as_of, at - timedelta(microseconds=1)), k
    # stage 10 ends three days back: A — M ran (6 → 2 days ago), A — L not yet
    nodes, edges = _stage_view(tl, a, depth, _t(stages[10]["at"]))
    assert ids["M"] in nodes and ids["AM"] in edges and ids["L"] not in nodes
    assert (ids["X"] in nodes) is (depth == 2)
    now_nodes, _ = _stage_view(tl, a, depth, None)
    assert ids["M"] not in now_nodes and ids["L"] in now_nodes


@pytest.mark.asyncio
async def test_now_and_the_v1_counts_stay_those_of_the_plain_ego_graph(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    ids = await _scene(pool, seed_node, seed_edge)
    a = ids["A"]
    plain, tl = await _fetch(client_factory, mint_session, seed_user, [
        ("/api/graph", {"focus": a, "depth": 2}),
        ("/api/graph", {"focus": a, "depth": 2, "timeline": "1"})])
    # the payload carries the former neighbour and its edges …
    assert {ids["M"], ids["X"]} <= {n["id"] for n in tl["nodes"]}
    assert {ids["AM"], ids["MX"]} <= {e["id"] for e in tl["edges"]}
    # … but "jetzt" shows exactly the plain ego graph
    assert _stage_view(tl, a, 2, None) == (
        {n["id"] for n in plain["nodes"]}, {e["id"] for e in plain["edges"]})
    for key in ("total_entities", "total_edges", "orphan_count", "dropped_edges"):
        assert tl["meta"][key] == plain["meta"][key], key
    by_id = {n["id"]: n for n in tl["nodes"]}
    assert [(n["id"], n["edge_count"], n["is_orphan"]) for n in plain["nodes"]] == [
        (n["id"], by_id[n["id"]]["edge_count"], by_id[n["id"]]["is_orphan"])
        for n in plain["nodes"]]
    # the plain ego graph (no timeline) stays without them
    assert ids["M"] not in {n["id"] for n in plain["nodes"]}
