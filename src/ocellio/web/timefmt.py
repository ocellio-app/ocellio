"""Single source for dates and times in the web shell (Pulse v3 B11, ADR
N7, decided by WP-4 F065).

Rules: ``DD.MM.`` in the current year, otherwise ``DD.MM.YYYY``; time ``HH:MM``;
day boundaries and year change by Europe/Berlin (summer and winter time via
the tz database). ISO only for ``datetime`` and ``as_of`` attributes — in UTC,
so that ``temporal.parse_as_of`` reads it back losslessly.

Naive timestamps are an error: asyncpg always returns timestamptz with an
offset, a naive datetime would mean silently guessing the time zone.

UI language (task 06b09311): German keeps exactly the formats above; English
uses unambiguous day-month dates ("27 Nov", "27 Nov 2025") and English words
("Today", "3 h ago"). The language comes from web.i18n per request.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ocellio.web.i18n import current_locale
from ocellio.web.i18n import gettext as _

TZ = ZoneInfo("Europe/Berlin")


def local(dt: datetime) -> datetime:
    """Point in time as Berlin wall-clock time."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"naive datetime without a time zone: {dt!r}")
    return dt.astimezone(TZ)


def local_day(dt: datetime) -> date:
    """Calendar day in Berlin — the day boundary for buckets and day separators."""
    return local(dt).date()


def fmt_day(d: date, *, today: date) -> str:
    """Calendar day: ``DD.MM.`` in the year of ``today``, otherwise ``DD.MM.YYYY``
    (German); English ``27 Nov`` / ``27 Nov 2025``."""
    if current_locale() == "de":
        return d.strftime("%d.%m.") if d.year == today.year else d.strftime("%d.%m.%Y")
    month = _MONTHS_EN[d.month - 1]
    return f"{d.day} {month}" if d.year == today.year else f"{d.day} {month} {d.year}"


# Fixed English month abbreviations: no locale-dependent strftime on servers.
_MONTHS_EN = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def fmt_date(dt: datetime, *, now: datetime) -> str:
    """Date of a point in time; Berlin decides the "current year"."""
    return fmt_day(local_day(dt), today=local_day(now))


def fmt_time(dt: datetime) -> str:
    """Uhrzeit ``HH:MM`` in Berlin."""
    return local(dt).strftime("%H:%M")


def fmt_datetime(dt: datetime, *, now: datetime) -> str:
    """``DD.MM. HH:MM`` or ``DD.MM.YYYY HH:MM``."""
    return f"{fmt_date(dt, now=now)} {fmt_time(dt)}"


def iso(dt: datetime) -> str:
    """ISO-8601 in UTC for ``datetime``/``as_of`` attributes (never display)."""
    return local(dt).astimezone(timezone.utc).isoformat()


def day_label(d: date, *, today: date) -> str:
    """Day separator in the feed: "Today", "Yesterday", otherwise ``fmt_day``. ``d`` and
    ``today`` are Berlin calendar days (``local_day``)."""
    if d == today:
        return _("Today")
    if d == today - timedelta(days=1):
        return _("Yesterday")
    return fmt_day(d, today=today)


def fmt_ago(dt: datetime, *, now: datetime) -> str:
    """Short time label for list meta lines (connections of the entity page):
    "just now", "5 min ago", "3 h ago" up to 24 hours, then "yesterday"
    by Berlin calendar day, otherwise ``fmt_date`` — never ISO."""
    local_dt = local(dt)
    secs = (now - local_dt).total_seconds()
    if secs < 90:
        return _("just now")
    if secs < 3600:
        return _("%(n)s min ago") % {"n": int(secs // 60)}
    if secs < 86400:
        return _("%(n)s h ago") % {"n": int(secs // 3600)}
    if local_day(dt) == local_day(now) - timedelta(days=1):
        return _("yesterday")
    return fmt_date(dt, now=now)


def fmt_when(dt: datetime, *, now: datetime) -> str:
    """Point in time for running text like "Since your last visit …": "today
    18:40", "yesterday 18:40", otherwise ``fmt_datetime``."""
    day, today = local_day(dt), local_day(now)
    if day == today:
        return _("today %(time)s") % {"time": fmt_time(dt)}
    if day == today - timedelta(days=1):
        return _("yesterday %(time)s") % {"time": fmt_time(dt)}
    return f"{fmt_day(day, today=today)} {fmt_time(dt)}"
