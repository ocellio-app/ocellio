"""Pulse v3 a41 (plan B4, spec §5.1 no. 3): project tiles — only projects with
movement, max. 8 in facet order, rest as "+n more"; sparkline from
activity_band per project with a shared scale; badge = visible feed rows
since the marker; "No project" as a muted last tile."""
from __future__ import annotations

import pytest

from datetime import datetime, timedelta, timezone

from ocellio.web.project_sets import build_membership
from ocellio.web.pulse_tiles import (
    MAX_TILES, build_tiles, last_parts, last_short, links_by_project, task_short,
)
from ocellio.web.pulse_data import condense


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin the German date/time formats (task 06b09311)."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


UTC = timezone.utc
NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
MARKER = NOW - timedelta(days=2)


def _ev(pid: str | None, *, hours_ago: float = 1, event_type: str = "node_created",
        actor: str = "a1") -> dict:
    return {"event_type": event_type, "target_id": f"n-{pid}", "title": f"Doc {pid}",
            "kind": "note", "project_id": pid, "project_title": pid,
            "actor": actor, "actor_label": actor, "source": "agent",
            "created_at": NOW - timedelta(hours=hours_ago)}


def _projects(counts: dict[str, int]) -> list[dict]:
    rows = [{"id": pid, "title": f"Projekt {pid}", "count": n, "pj_idx": i % 5}
            for i, (pid, n) in enumerate(counts.items())]
    return sorted(rows, key=lambda p: (-p["count"], p["title"]))


def _build(projects, events, **kw):
    args = {"orphan_count": 0, "per_project": {}, "links": {}, "since": MARKER,
            "now": NOW, "selected": None, "task_counts": {}, "badges": {}}
    args.update(kw)
    return build_tiles(projects, events, **args)


def test_only_moving_projects_max_eight_rest_is_quiet():
    counts = {f"p{i:02d}": 12 - i for i in range(10)}          # 10 with movement
    counts.update({"q1": 0, "q2": 0})                           # 2 ruhig
    events = [_ev(pid) for pid, n in counts.items() for _ in range(n)]
    out = _build(_projects(counts), events)
    assert MAX_TILES == 8
    assert [t["id"] for t in out["tiles"]] == [f"p{i:02d}" for i in range(8)]
    assert out["quiet_n"] == 4                                  # 2 over the cap + 2 quiet
    assert out["orphan"] is None


def test_selected_tile_and_badge_from_per_project():
    events = [_ev("pa"), _ev("pa"), _ev("pb")]
    out = _build(_projects({"pa": 2, "pb": 1}), events, selected="pb",
                 per_project={"pa": 3, "pb": 0})
    by_id = {t["id"]: t for t in out["tiles"]}
    assert by_id["pb"]["is_sel"] and not by_id["pa"]["is_sel"]
    assert by_id["pa"]["new_n"] == 3 and by_id["pb"]["new_n"] == 0


def test_sparkline_shares_one_scale_and_marks_the_last_two_active_days():
    events = [_ev("pa") for _ in range(4)] + [_ev("pb") for _ in range(2)]
    events.append(_ev("pb", hours_ago=24 * 5))
    out = _build(_projects({"pa": 4, "pb": 3}), events)
    by_id = {t["id"]: t for t in out["tiles"]}
    spark_a, spark_b = by_id["pa"]["spark"], by_id["pb"]["spark"]
    assert len(spark_a) == len(spark_b) == 14
    assert spark_a[-1]["h_class"] == "h-100"                     # 4 = Maximum aller Kacheln
    assert spark_b[-1]["h_class"] == "h-50"                      # 2 of 4, not 2 of 2
    assert spark_b[-6]["h_class"] == "h-25"                      # 5 days ago: 1 of 4
    assert spark_a[0]["h_class"] == "h-0"
    # Accent only for the last two days with activity: yesterday was quiet.
    assert [b["recent"] for b in spark_a] == [False] * 13 + [True]


def test_sparkline_quiet_recent_days_stay_idle():
    """Review RC: a quiet project showed two purple 2 px stubs at the end."""
    events = [_ev("pa", hours_ago=24 * 5), _ev("pb", hours_ago=24), _ev("pb")]
    out = _build(_projects({"pa": 1, "pb": 2}), events)
    by_id = {t["id"]: t for t in out["tiles"]}
    assert not any(b["recent"] for b in by_id["pa"]["spark"])
    assert [b["recent"] for b in by_id["pb"]["spark"]][-2:] == [True, True]


def test_orphan_tile_counts_its_own_new_rows():
    events = [_ev("pa"), _ev(None), _ev(None, actor="a2"),
              _ev(None, hours_ago=24 * 4)]                       # before the marker
    out = _build(_projects({"pa": 1}), events, orphan_count=3, selected="ohne")
    orphan = out["orphan"]
    assert orphan is not None and orphan["is_sel"]
    assert orphan["new_n"] == 2                                  # two rows after the marker
    assert len(orphan["spark"]) == 14


def test_tile_texts_tasks_github_and_links():
    events = [_ev("pa", hours_ago=2)]
    out = _build(_projects({"pa": 1}), events,
                 task_counts={"pa": {"blocked": 1, "in_progress": 3, "open": 5}},
                 badges={"pa": None}, links={"pa": {"x", "y"}})
    tile = out["tiles"][0]
    assert tile["last_short"] == "a1 legte 1 Entität an · vor 2 Std"
    # separate: the tile truncates only the text, the "when" stays visible
    assert (tile["last_what"], tile["last_rel"]) == ("a1 legte 1 Entität an", "vor 2 Std")
    assert tile["task_short"] == "1 blockiert · 3 in Arbeit"
    assert [s["state"] for s in tile["task_segbar"]] == ["blocked", "in_progress", "open"]
    assert tile["gh_text"] == "kein Repo"
    assert tile["links_n"] == 2


def test_task_short_empty_and_badge_text():
    assert task_short({}) == "keine Tasks"
    assert task_short({"done": 2}) == "2 erledigt"
    out = _build(_projects({"pa": 1}), [_ev("pa")],
                 badges={"pa": {"text": "GitHub ✓", "href": None, "external": False}})
    assert out["tiles"][0]["gh_text"] == "GitHub ✓"
    assert out["tiles"][0]["task_segbar"] == []


def test_last_short_uses_plural_verb():
    second = {**_ev("pa", hours_ago=0.6), "target_id": "n-pa-2"}   # two entities
    group = condense([_ev("pa", hours_ago=0.5), second])[0]
    assert last_short(group, NOW) == "a1 legte 2 Entitäten an · vor 30 Min"


def test_last_parts_follow_berlin_calendar_days_not_24h_blocks():
    """Review RC: "vor 1 Tg" (24 h blocks) stood next to "gestern"/"TT.MM." of the
    other pages. NOW = 14:00 Berlin; 30 h back is yesterday 08:00."""
    yesterday = condense([_ev("pa", hours_ago=30)])[0]
    older = condense([_ev("pa", hours_ago=24 * 3)])[0]
    assert last_parts(yesterday, NOW) == ("a1 legte 1 Entität an", "gestern")
    assert last_parts(older, NOW)[1] == "26.09."


def _membership():
    """P1 with sub-project S, plus P2; one member each n1 (P1), ns (S), n2 (P2)."""
    t = NOW
    projects = {"P1": {"title": "P1", "updated_at": t}, "S": {"title": "S", "updated_at": t},
                "P2": {"title": "P2", "updated_at": t}}
    visible = {k: {} for k in ("P1", "S", "P2", "n1", "ns", "n2")}
    part_of = [{"src_id": "S", "dst_id": "P1"}, {"src_id": "n1", "dst_id": "P1"},
               {"src_id": "ns", "dst_id": "S"}, {"src_id": "n2", "dst_id": "P2"}]
    return build_membership(visible, projects, part_of)


def test_links_count_other_projects_per_project_with_subprojects():
    proj_of = _membership()
    cross = [{"src": {"id": "ns", "project_id": "S"}, "dst": {"id": "n2", "project_id": "P2"}},
             {"src": {"id": "n1", "project_id": "P1"}, "dst": {"id": "n2", "project_id": "P2"}}]
    links = links_by_project(cross, proj_of)
    assert links["P2"] == {"S", "P1"}
    assert links["P1"] == {"P2"}                    # ns counts one level towards P1
    assert links["S"] == {"P2"}
