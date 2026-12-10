"""Puls v3 a41: day separators and marker time come from web/timefmt (ADR N7) —
"Heute"/"Gestern" by Berlin calendar day, otherwise DD.MM. or DD.MM.YYYY;
the marker as "heute 18:40" / "gestern 18:40" / "19.09. 18:40"."""
from __future__ import annotations

import pytest

from datetime import date, datetime, timezone

from ocellio.web import timefmt


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin the German formats (task 06b09311); English has its own tests."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


UTC = timezone.utc
NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)          # 14:00 in Berlin
TODAY = date(2026, 9, 29)


def test_day_label_today_yesterday_and_date():
    assert timefmt.day_label(TODAY, today=TODAY) == "Heute"
    assert timefmt.day_label(date(2026, 9, 28), today=TODAY) == "Gestern"
    assert timefmt.day_label(date(2026, 9, 19), today=TODAY) == "19.09."
    assert timefmt.day_label(date(2025, 12, 31), today=date(2026, 1, 2)) == "31.12.2025"


def test_when_label_uses_berlin_day_and_clock():
    assert timefmt.fmt_when(datetime(2026, 9, 29, 9, 5, tzinfo=UTC), now=NOW) == "heute 11:05"
    assert (timefmt.fmt_when(datetime(2026, 9, 28, 16, 40, tzinfo=UTC), now=NOW)
            == "gestern 18:40")
    assert timefmt.fmt_when(datetime(2026, 9, 19, 7, 0, tzinfo=UTC), now=NOW) == "19.09. 09:00"


def test_when_label_day_boundary_is_berlin_not_utc():
    # 22:30 UTC on 28.09. is already 29.09. (00:30) in Berlin → "heute".
    assert (timefmt.fmt_when(datetime(2026, 9, 28, 22, 30, tzinfo=UTC), now=NOW)
            == "heute 00:30")
