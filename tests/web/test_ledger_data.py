"""Unit tests for ledger_data helpers. The cluster aggregation itself is covered
in test_cluster_data.py; this file keeps the freshness-band unit test."""
from datetime import datetime, timedelta, timezone

from ocellio.web.ledger_data import freshness


def test_freshness_bands():
    now = datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc)
    assert freshness(now - timedelta(hours=2), now) == "fresh"     # <24h
    assert freshness(now - timedelta(days=5), now) == "days"       # 1–14d
    assert freshness(now - timedelta(days=20), now) == "stale"     # ≥14d
    assert freshness(None, now) == "stale"
