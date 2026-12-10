"""a43 (lesson a41: date/time only via web/timefmt.py): the push line in the header
of the project page names an old push with a German date instead of the
ISO fallback of ``_relative`` (from 30 days "2026-08-30 12:00" in UTC)."""
from __future__ import annotations

import pytest

from datetime import datetime, timedelta, timezone

from ocellio.web.project_data import push_line


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin the German date/time formats (task 06b09311)."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


_NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
_LP = {"branch": "main", "commit_count": 2, "forced": False}


def test_old_push_reads_as_german_date():
    line = push_line({**_LP, "received_at": _NOW - timedelta(days=31)}, _NOW)
    assert line == "Letzter Push 30.08. · main · 2 Commits"


def test_yesterday_and_today():
    assert push_line({**_LP, "received_at": _NOW - timedelta(days=1)}, _NOW).startswith(
        "Letzter Push gestern ·")
    assert push_line({**_LP, "received_at": _NOW - timedelta(minutes=3)}, _NOW).startswith(
        "Letzter Push vor 3 Min ·")


def test_previous_year_carries_the_year():
    line = push_line({**_LP, "received_at": datetime(2025, 12, 1, 9, tzinfo=timezone.utc)},
                     _NOW)
    assert line.startswith("Letzter Push 01.12.2025 ·")
