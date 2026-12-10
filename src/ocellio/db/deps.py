"""FastAPI dependency for the shared asyncpg pool (audit F073): one definition
for auth/routes, auth/webauthn_routes and the web routers, so one
app.dependency_overrides entry covers all of them in tests. auth/oauth_routes
still carries its own copy until that file is split (audit F039)."""
from __future__ import annotations

import asyncpg
from fastapi import Request


async def get_pool(request: Request) -> asyncpg.Pool:
    """The asyncpg pool the lifespan put on app.state.pool.

    Tests either set app.state.pool or override this via
    app.dependency_overrides[get_pool] to inject the testcontainer pool."""
    return request.app.state.pool  # type: ignore[attr-defined]
