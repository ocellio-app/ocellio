"""Puls v3 B11 (ADR N7): web/timefmt is the single source for date and
time values — DD.MM. in the current year, otherwise DD.MM.YYYY, HH:MM, day boundaries
Europe/Berlin (summer and winter time), ISO only for datetime/as_of attributes."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from ocellio.temporal import parse_as_of
from ocellio.web import timefmt


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin the German formats (task 06b09311); English has its own tests."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


UTC = timezone.utc
NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)


def test_date_in_current_year_has_no_year():
    assert timefmt.fmt_date(datetime(2026, 9, 20, 16, 41, tzinfo=UTC), now=NOW) == "20.09."


def test_date_in_previous_year_carries_the_year():
    assert (timefmt.fmt_date(datetime(2025, 9, 20, 16, 41, tzinfo=UTC), now=NOW)
            == "20.09.2025")


def test_time_is_berlin_wall_clock_summer_and_winter():
    # Summer time (MESZ, UTC+2) and winter time (MEZ, UTC+1).
    assert timefmt.fmt_time(datetime(2026, 7, 15, 16, 41, tzinfo=UTC)) == "18:41"
    assert timefmt.fmt_time(datetime(2026, 1, 15, 16, 41, tzinfo=UTC)) == "17:41"


def test_day_boundary_follows_berlin_not_utc():
    # 22:30 UTC in summer is already the next day in Berlin (00:30) …
    summer = datetime(2026, 7, 15, 22, 30, tzinfo=UTC)
    assert timefmt.local_day(summer) == date(2026, 7, 16)
    assert timefmt.fmt_datetime(summer, now=NOW) == "16.07. 00:30"
    # … in winter only from 23:00 UTC.
    winter_before = datetime(2026, 1, 15, 22, 30, tzinfo=UTC)
    winter_after = datetime(2026, 1, 15, 23, 30, tzinfo=UTC)
    assert timefmt.local_day(winter_before) == date(2026, 1, 15)
    assert timefmt.local_day(winter_after) == date(2026, 1, 16)
    assert timefmt.fmt_datetime(winter_before, now=NOW) == "15.01. 23:30"


def test_dst_switch_days():
    # 29.03.2026: 01:00 UTC is 03:00 MESZ (clock change forward/back by one hour).
    assert timefmt.fmt_time(datetime(2026, 3, 29, 0, 59, tzinfo=UTC)) == "01:59"
    assert timefmt.fmt_time(datetime(2026, 3, 29, 1, 0, tzinfo=UTC)) == "03:00"
    # 25.10.2026: 00:59 UTC is 02:59 MESZ, 01:00 UTC is 02:00 MEZ.
    assert timefmt.fmt_time(datetime(2026, 10, 25, 0, 59, tzinfo=UTC)) == "02:59"
    assert timefmt.fmt_time(datetime(2026, 10, 25, 1, 0, tzinfo=UTC)) == "02:00"


def test_year_boundary_is_decided_in_berlin():
    # New Year's Eve 23:30 UTC is already New Year in Berlin → current year, without year.
    new_year = datetime(2025, 12, 31, 23, 30, tzinfo=UTC)
    assert timefmt.fmt_date(new_year, now=datetime(2026, 1, 2, tzinfo=UTC)) == "01.01."
    # Conversely: „jetzt" is already 2026 in Berlin, the date still 2025.
    old = datetime(2025, 12, 31, 22, 0, tzinfo=UTC)
    now_berlin_new_year = datetime(2025, 12, 31, 23, 30, tzinfo=UTC)
    assert timefmt.fmt_date(old, now=now_berlin_new_year) == "31.12.2025"


def test_fmt_day_for_calendar_dates():
    today = date(2026, 9, 29)
    assert timefmt.fmt_day(date(2026, 9, 19), today=today) == "19.09."
    assert timefmt.fmt_day(date(2025, 9, 19), today=today) == "19.09.2025"


def test_other_offsets_are_converted():
    tz_ny = timezone(timedelta(hours=-4))
    assert timefmt.fmt_time(datetime(2026, 7, 15, 12, 41, tzinfo=tz_ny)) == "18:41"


def test_naive_datetimes_fail_loudly():
    with pytest.raises(ValueError):
        timefmt.fmt_time(datetime(2026, 7, 15, 16, 41))


def test_iso_is_utc_and_round_trips_through_as_of():
    dt = datetime(2026, 7, 15, 18, 41, tzinfo=timezone(timedelta(hours=2)))
    iso = timefmt.iso(dt)
    assert iso == "2026-07-15T16:41:00+00:00"
    assert parse_as_of(iso) == dt
