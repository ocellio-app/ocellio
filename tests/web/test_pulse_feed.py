"""Pulse v3 a41 (plan B10, spec §5.1 no. 4): single-project feed — by default only
days since marker + 2 days (rest behind "?alle=1"), day separators per Berlin,
expander with at most 3 entries and new dot after the marker. Cross neighbours
are decided by the ego mode of /api/graph (test_api_graph_ego_cross.py)."""
from __future__ import annotations

import pytest

from datetime import datetime, timedelta, timezone

from ocellio.web.pulse_feed_view import (
    decorate, day_sections, panel_items, split_visible,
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
MARKER = datetime(2026, 9, 27, 15, 0, tzinfo=UTC)


def _ev(at: datetime, *, target: str = "n1", title: str = "Doc", actor: str = "a1",
        event_type: str = "node_created", **extra) -> dict:
    return {"event_type": event_type, "target_id": target, "title": title,
            "kind": "note", "project_id": "P1", "project_title": "P1", "actor": actor,
            "actor_label": actor, "source": "agent", "created_at": at, **extra}


def _groups():
    return condense([
        _ev(NOW - timedelta(hours=1)),                               # today
        _ev(datetime(2026, 9, 28, 9, 0, tzinfo=UTC), actor="a2"),    # yesterday
        _ev(datetime(2026, 9, 25, 9, 0, tzinfo=UTC), actor="a3"),    # marker − 2 days
        _ev(datetime(2026, 9, 24, 9, 0, tzinfo=UTC), actor="a4"),    # before → hidden
    ])


def test_default_shows_days_since_marker_plus_two():
    shown, hidden = split_visible(_groups(), since=MARKER, show_all=False)
    assert [g["actor"] for g in shown] == ["a1", "a2", "a3"]
    assert hidden == 1


def test_all_param_and_missing_marker_show_everything():
    assert split_visible(_groups(), since=MARKER, show_all=True)[1] == 0
    shown, hidden = split_visible(_groups(), since=None, show_all=False)
    assert len(shown) == 4 and hidden == 0


def test_day_sections_label_today_yesterday_and_date():
    sections = day_sections(_groups(), now=NOW)
    assert [s["label"] for s in sections] == ["Heute", "Gestern", "25.09.", "24.09."]
    assert all(len(s["groups"]) == 1 for s in sections)


def test_decorate_marks_new_rows_and_first_title():
    groups = condense([_ev(NOW - timedelta(hours=1), target="a", title="Erstes"),
                       _ev(NOW - timedelta(hours=2), target="b", title="Zweites"),
                       _ev(datetime(2026, 9, 26, 9, 0, tzinfo=UTC), actor="alt")])
    decorate(groups, since=MARKER, now=NOW)
    new, old = groups
    assert new["is_new"] and not old["is_new"]
    assert new["first_title"] == "Erstes" and new["more_n"] == 1
    assert new["rel"] == "vor 1 Std"
    decorate(groups, since=None, now=NOW)                  # no marker: whole window is new
    assert all(g["is_new"] for g in groups)


def test_panel_items_are_distinct_capped_at_three():
    group = condense([_ev(NOW - timedelta(minutes=m), target=t, title=t.upper(),
                          event_type="node_updated")
                      for m, t in ((1, "a"), (2, "a"), (3, "b"), (4, "c"), (5, "d"),
                                   (6, "e"))])[0]
    items, extra = panel_items(group)
    assert [i["id"] for i in items] == ["a", "b", "c"]
    assert extra == 2                                     # 5 entities, 3 of them shown


def test_panel_rest_counts_entities_like_the_row():
    """Review a43 (q9): row and expander count the same unit. Previously
    the expander said "+4 weitere" for A,B,C,D,D,D,E — remaining events —,
    although only D and E are missing; the row said "5 Entitäten · 7 Änderungen"."""
    def group(targets):
        return condense([_ev(NOW - timedelta(minutes=m), target=t, title=t.upper(),
                             event_type="node_updated")
                         for m, t in enumerate(targets, start=1)])[0]
    items, extra = panel_items(group("abcddde"))
    assert [i["id"] for i in items] == ["a", "b", "c"] and extra == 2
    # condense keeps the newest event per entity: ten times A no longer fill
    # the cap of 8, B is in the expander (previously only A and "+4").
    items, extra = panel_items(group("a" * 10 + "bb"))
    assert [i["id"] for i in items] == ["a", "b"] and extra == 0
    _items, extra = panel_items(group("abcdefghij" * 2))      # beyond the cap of 8
    assert extra == 7


def test_condense_holds_distinct_entities_for_entity_groups():
    """Review a43 on q9: entity groups keep the newest event per entity.
    With A×4, B×4, C, D, A and B previously filled the cap of 8, and the type filter
    behind "+2 weitere" again showed only A and B — C and D were never reached."""
    g = condense([_ev(NOW - timedelta(minutes=m), target=t, title=t.upper(),
                      event_type="node_updated")
                  for m, t in enumerate("aaaabbbbcd", start=1)])[0]
    assert [e["target_id"] for e in g["items"]] == ["a", "b", "c", "d"]
    assert (g["count"], g["distinct"]) == (10, 4)
    items, extra = panel_items(g, limit=8)                    # the type filter
    assert [i["id"] for i in items] == ["a", "b", "c", "d"] and extra == 0


def test_panel_items_for_pushes_link_out_without_neighbours():
    pushes = [_ev(NOW, target="7", title=f"feat: {i}", event_type="push_received",
                  kind="commit", url=f"https://gh/c/{i}", branch="main", refs_n=i)
              for i in range(2)]
    items, extra = panel_items(condense(pushes)[0])
    assert extra == 0
    assert [i["title"] for i in items] == ["feat: 0", "feat: 1"]
    assert all(i["is_push"] and i["url"].startswith("https://gh/c/") for i in items)
    assert items[1]["refs_n"] == 1 and items[0]["branch"] == "main"
