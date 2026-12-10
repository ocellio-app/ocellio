"""Tile badge "+N new" (owner decision 2026-09-30): N counts the visible feed rows
since the marker — the condensed groups from ``condense`` —, not the raw
events. A push with 30 commits is one row, so +1."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ocellio.web.new_since import new_since
from ocellio.web.pulse_data import condense, filter_events

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)
MARKER = NOW - timedelta(days=2)
PROJECTS = {"pa": "Alpha", "pb": "Beta", "pq": "Ruhig"}


def _ev(event_type: str, *, hours_ago: float, project: str | None,
        actor: str = "a1", **extra) -> dict:
    return {"event_type": event_type, "project_id": project,
            "project_title": PROJECTS.get(project) if project else None,
            "actor": actor, "source": "agent",
            "created_at": NOW - timedelta(hours=hours_ago), **extra}


EVENTS = [
    *[_ev("node_updated", hours_ago=1 + i / 10, project="pa") for i in range(20)],
    *[_ev("push_received", hours_ago=2, project="pb", target_id="push-1",
          branch="main", source="github") for _ in range(30)],
    _ev("node_created", hours_ago=3, project="pb", actor="a2"),
    _ev("node_created", hours_ago=4, project=None),
    _ev("node_updated", hours_ago=24 * 3, project="pa"),           # before the marker
]


def _badges() -> dict[str, int]:
    return new_since(EVENTS, since=MARKER, now=NOW, cross_edges=[],
                     projects=PROJECTS)["per_project"]


def test_badge_counts_feed_rows_not_raw_events():
    assert _badges() == {"pa": 1, "pb": 2, "pq": 0}


def test_badge_matches_the_condensed_project_feed():
    fresh = [e for e in EVENTS if e["created_at"] > MARKER]
    for pid, n in _badges().items():
        assert n == len(condense(filter_events(fresh, project_id=pid)))
