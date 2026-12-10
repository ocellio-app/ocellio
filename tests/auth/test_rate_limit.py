import ocellio.auth.rate_limit as rl_mod
from ocellio.auth.rate_limit import InProcessRateLimiter


def test_blocks_after_limit():
    rl = InProcessRateLimiter(limit=3, window_seconds=100)
    # limit=3 → the 4th hit in the window is over the limit.
    assert [rl.hit("ip") for _ in range(5)] == [False, False, False, True, True]


def test_independent_keys():
    rl = InProcessRateLimiter(limit=2, window_seconds=100)
    assert rl.hit("a") is False
    assert rl.hit("a") is False
    assert rl.hit("a") is True
    assert rl.hit("b") is False  # separate key has its own budget


def test_window_resets(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(rl_mod.time, "monotonic", lambda: clock[0])
    rl = InProcessRateLimiter(limit=2, window_seconds=10)
    assert rl.hit("k") is False
    assert rl.hit("k") is False
    assert rl.hit("k") is True
    clock[0] += 11  # advance past the window → old hits expire
    assert rl.hit("k") is False


def test_max_keys_sweep_bounds_dict(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(rl_mod.time, "monotonic", lambda: clock[0])
    rl = InProcessRateLimiter(limit=1, window_seconds=1, max_keys=2)
    rl.hit("a")
    rl.hit("b")
    clock[0] += 5  # a, b expire
    rl.hit("c")    # inserting a 3rd key triggers a sweep of the expired ones
    assert len(rl._hits) <= 2


def test_count_blocked_false_keeps_allowing_limit_per_window(monkeypatch):
    """a48: for the unauthenticated /mcp surface blocked hits are not stored —
    the per-key log stays at `limit` entries however hard a client hammers."""
    clock = [0.0]
    monkeypatch.setattr(rl_mod.time, "monotonic", lambda: clock[0])
    rl = InProcessRateLimiter(limit=2, window_seconds=10, count_blocked=False)
    assert [rl.hit("ip") for _ in range(50)] == [False, False] + [True] * 48
    assert len(rl._hits["ip"]) == 2
    clock[0] += 11  # the two allowed hits expire → the client gets through again
    assert rl.hit("ip") is False


def test_report_throttle_once_per_window(monkeypatch):
    """a48: one audit row per key and window, not one per blocked request."""
    clock = [0.0]
    monkeypatch.setattr(rl_mod.time, "monotonic", lambda: clock[0])
    throttle = rl_mod.ReportThrottle(window_seconds=60)
    assert [throttle.allow("ip") for _ in range(3)] == [True, False, False]
    assert throttle.allow("other") is True
    clock[0] += 61
    assert throttle.allow("ip") is True


def test_report_throttle_bounds_its_dict(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(rl_mod.time, "monotonic", lambda: clock[0])
    throttle = rl_mod.ReportThrottle(window_seconds=1, max_keys=2)
    throttle.allow("a")
    throttle.allow("b")
    clock[0] += 5  # a, b expire
    assert throttle.allow("c") is True
    assert len(throttle._until) <= 2
