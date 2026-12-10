"""Review a41 (visual): the time label of a feed row matches its
day separator. Under "Today" relative ("3 h ago"), under "Yesterday" and under
DD.MM. the time HH:MM (Berlin) — before, "1 d ago" stood under "Yesterday" and under
"27.09." alike, because ``_relative`` rounds down 24 h blocks
while the separators count calendar days."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ocellio.web.pulse_feed_view import decorate
from ocellio.web.pulse_data import condense

UTC = timezone.utc
NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)          # 14:00 in Berlin


def _ev(at: datetime, actor: str) -> dict:
    return {"event_type": "node_created", "target_id": "n1", "title": "Doc",
            "kind": "note", "project_id": "P1", "project_title": "P1", "actor": actor,
            "actor_label": actor, "source": "agent", "created_at": at}


@pytest.mark.german_ui
def test_time_matches_the_day_separator():
    groups = condense([
        _ev(datetime(2026, 9, 29, 9, 0, tzinfo=UTC), "heute"),        # 11:00 Berlin
        _ev(datetime(2026, 9, 28, 20, 10, tzinfo=UTC), "gestern"),    # 22:10 Berlin
        _ev(datetime(2026, 9, 27, 13, 5, tzinfo=UTC), "vorgestern"),  # 15:05 Berlin
        _ev(datetime(2026, 9, 28, 22, 30, tzinfo=UTC), "mitternacht"),  # 00:30 heute
    ])
    decorate(groups, since=None, now=NOW)
    rel = {g["actor"]: g["rel"] for g in groups}
    assert rel == {"heute": "vor 3 Std", "gestern": "22:10", "vorgestern": "15:05",
                   "mitternacht": "vor 13 Std"}
