"""Time travel of the graph (spec §5.6, a47): 14 day stages, 0 = 13 days ago …
13 = now. Stage k ends with the Berlin calendar day (summer and
winter time), the label follows the date rule from timefmt, "zuletzt
hier" sits on the stage of the marker day (pos-N in steps of 5)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ocellio.web.graph_timeline import STAGES, timeline


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin the German date/time formats (task 06b09311)."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


NOW = datetime(2026, 9, 29, 14, 30, tzinfo=timezone.utc)      # 16:30 in Berlin


def test_fourteen_stages_end_with_the_berlin_day_and_now():
    t = timeline(NOW, since=None)
    stages = t["stages"]
    assert STAGES == 14 and len(stages) == 14
    assert stages[13] == {"at": "2026-09-29T14:30:00+00:00", "label": "jetzt"}
    # gestern endet um Mitternacht Berliner Zeit (22:00 UTC, Sommerzeit)
    assert stages[12] == {"at": "2026-09-28T22:00:00+00:00", "label": "28.09."}
    assert stages[0] == {"at": "2026-09-16T22:00:00+00:00", "label": "16.09."}
    assert [s["at"] for s in stages] == sorted(s["at"] for s in stages)
    assert t["first_label"] == "16.09." and t["last_label"] == "heute"


def test_stage_ends_follow_the_switch_to_winter_time():
    t = timeline(datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc), since=None)
    by_label = {s["label"]: s["at"] for s in t["stages"]}
    assert by_label["24.10."] == "2026-10-24T22:00:00+00:00"   # 25.10. 00:00 MESZ
    assert by_label["25.10."] == "2026-10-25T23:00:00+00:00"   # 26.10. 00:00 MEZ


def test_labels_of_last_year_carry_the_year():
    t = timeline(datetime(2027, 1, 5, 9, 0, tzinfo=timezone.utc), since=None)
    assert t["first_label"] == "23.12.2026"
    assert t["stages"][12]["label"] == "04.01."


@pytest.mark.parametrize(("since", "stage", "pos"), [
    (datetime(2026, 9, 27, 10, 0, tzinfo=timezone.utc), 11, 85),
    (datetime(2026, 9, 29, 9, 0, tzinfo=timezone.utc), 13, 100),
    # 16.09. 23:30 Berlin is already 17.09. → stage 1
    (datetime(2026, 9, 16, 22, 30, tzinfo=timezone.utc), 1, 10),
    (datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc), 0, 0),
])
def test_marker_sits_on_the_stage_of_its_berlin_day(since, stage, pos):
    t = timeline(NOW, since=since)
    assert (t["marker_stage"], t["marker_pos"]) == (stage, pos)


def test_no_marker_or_one_before_the_window_has_no_marker_stage():
    assert timeline(NOW, since=None)["marker_stage"] is None
    old = timeline(NOW, since=datetime(2026, 9, 10, tzinfo=timezone.utc))
    assert (old["marker_stage"], old["marker_pos"]) == (None, None)
