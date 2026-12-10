"""English date/time formats (task 06b09311): unambiguous day-month dates and
English words. German keeps its formats (test_timefmt*.py pin them)."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from ocellio.web import i18n, timefmt


@pytest.fixture(autouse=True)
def _english_ui():
    token = i18n.set_locale("en")
    yield
    i18n._current.reset(token)


NOW = datetime(2026, 11, 27, 18, 40, tzinfo=timefmt.TZ)


def test_day_in_the_current_year_and_before():
    today = date(2026, 11, 27)
    assert timefmt.fmt_day(date(2026, 3, 5), today=today) == "5 Mar"
    assert timefmt.fmt_day(date(2025, 12, 31), today=today) == "31 Dec 2025"


def test_day_labels():
    today = date(2026, 11, 27)
    assert timefmt.day_label(today, today=today) == "Today"
    assert timefmt.day_label(today - timedelta(days=1), today=today) == "Yesterday"
    assert timefmt.day_label(date(2026, 11, 1), today=today) == "1 Nov"


@pytest.mark.parametrize("delta,expected", [
    (timedelta(seconds=30), "just now"),
    (timedelta(minutes=5), "5 min ago"),
    (timedelta(hours=3), "3 h ago"),
])
def test_ago(delta, expected):
    assert timefmt.fmt_ago(NOW - delta, now=NOW) == expected


def test_ago_yesterday_and_older():
    assert timefmt.fmt_ago(NOW - timedelta(hours=25), now=NOW) == "yesterday"
    assert timefmt.fmt_ago(datetime(2026, 11, 2, 9, 0, tzinfo=timefmt.TZ), now=NOW) == "2 Nov"


def test_when():
    assert timefmt.fmt_when(NOW - timedelta(minutes=1), now=NOW) == "today 18:39"
    assert timefmt.fmt_when(NOW - timedelta(days=1), now=NOW) == "yesterday 18:40"
    assert timefmt.fmt_when(datetime(2026, 11, 2, 9, 5, tzinfo=timefmt.TZ), now=NOW) == "2 Nov 09:05"
