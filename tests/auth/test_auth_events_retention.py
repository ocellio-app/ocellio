"""auth_events retention (task 06aca2a7, owner 2026-11-28: "180 days")."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from ocellio.auth.retention import purge_old_auth_events
from ocellio.curator import worker as W
from ocellio.settings import Settings


async def _seed(pool, ages_days: list[int]) -> None:
    async with pool.acquire() as conn:
        for age in ages_days:
            await conn.execute(
                "INSERT INTO auth_events (event_type, actor, source, outcome, created_at) "
                "VALUES ('login_failure', 'public', 'web', 'failure', "
                "now() - make_interval(days => $1))", age)


async def _ages(pool) -> list[int]:
    async with pool.acquire() as conn:
        return [r["d"] for r in await conn.fetch(
            "SELECT extract(day FROM now() - created_at)::int AS d FROM auth_events "
            "ORDER BY created_at")]


@pytest.mark.asyncio
async def test_rows_older_than_the_limit_go_the_rest_stays(pool):
    await _seed(pool, [400, 181, 179, 10, 0])
    assert await purge_old_auth_events(pool, days=180) == 2
    assert await _ages(pool) == [179, 10, 0]


@pytest.mark.asyncio
async def test_batches_delete_everything_in_one_pass(pool):
    await _seed(pool, [200] * 7 + [1])
    assert await purge_old_auth_events(pool, days=180, batch=3) == 7
    assert await _ages(pool) == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [0, -1])
async def test_zero_keeps_everything(pool, days):
    await _seed(pool, [900, 1])
    assert await purge_old_auth_events(pool, days=days) == 0
    assert len(await _ages(pool)) == 2


def test_default_is_180_days_and_the_worker_runs_it():
    assert Settings.model_fields["auth_events_retention_days"].default == 180
    tasks = W._periodic_tasks(None, SimpleNamespace())
    names = [t.cr_code.co_name for t in tasks]
    retention = [t for t in tasks if t.cr_code.co_name == "run_auth_events_retention_forever"]
    assert len(retention) == 1 and retention[0].cr_frame.f_locals["days"] == 180
    for t in tasks:
        t.close()
    assert "run_auth_events_retention_forever" in names
