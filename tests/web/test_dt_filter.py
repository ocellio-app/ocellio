"""The `dt` template filter: timestamps as TT.MM.(JJJJ) HH:MM in Berlin
(web.timefmt), never raw ISO with microseconds (polish 2026-11-23)."""
from datetime import datetime, timezone

import pytest

from ocellio.web.templates import _dt_filter


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin the German formats (task 06b09311); English has its own tests."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


def test_aware_datetime_is_formatted_in_berlin():
    out = _dt_filter(datetime(2025, 11, 23, 13, 17, 6, 653923, tzinfo=timezone.utc))
    assert out == "23.11.2025 14:17"


def test_iso_string_is_parsed():
    assert _dt_filter("2025-07-01 08:00:00+00:00") == "01.07.2025 10:00"


def test_empty_gives_the_default():
    assert _dt_filter(None, "never") == "never"
    assert _dt_filter("") == "—"


def test_naive_or_unparsable_values_pass_through():
    assert _dt_filter("soon") == "soon"
    assert _dt_filter(datetime(2025, 1, 1, 12, 0)) == "2025-01-01 12:00:00"
