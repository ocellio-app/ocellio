"""Puls v3 a44 (entity): short time indication for connections and the meta line
from web/timefmt (ADR N7) — relative up to 24 hours, then "gestern" by
Berlin calendar day, otherwise the date DD.MM. or DD.MM.YYYY. Never ISO: the
old fallback ``pages._relative`` showed "2026-08-01 12:00" after 30 days."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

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


@pytest.mark.parametrize(("delta", "label"), [
    (timedelta(seconds=30), "gerade eben"),
    (timedelta(minutes=5), "vor 5 Min"),
    (timedelta(minutes=59), "vor 59 Min"),
    (timedelta(hours=3), "vor 3 Std"),
    (timedelta(hours=23, minutes=59), "vor 23 Std"),
])
def test_recent_is_relative(delta, label):
    assert timefmt.fmt_ago(NOW - delta, now=NOW) == label


def test_yesterday_by_berlin_day_then_date():
    # 26 hours back = 28.09. 12:00 Berlin → "gestern"
    assert timefmt.fmt_ago(NOW - timedelta(hours=26), now=NOW) == "gestern"
    assert timefmt.fmt_ago(datetime(2026, 9, 19, 7, 0, tzinfo=UTC), now=NOW) == "19.09."
    assert timefmt.fmt_ago(datetime(2025, 12, 31, 12, 0, tzinfo=UTC), now=NOW) == "31.12.2025"


def test_day_boundary_is_berlin_not_utc():
    now = datetime(2026, 9, 29, 22, 30, tzinfo=UTC)      # 30.09. 00:30 in Berlin
    # 28.09. 21:30 UTC = 28.09. 23:30 Berlin: the day before yesterday — by UTC days
    # (28th vs. 29th) it would wrongly be "gestern"
    assert timefmt.fmt_ago(datetime(2026, 9, 28, 21, 30, tzinfo=UTC), now=now) == "28.09."
    # 28.09. 22:10 UTC = 29.09. 00:10 Berlin, 24 h 20 min back = yesterday
    assert timefmt.fmt_ago(datetime(2026, 9, 28, 22, 10, tzinfo=UTC), now=now) == "gestern"


def test_never_iso():
    old = NOW - timedelta(days=400)
    assert "-" not in timefmt.fmt_ago(old, now=NOW)


def test_naive_datetime_is_an_error():
    with pytest.raises(ValueError):
        timefmt.fmt_ago(datetime(2026, 9, 29, 10, 0), now=NOW)
