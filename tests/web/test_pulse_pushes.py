"""GitHub App (task 7): push rows in the Puls — item shape, mixing into
resolve_events, condensing per day/project, facets/filters, hiding the
commit node events, daily summary, labels, page rendering (external link +
branch chip). Spec 2026-09-09 §6.5 / §9 „Puls"."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest
from uuid_extensions import uuid7

from ocellio.ingest.adapters.github import PushMeta
from ocellio.integrations import github_app
from ocellio.web.pulse_data import (
    ACTOR_LABEL,
    BAND_CHANNELS,
    SOURCE_LABEL,
    TYPE_GROUP,
    activity_band,
    condense,
    feed_facets,
    filter_events,
    pulse_feed,
    push_events,
    resolve_events,
    source_label,
    verb_text,
)

_T = datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc)
_PID = "0199b0a0-0000-7000-8000-000000000001"
_PID2 = "0199b0a0-0000-7000-8000-000000000002"
_COMPARE = "https://github.com/acme-org/ocellio/compare/aaa...bbb"


def _commit(n: int, title: str | None = None, *,
            skipped: list[str] | None = None) -> dict:
    """Commit dict as in github_pushes.commits (spec §5); ``skipped_refs`` carries
    the tokens that task 5 could not resolve for THIS project."""
    sha = f"{n:040x}"
    return {"sha": sha, "short_sha": sha[:12], "title": title or f"feat: commit {n}",
            "url": f"https://github.com/acme-org/ocellio/commit/{sha}",
            "author": "owner", "at": "2026-09-10T09:59:00Z", "refs": [],
            "skipped_refs": list(skipped or [])}


def _row(commits: list[dict], *, push_id: int = 7, project_id=_PID,
         branch: str = "main", received_at: datetime = _T) -> dict:
    """Row as delivered by github_app.recent_pushes (commits already a list)."""
    return {"id": push_id, "delivery_id": f"d-{push_id}", "project_id": project_id,
            "repo": "acme-org/ocellio", "ref": f"refs/heads/{branch}", "branch": branch,
            "is_default_branch": branch == "main", "before_sha": "a" * 40,
            "after_sha": "b" * 40, "compare_url": _COMPARE, "pusher": "owner",
            "forced": False, "commit_count": len(commits), "commits": commits,
            "received_at": received_at}


def _meta(branch: str = "main") -> PushMeta:
    return PushMeta(repo="acme-org/ocellio", ref=f"refs/heads/{branch}", branch=branch,
                    is_default_branch=branch == "main", before="a" * 40, after="b" * 40,
                    compare=_COMPARE, forced=False, deleted=False, pusher="owner",
                    installation_id=42)


def _node_ev(minutes_ago: int, *, event_type: str = "node_created",
             actor: str = "laptop-agent", project_id=_PID, title: str = "ADR X") -> dict:
    return {"event_type": event_type, "target_id": "n1", "title": title,
            "kind": "decision", "project_id": project_id, "project_title": "ocellio",
            "actor": actor, "actor_label": actor, "source": "agent",
            "created_at": _T - timedelta(minutes=minutes_ago)}


# ---- Labels / contract -------------------------------------------------------

@pytest.mark.german_ui
def test_labels_contract():
    assert TYPE_GROUP["push_received"] == "pushed"
    assert verb_text("pushed", 1) == "pushte 1 Commit"
    assert verb_text("pushed", 3) == "pushte 3 Commits"
    assert SOURCE_LABEL == {"agent": "MCP", "mcp": "MCP", "curator": "Curator",
                            "webhook": "Webhook", "import": "Webhook", "github": "GitHub"}
    assert source_label("curator") == "Kurator"
    assert ACTOR_LABEL == {"github": "GitHub", "curator": "Curator"}
    assert source_label("github") == "GitHub"
    assert source_label("import") == "Webhook"


# ---- push_events -------------------------------------------------------------

def test_push_events_item_form_newest_commit_first():
    items = push_events([_row([_commit(1), _commit(2)])], {_PID: "ocellio"})
    assert [i["title"] for i in items] == ["feat: commit 2", "feat: commit 1"]
    assert items[0] == {
        "event_type": "push_received", "target_id": "7", "title": "feat: commit 2",
        "kind": "commit", "project_id": _PID, "project_title": "ocellio",
        "actor": "github", "actor_label": "GitHub", "source": "github",
        "created_at": _T,
        "url": f"https://github.com/acme-org/ocellio/commit/{2:040x}",
        "branch": "main", "refs_n": 0}


def test_push_events_drops_rows_without_active_project_and_accepts_uuid_ids():
    assert push_events([_row([_commit(1)], project_id=None)], {_PID: "ocellio"}) == []
    assert push_events([_row([_commit(1)], project_id=_PID2)], {_PID: "ocellio"}) == []
    items = push_events([_row([_commit(1)], project_id=UUID(_PID))], {_PID: "ocellio"})
    assert len(items) == 1 and items[0]["project_id"] == _PID


@pytest.mark.german_ui
def test_push_events_titles_flag_unresolved_refs_singular_and_plural():
    """Ruling K15 / spec §6.3 no. 5: unresolvable reference tokens must become
    visible in the push row — otherwise an agent never notices its typo
    in the trailer. Fully resolved commits stay untouched."""
    items = push_events([_row([_commit(1, skipped=["deadbeef"]),
                               _commit(2, skipped=["aa11aa11", "bb22bb22"]),
                               _commit(3)])], {_PID: "ocellio"})
    assert [i["title"] for i in items] == [
        "feat: commit 3",
        "feat: commit 2 · 2 Referenzen nicht gefunden",
        "feat: commit 1 · 1 Referenz nicht gefunden"]
    assert "nicht gefunden" not in items[0]["title"]


# ---- Condensing / filter / summary (unit) -----------------------------------

def test_condense_one_group_per_day_and_project_for_pushes():
    rows = [_row([_commit(1), _commit(2)], push_id=1),
            _row([_commit(3)], push_id=2, received_at=_T - timedelta(hours=1)),
            _row([_commit(4)], push_id=3, project_id=_PID2),
            _row([_commit(5)], push_id=4, received_at=_T - timedelta(days=1))]
    evs = push_events(rows, {_PID: "ocellio", _PID2: "moshi"})
    evs.sort(key=lambda e: e["created_at"], reverse=True)
    out = condense(evs)
    assert len(out) == 3                       # today/ocellio, today/moshi, yesterday/ocellio
    today = next(g for g in out if g["project_id"] == _PID and g["day"] == _T.date())
    assert (today["type_group"], today["actor"]) == ("pushed", "github")
    assert today["actor_label"] == "GitHub"
    assert today["count"] == 3 and len(today["items"]) == 3
    assert (today["source"], today["source_label"]) == ("github", "GitHub")
    assert today["items"][0]["branch"] == "main" and today["items"][0]["url"]


def test_filter_events_type_group_pushed_and_actor_github():
    evs = push_events([_row([_commit(1)])], {_PID: "ocellio"}) + [_node_ev(1)]
    only = filter_events(evs, type_group="pushed")
    assert [e["event_type"] for e in only] == ["push_received"]
    assert filter_events(evs, actor="github") == only
    assert all(e["event_type"] != "push_received"
               for e in filter_events(evs, type_group="created"))


def test_pushed_counts_as_other_channel_in_band():
    band = activity_band([{"event_type": "push_received", "created_at": _T}], now=_T)
    assert band[-1]["counts"]["other"] == 1 and band[-1]["total"] == 1
    assert BAND_CHANNELS == ("created", "linked", "updated", "other")   # no new channel


# ---- resolve_events (DB) -----------------------------------------------------

@pytest.mark.asyncio
async def test_resolve_events_mixes_assigned_pushes_and_hides_unassigned(pool, seed_node):
    proj = await seed_node(kind="project", title="ocellio")
    async with pool.acquire() as conn:
        assert await github_app.record_push(
            conn, delivery_id="d-1", project_id=proj, meta=_meta(),
            commits=[_commit(1), _commit(2)]) is True
        assert await github_app.record_push(
            conn, delivery_id="d-2", project_id=None, meta=_meta("feat/x"),
            commits=[_commit(9, "chore: unassigned")]) is True
        events, projects = await resolve_events(conn)
    pushed = [e for e in events if e["event_type"] == "push_received"]
    assert [e["title"] for e in pushed] == ["feat: commit 2", "feat: commit 1"]
    e = pushed[0]
    assert (e["project_id"], e["project_title"]) == (proj, "ocellio")
    assert (e["actor"], e["actor_label"], e["source"]) == ("github", "GitHub", "github")
    assert e["kind"] == "commit" and e["branch"] == "main"
    assert e["url"] == f"https://github.com/acme-org/ocellio/commit/{2:040x}"
    assert e["created_at"].tzinfo is not None
    assert proj in projects
    assert all("unassigned" not in x["title"] for x in events)   # project_id NULL → never


@pytest.mark.asyncio
async def test_pulse_feed_condenses_pushes_per_day_and_project_and_facets(pool, seed_node):
    a = await seed_node(kind="project", title="ocellio")
    b = await seed_node(kind="project", title="moshi")
    async with pool.acquire() as conn:
        await github_app.record_push(conn, delivery_id="d-1", project_id=a, meta=_meta(),
                                     commits=[_commit(1), _commit(2)])
        await github_app.record_push(conn, delivery_id="d-2", project_id=a, meta=_meta(),
                                     commits=[_commit(3)])
        await github_app.record_push(conn, delivery_id="d-3", project_id=b, meta=_meta(),
                                     commits=[_commit(4)])
        groups = await pulse_feed(conn)
        only_a = await pulse_feed(conn, project_id=a, type_group="pushed")
        facets = await feed_facets(conn)
    pushed = [g for g in groups if g["type_group"] == "pushed"]
    assert {(g["project_title"], g["count"]) for g in pushed} == {("ocellio", 3), ("moshi", 1)}
    ga = next(g for g in pushed if g["project_id"] == a)
    assert ga["actor_label"] == "GitHub" and ga["source_label"] == "GitHub"
    assert len(ga["items"]) == 3 and ga["pj_idx"] is not None
    assert len(only_a) == 1 and only_a[0]["count"] == 3
    assert {"value": "github", "label": "GitHub"} in facets["actors"]
    assert next(p for p in facets["projects"] if p["id"] == a)["count"] == 3


@pytest.mark.asyncio
async def test_commit_node_events_are_hidden_from_feed(pool, seed_node, seed_edge, seed_event):
    """Node AND edge events of commit nodes stay out of the feed (the push
    row stands in for them); other events stay; actor 'curator' → 'Curator'."""
    proj = await seed_node(kind="project", title="ocellio")
    target = await seed_node(kind="task", title="Task Z")
    await seed_edge(target, proj, label="part_of")
    commit = await seed_node(kind="commit", title="feat: versteckt (Refs)")
    await seed_edge(commit, proj, label="part_of")
    await seed_event(commit, event_type="node_created", actor="github", source="github")
    await seed_event(target, event_type="node_updated", actor="curator", source="curator")
    eid = str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source)
               VALUES ($1::uuid,'edge_created','edge',$1::uuid,
                       jsonb_build_object('src_id',$2::text,'dst_id',$3::text,
                                          'label','implements'),
                       'dev','github','github')""", eid, commit, target)
        events, _ = await resolve_events(conn)
    titles = [e["title"] for e in events]
    assert not any("versteckt" in t for t in titles)          # node AND edge event gone
    assert "Task Z" in titles                                  # other events stay
    upd = next(e for e in events if e["event_type"] == "node_updated")
    assert upd["actor_label"] == "Curator"                     # ACTOR_LABEL before user_names


@pytest.mark.asyncio
async def test_commit_nodes_follow_their_push_line(
        pool, seed_node, seed_edge, seed_event):
    """Review round 1: the filter hides commit nodes UNCONDITIONALLY — every
    push writes a push row that stands in for its commits in the feed (spec §8).
    If the push belongs to NO project, its push row drops out of the Puls
    (``recent_pushes`` filters ``project_id IS NOT NULL``) and its commits
    stay silent — accepted deliberately, pinned down by this test:
    such commits appear on the admin page („Nicht zugeordnet") and in
    /audit, never in the Puls."""
    proj = await seed_node(kind="project", title="ocellio")
    linked = await seed_node(kind="commit", title="feat: alt zugeordnet")
    await seed_edge(linked, proj, label="part_of")
    await seed_event(linked, event_type="node_created",
                     actor="webhook:github:demo", source="github")
    orphan = await seed_node(kind="commit", title="feat: alt ohne Projekt")
    await seed_event(orphan, event_type="node_created",
                     actor="webhook:github:demo", source="github")
    async with pool.acquire() as conn:
        assert await github_app.record_push(
            conn, delivery_id="legacy:1", project_id=proj, meta=_meta(),
            commits=[_commit(1, "feat: alt zugeordnet")]) is True
        assert await github_app.record_push(
            conn, delivery_id="legacy:2", project_id=None, meta=_meta("feat/alt"),
            commits=[_commit(2, "feat: alt ohne Projekt")]) is True
        events, _ = await resolve_events(conn)
    assert [e["event_type"] for e in events] == ["push_received"]   # no node event
    assert [e["title"] for e in events] == ["feat: alt zugeordnet"]
    assert events[0]["source"] == "github" and events[0]["project_id"] == proj


# ---- Pages: /pulse + /projects/{id} ------------------------------------------

@pytest.mark.asyncio
async def test_pulse_and_projekt_pages_render_external_commit_links_and_branch_chip(
        client_factory, seed_user, mint_session, seed_node, pool):
    """Puls v3 (a41): the push row expands to commits with an external link and
    „Branch · Refs: n", without a node link and without neighbours (spec §5.1). The
    compact project history (a43, spec §5.4) links the push row externally
    to its newest commit, without a daily summary."""
    uid = await seed_user()
    sid = await mint_session(uid)
    proj = await seed_node(kind="project", title="ocellio")
    async with pool.acquire() as conn:
        await github_app.record_push(
            conn, delivery_id="d-1", project_id=proj, meta=_meta("feat/puls"),
            commits=[_commit(1, "feat: Puls-Push-A"), _commit(2, "fix: Puls-Push-B")])
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
        rp = await c.get(f"/projects/{proj}")
    assert r.status_code == 200
    assert "GitHub" in re.findall(r"<b>(.*?)</b>", r.text)             # actor label
    assert "pushte 2 Commits" in r.text
    assert 'class="ev-ico ev-pushed" aria-hidden="true">⇡</span>' in r.text
    assert re.search(
        r'<a href="https://github\.com/acme-org/ocellio/commit/[0-9a-f]{40}" '
        r'target="_blank" rel="noopener noreferrer">fix: Puls-Push-B</a></span>\s*'
        r'<span class="fx-edges">feat/puls · Refs: 0</span>', r.text)
    assert re.search(r'href="/entities/\d', r.text) is None             # no node link
    assert "data-nb-for" not in r.text                                   # no neighbours
    assert "Quelle: GitHub" in r.text                                    # source label
    assert "style=" not in r.text                                        # CSP
    # Project history: compact v3 row, external to the newest commit.
    assert rp.status_code == 200
    feed = rp.text.split('id="pd-feed-h"', 1)[1].split("</section>", 1)[0]
    assert re.search(
        r'<a class="fc-row pjb-\d" href="https://github\.com/acme-org/ocellio/commit/'
        r'[0-9a-f]{40}" target="_blank" rel="noopener noreferrer">', feed)
    assert "pushte 2 Commits" in feed and 'class="fc-first">fix: Puls-Push-B<' in feed
    assert "Commits gepusht" not in rp.text and "chip-branch" not in rp.text


@pytest.mark.asyncio
async def test_condensed_push_group_keeps_generic_remainder_line(
        client_factory, seed_user, mint_session, seed_node, pool):
    """Ruling K22 (spec §10, open point 3): the remainder row of a condensed
    push group stays generic („+N weitere") — a group can bundle several
    pushes of ONE day, a single compare link would be misleading.
    Puls v3: the expander shows at most three commits, „+N weitere"
    leads to the type filter; there all captured ones (eight) appear, the rest remains
    as text without a link to the same page (review a41)."""
    uid = await seed_user()
    sid = await mint_session(uid)
    proj = await seed_node(kind="project", title="ocellio")
    async with pool.acquire() as conn:
        await github_app.record_push(
            conn, delivery_id="d-1", project_id=proj, meta=_meta(),
            commits=[_commit(n) for n in range(1, 13)])
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
        typed = await c.get("/pulse?typ=pushed")
    assert r.status_code == 200
    assert "pushte 12 Commits" in r.text
    panel = r.text.split('<div class="fx-panel">', 1)[1].split("</details>", 1)[0]
    assert panel.count('rel="noopener noreferrer"') == 3      # three commit entries
    assert ">+9 weitere</a>" in panel                         # generic remainder row
    assert f'href="/pulse?projekt={proj}&amp;typ=pushed#verlauf">+9 weitere' in panel
    panel = typed.text.split('<div class="fx-panel">', 1)[1].split("</details>", 1)[0]
    assert panel.count('rel="noopener noreferrer"') == 8      # all captured ones
    assert '<span class="fx-more-txt">+4 weitere</span>' in panel
    assert _COMPARE not in r.text                             # no compare link


@pytest.mark.asyncio
async def test_pulse_typ_pushed_chip_is_active_and_filters(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event, pool):
    """Type filter „Pushes" (spec §6.5; Puls v3: dropdown instead of chip row):
    entry present + active, filter takes effect in the project's feed."""
    uid = await seed_user()
    sid = await mint_session(uid)
    proj = await seed_node(kind="project", title="ocellio")
    other = await seed_node(kind="concept", title="AngelegtesDing")
    await seed_edge(other, proj, label="part_of")
    await seed_event(other, event_type="node_created", actor="a1")
    async with pool.acquire() as conn:
        await github_app.record_push(conn, delivery_id="d-1", project_id=proj, meta=_meta(),
                                     commits=[_commit(1, "feat: nur Push")])
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse?typ=pushed")
    assert r.status_code == 200
    assert re.search(r'class="pv-dd-item is-active" href="/pulse\?projekt=[^"]*'
                     r'typ=pushed#verlauf">Pushes<', r.text)
    assert "Typ: Pushes" in r.text                   # pill names the active type
    assert "feat: nur Push" in r.text                # pushed stays
    assert "AngelegtesDing" not in r.text            # created filtered out


# ---- CSS (tied to ASSET_V, see test_asset_version.py) ---------------------

def test_push_icon_rule_lives_in_puls_css():
    """Since a43 the Puls and project history draw the push icon with .ev-pushed
    (pulse.css, token --ev-pushed-soft); the v2 rules (.feed-ico.pushed,
    branch chip) were dropped with _feed.html."""
    static = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"
    assert ".ev-pushed { background: var(--ev-pushed-soft); }" in (
        static / "pulse.css").read_text()
    components = (static / "components.css").read_text()
    assert ".feed-ico" not in components and "chip-branch" not in components
