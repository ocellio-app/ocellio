"""Puls v3 a41: day boundaries per Europe/Berlin (ADR N7) in the feed condensation
and in the 14-day counters of the sparklines; push items carry the number of
resolved references (expander "Branch · Refs: n", spec §5.1)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from ocellio.web.pulse_data import activity_band, condense, push_events

UTC = timezone.utc
NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
_PID = "0199b0a0-0000-7000-8000-000000000001"


def _ev(at: datetime, *, event_type: str = "node_created") -> dict:
    return {"event_type": event_type, "target_id": "n1", "title": "T", "kind": "note",
            "project_id": _PID, "project_title": "P", "actor": "a1",
            "actor_label": "a1", "source": "agent", "created_at": at}


def test_condense_groups_by_berlin_day():
    # 22:30 UTC on 28.09. = 00:30 on 29.09. in Berlin: same day as 10:00 UTC.
    late = _ev(datetime(2026, 9, 28, 22, 30, tzinfo=UTC))
    noon = _ev(datetime(2026, 9, 29, 10, 0, tzinfo=UTC))
    groups = condense([noon, late])
    assert len(groups) == 1
    assert groups[0]["day"] == date(2026, 9, 29) and groups[0]["count"] == 2


def test_activity_band_buckets_berlin_days():
    band = activity_band([_ev(datetime(2026, 9, 28, 22, 30, tzinfo=UTC)),
                          _ev(datetime(2026, 9, 28, 21, 30, tzinfo=UTC))], now=NOW)
    assert band[-1]["date"] == date(2026, 9, 29) and band[-1]["total"] == 1
    assert band[-2]["date"] == date(2026, 9, 28) and band[-2]["total"] == 1
    assert len(band) == 14


def test_activity_band_today_follows_berlin_after_midnight():
    # 23:30 UTC is already the next day in Berlin: "today" moves along.
    late_now = datetime(2026, 9, 29, 23, 30, tzinfo=UTC)
    band = activity_band([_ev(late_now - timedelta(minutes=5))], now=late_now)
    assert band[-1]["date"] == date(2026, 9, 30) and band[-1]["total"] == 1


def test_push_items_count_resolved_refs():
    row = {"id": 7, "project_id": _PID, "branch": "main", "received_at": NOW,
           "commits": [{"title": "feat: a", "url": "u", "refs": ["aa", "bb", "cc"],
                        "skipped_refs": ["cc"]},
                       {"title": "fix: b", "url": "u2", "refs": []}]}
    items = push_events([row], {_PID: "P"})
    assert [i["refs_n"] for i in items] == [0, 2]
