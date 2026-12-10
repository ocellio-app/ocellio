"""Counter 1 "Neue Entitäten" counts only what is still active and visible
(acceptance a43–a47, question 5, ADR 06ac77fd): an entity created after the marker and
meanwhile archived or merged no longer counts — its
``node_created`` stays in the feed, only the counter leaves it out. Thus
``/entities?seit=besuch`` shows exactly the set of the counter, and the notice
"n weitere inzwischen archiviert oder zusammengeführt" is dropped. The number of
projects below it (``entity_projects``) comes from the same set. A secret
never counts and never appears in the list.

``resolve_events`` gives every node event the current status of its target
(``target_status``); ``new_since`` reads it. Events without the field
(callers without resolution, tests) count as active.
"""
from __future__ import annotations

import pytest

import re
from datetime import datetime, timedelta, timezone
from uuid import UUID

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.core.merge import merge_nodes
from ocellio.core.nodes import archive_node, create_node_with_edges
from ocellio.domain.events import CreateNode
from ocellio.embed.client import StubEmbedder
from ocellio.web.new_since import new_since
from ocellio.web.pulse_data import resolve_events
from ocellio.web.knowledge_data import search_knowledge


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


NOW = datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc)
MARKER = NOW - timedelta(days=2)
PROJECTS = {"pa": "Alpha", "pb": "Beta", "pc": "Gamma"}


def _created(hours_ago: float, project: str | None, **extra) -> dict:
    return {"event_type": "node_created", "project_id": project,
            "project_title": PROJECTS.get(project) if project else None,
            "actor": "a1", "source": "agent", "target_id": f"n{hours_ago}",
            "created_at": NOW - timedelta(hours=hours_ago), **extra}


def test_counter_one_leaves_out_archived_and_merged_entities():
    events = [
        _created(1, "pa", target_status="active"),
        _created(2, "pb", target_status="archived"),
        _created(3, "pc", target_status="merged"),
        _created(4, None, target_status="active"),               # without project
        _created(24 * 3, "pc", target_status="active"),          # before the marker
    ]
    out = new_since(events, since=MARKER, now=NOW, cross_edges=[], projects=PROJECTS)
    assert out["entities"] == 2
    # Beta and Gamma hang only on entities that are no longer active.
    assert out["entity_projects"] == 1


def test_counter_one_reads_events_without_status_as_active():
    out = new_since([_created(1, "pa"), _created(2, "pb")], since=MARKER, now=NOW,
                    cross_edges=[], projects=PROJECTS)
    assert (out["entities"], out["entity_projects"]) == (2, 2)


def test_badge_per_project_still_counts_every_feed_row():
    """Only counter 1 leaves out archived items; the tile badge "+N" still counts
    the visible feed rows — the "angelegt" of a later archived
    entity is in the feed after all."""
    events = [_created(2, "pb", target_status="archived")]
    out = new_since(events, since=MARKER, now=NOW, cross_edges=[], projects=PROJECTS)
    assert out["per_project"]["pb"] == 1 and out["entities"] == 0


async def _new(pool, title: str, *, project: str | None = None, kind: str = "note") -> str:
    edges = [{"to_id": project, "relation": "part_of"}] if project else []
    node = await create_node_with_edges(
        pool, CreateNode(title=title, kind=kind, context="dev"), edges, actor="t")
    return str(node["id"])


async def _version(pool, nid: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT version FROM nodes WHERE id = $1::uuid", nid)


async def test_resolve_events_carries_the_current_status_of_the_target(pool):
    keep = await _new(pool, "Bleibt")
    gone = await _new(pool, "Wird archiviert")
    merged = await _new(pool, "Wird zusammengeführt")
    await archive_node(pool, UUID(gone), await _version(pool, gone), actor="t")
    await merge_nodes(pool, UUID(keep), UUID(merged), actor="t", source="agent")

    async with pool.acquire() as conn:
        events, _projects = await resolve_events(conn)
    created = {e["target_id"]: e["target_status"] for e in events
               if e["event_type"] == "node_created"}
    assert created == {keep: "active", gone: "archived", merged: "merged"}


async def _backdate(pool, nid: str, days: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE nodes SET created_at = now() - make_interval(days => $2), "
            "updated_at = now() - make_interval(days => $2) WHERE id = $1::uuid", nid, days)


def _card(pulse_html: str) -> tuple[int, str]:
    card = pulse_html.split("ctr-created", 1)[1].split("</a>", 1)[0]
    n = int(re.search(r'ctr-n[^>]*>([\d.]+)<', card).group(1).replace(".", ""))
    return n, re.search(r'ctr-sub[^>]*>([^<]*)<', card).group(1)


async def test_puls_card_and_seit_besuch_list_the_same_entities(
        pool, client_factory, seed_user, mint_session, seed_node):
    uid = await seed_user()
    cookies = {COOKIE_NAME: await mint_session(uid)}
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET pulse_seen_prev = now() - interval '2 days', "
            "pulse_seen_last = now() - interval '47 hours' WHERE id = $1::uuid", uid)
    # Projects from earlier, without an event in the window.
    alpha = await seed_node(kind="project", title="Zählprojekt Alpha")
    beta = await seed_node(kind="project", title="Zählprojekt Beta")
    for p in (alpha, beta):
        await _backdate(pool, p, 30)
    active = await _new(pool, "Aktiv neu", project=alpha)
    orphan = await _new(pool, "Aktiv ohne Projekt")
    archived = await _new(pool, "Archiviert neu", project=beta)
    merged = await _new(pool, "Gemergt neu", project=alpha)
    await _new(pool, "Signing-Key Zählprobe", project=alpha, kind="secret")
    await archive_node(pool, UUID(archived), await _version(pool, archived), actor="t")
    await merge_nodes(pool, UUID(active), UUID(merged), actor="t", source="agent")

    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        pulse = await c.get("/pulse")
        seit = await c.get("/entities?seit=besuch")

    n, sub = _card(pulse.text)
    line = re.search(r'class="wx-resultline">(.*?)</p>', seit.text, re.S).group(1)
    listed = re.findall(r'data-nb-for="([^"]+)"', seit.text)
    assert n == 2 and sorted(listed) == sorted([active, orphan])
    assert f"<b>{n} neue Entitäten</b>" in line
    assert "inzwischen archiviert" not in seit.text
    # "in 1 Projekt": Beta hangs only on the archived entity — like the
    # project facet of the list (Alpha 1, plus "Ohne Projekt").
    assert sub == "in 1 Projekt"
    async with pool.acquire() as conn:
        marker = await conn.fetchval(
            "SELECT pulse_seen_prev FROM users WHERE id = $1::uuid", uid)
    res = await search_knowledge(pool, StubEmbedder(), q=None, kind=None, kontext=None, page=0,
                      since=marker)
    assert [p["id"] for p in res["facets"]["projects"]] == [alpha]
    assert res["facets"]["orphans"] == 1 and res["total"] == n
    for page in (pulse.text, seit.text):
        assert "Signing-Key" not in page


def test_a_new_project_node_counts_as_its_own_project():
    """Review a45: the subline counted the project of the feed row — for a
    new project node without a parent none ("ohne Projekt"), while the list
    ``?seit=besuch`` shows and facets it as its own project."""
    events = [_created(1, None, target_status="active", kind="project"),
              _created(2, "pa", target_status="active")]
    out = new_since(events, since=MARKER, now=NOW, cross_edges=[], projects=PROJECTS)
    assert (out["entities"], out["entity_projects"]) == (2, 2)
