"""Demo seed host guard (Release T review): assert_local_target must judge the
host asyncpg will actually connect to — not a different reading of the same DSN.

asyncpg 0.31 takes the LAST value of a repeated query parameter
(connect_utils: `query[key] = val[-1]`) and splits user info from the host
list at the FIRST '@' (`netloc.partition('@')`); urllib does the opposite in
both cases. Every DSN the two parsers could read differently is refused.
"""
from __future__ import annotations

import inspect

import pytest

from ocellio.ops.demo_seed import DemoTargetRefused, assert_local_target

# The two probe DSNs of the review: the guard read "localhost", asyncpg
# connects to prod.example.com.
DIVERGENT = [
    "postgresql:///db?host=localhost&host=prod.example.com",
    "postgresql://u:p@prod.example.com@localhost/db",
]
AMBIGUOUS = [
    "postgresql://u:pw@prod.example.com:5432@localhost/db",
    "postgresql://localhost,prod.example.com/db",
    "postgresql://localhost/db?host=prod.example.com",
    "postgresql:///db?host=localhost,prod.example.com",
    "postgresql://prod.example.com%2Clocalhost/db",
    "postgresql://%2Fvar%2Frun%2Fpostgresql/db",
    "postgresql:///db?service=prod",
    "postgresql:///db",
]
LOCAL = [
    "postgresql://ocellio:x@localhost:5432/ocellio",
    "postgresql:///db?host=localhost",
    "postgresql://localhost,127.0.0.1/db",
    "postgresql://ocellio:x@[::1]:5432/demo",
    "postgresql://ocellio:p%40ss@localhost/demo",
    "postgresql://LOCALHOST/db",
]


@pytest.mark.parametrize("dsn", DIVERGENT + AMBIGUOUS)
def test_refuses_dsns_that_could_reach_another_host(dsn):
    with pytest.raises(DemoTargetRefused):
        assert_local_target(dsn)


@pytest.mark.parametrize("dsn", LOCAL)
def test_accepts_dsns_whose_every_host_is_local(dsn):
    assert_local_target(dsn)


def test_extra_host_is_checked_for_every_candidate():
    assert_local_target("postgresql://172.17.0.1,localhost/db", extra_hosts={"172.17.0.1"})
    with pytest.raises(DemoTargetRefused):
        assert_local_target("postgresql://172.17.0.1,db.internal/db",
                            extra_hosts={"172.17.0.1"})


def _asyncpg_targets(dsn: str) -> list:
    """The hosts asyncpg itself resolves from `dsn` (private API, test only)."""
    connect_utils = pytest.importorskip("asyncpg.connect_utils")
    parse = getattr(connect_utils, "_parse_connect_dsn_and_args", None)
    if parse is None:
        pytest.skip("asyncpg DSN parser not available")
    kwargs = {name: None for name in inspect.signature(parse).parameters if name != "dsn"}
    addrs, _ = parse(dsn=dsn, **kwargs)
    return [a[0] if isinstance(a, tuple) else a for a in addrs]


@pytest.mark.parametrize("dsn", DIVERGENT + AMBIGUOUS + LOCAL)
def test_whatever_the_guard_allows_asyncpg_connects_locally(dsn, monkeypatch):
    """Cross-check against asyncpg's own parser: an allowed DSN never resolves
    to a host outside LOCAL_HOSTS. PG* variables would add fallbacks."""
    for var in ("PGHOST", "PGSERVICE", "PGSERVICEFILE", "PGPORT"):
        monkeypatch.delenv(var, raising=False)
    try:
        assert_local_target(dsn)
    except DemoTargetRefused:
        return
    targets = _asyncpg_targets(dsn)
    assert targets and all(str(t).lower() in {"localhost", "127.0.0.1", "::1"}
                           for t in targets), targets
