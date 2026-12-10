"""In-process sliding-window rate limiter (C6).

Single-worker only — distributed/Redis-backed limiting is deferred by design
(v1 parity; v1's rate_limit.ts is also in-memory per-worker). Used for login,
OAuth, the /mcp mount and /api/search. No background thread.

Memory is bounded by max_keys. The dicts keep keys in the order they were
last hit; at the bound the least recently hit key goes, which costs O(1)
per request (task 06aca2a7: the old full sweep ran on every new key once
all 4096 keys were live, O(n) per request under a key-rotation flood).
Callers key IPs through ocellio.client_ip.rate_key (IPv6 → its /64).
"""
from __future__ import annotations

import time
from collections import deque


class InProcessRateLimiter:
    def __init__(self, limit: int, window_seconds: float, max_keys: int = 4096,
                 count_blocked: bool = True):
        self.limit = limit
        self.window = window_seconds
        self.max_keys = max_keys
        # False: a blocked hit is not stored, so a key's log never grows past
        # `limit` — for unauthenticated surfaces a flood cannot inflate memory
        # (/mcp, a48). True keeps the stricter login semantics: hammering
        # while blocked keeps the client blocked.
        self.count_blocked = count_blocked
        self._hits: dict[str, deque[float]] = {}

    def hit(self, key: str) -> bool:
        """Record a hit for `key`; return True if the key is now OVER the limit
        (i.e. the caller should block / 429)."""
        now = time.monotonic()
        cutoff = now - self.window
        dq = self._hits.pop(key, None)      # re-inserted below: most recent last
        if dq is None:
            dq = deque()
            while len(self._hits) >= self.max_keys:
                del self._hits[next(iter(self._hits))]   # least recently hit
        self._hits[key] = dq
        while dq and dq[0] < cutoff:
            dq.popleft()
        if not self.count_blocked and len(dq) >= self.limit:
            return True
        dq.append(now)
        return len(dq) > self.limit


class ReportThrottle:
    """At most one report per key and window (a48).

    A blocked request must stay cheap: logging every one would turn a flood
    into a flood of audit-log writes. Callers log a rate_limit_hit only when
    allow(key) is True. max_keys bounds the dict like the limiter: at the
    bound the key whose report was allowed longest ago goes (O(1)).
    """

    def __init__(self, window_seconds: float, max_keys: int = 4096):
        self.window = window_seconds
        self.max_keys = max_keys
        self._until: dict[str, float] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        until = self._until.get(key)
        if until is not None and now < until:
            return False
        self._until.pop(key, None)          # re-inserted below: newest last
        while len(self._until) >= self.max_keys:
            del self._until[next(iter(self._until))]
        self._until[key] = now + self.window
        return True


class RecentKeys:
    """Keys seen within the last ttl seconds, bounded by max_keys (O(1) per
    call, least recently added goes first). Used by the /mcp limiter to
    remember bearer hashes that resolved to a token (task 06aca2a7)."""

    def __init__(self, ttl_seconds: float, max_keys: int = 4096):
        self.ttl = ttl_seconds
        self.max_keys = max_keys
        self._until: dict[str, float] = {}

    def add(self, key: str) -> None:
        self._until.pop(key, None)
        while len(self._until) >= self.max_keys:
            del self._until[next(iter(self._until))]
        self._until[key] = time.monotonic() + self.ttl

    def __contains__(self, key: str) -> bool:
        until = self._until.get(key)
        if until is None:
            return False
        if time.monotonic() >= until:
            del self._until[key]
            return False
        return True
