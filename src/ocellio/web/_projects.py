"""One source of truth for the project list of the admin forms.

/webhooks (source creation) and /integrations/github (repo↔project assignment)
need exactly the same list of active projects including the normalised
`properties.github_repo`: dropdown values and repo comparisons must match on both
pages, otherwise one page considers a repo connected that the other cannot find.
Read-only access to `nodes` — no graph write (S4-2), no `ocellio.core` import."""
from __future__ import annotations

import asyncpg

from ocellio.integrations.github_app import normalize_repo


async def active_projects(conn: asyncpg.Connection) -> list[dict]:
    """Active project nodes sorted by title: `id` as str, `title`, `context`
    and `github_repo` normalised to 'owner/name' (None if none is set or the
    value cannot be parsed)."""
    rows = await conn.fetch(
        "SELECT id, title, context, properties->>'github_repo' AS github_repo "
        "FROM nodes WHERE status='active' AND kind='project' ORDER BY title")
    return [{"id": str(r["id"]), "title": r["title"], "context": r["context"],
             "github_repo": normalize_repo(r["github_repo"])} for r in rows]
