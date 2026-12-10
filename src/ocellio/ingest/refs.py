"""Reference resolution for commit trailers (spec 2026-09-09 §6.3 step 5).

Short id (8–31 hex after removing the hyphens) → suffix match on the
hyphen-less UUID, exclusively against active part_of members OF the project.
Full UUID (32 hex / 36 with hyphens) → active nodes in the project context.
Both branches additionally check `context`: no reference form resolves across
the context boundary. Secret kinds are never resolved. Framework-free, only an
asyncpg connection.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field

from ocellio.auth.scope import is_secret_kind

_HEX_RE = re.compile(r"^[0-9a-f]+$")
_SHORT_MIN = 8
_UUID_HEX_LEN = 32

# Short id: project membership AND context. Membership is the narrower boundary,
# but the context filter still keeps the less specific reference form (8 hex) on
# the same scope check as the full UUID — otherwise the fuzzier form would be the
# one with the laxer boundary.
_SHORT_SQL = """
SELECT n.id::text AS id, n.kind
  FROM edges e JOIN nodes n ON n.id = e.src_id
 WHERE e.label = 'part_of' AND e.valid_to IS NULL AND e.dst_id = $1::uuid
   AND n.status = 'active' AND n.context = $3
   AND right(replace(n.id::text, '-', ''), length($2::text)) = $2::text
"""
_UUID_SQL = """
SELECT id::text AS id, kind
  FROM nodes
 WHERE id = $1::uuid AND context = $2 AND status = 'active'
"""


@dataclass(frozen=True)
class RefResolution:
    resolved: dict[str, str] = field(default_factory=dict)          # token → node_id
    skipped: list[tuple[str, str]] = field(default_factory=list)   # (token, reason)


def _classify(token: str) -> tuple[str, str]:
    """→ ("uuid", <uuid with hyphens>) | ("short", <hex>) | ("invalid", token)."""
    hexs = token.replace("-", "")
    if not hexs or not _HEX_RE.fullmatch(hexs):
        return "invalid", token
    if len(hexs) == _UUID_HEX_LEN:
        # 32 validated hex characters — uuid.UUID(hex=…) cannot fail here.
        return "uuid", str(uuid.UUID(hex=hexs))
    if _SHORT_MIN <= len(hexs) < _UUID_HEX_LEN:
        return "short", hexs
    # < 8 hex is too unspecific, 33–36 hex can never be the suffix of a UUID.
    return "invalid", token


async def resolve_refs(conn, *, project_id: str, context: str,
                       tokens: list[str]) -> RefResolution:
    resolved: dict[str, str] = {}
    skipped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in tokens:
        key = (raw or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        form, value = _classify(key)
        if form == "invalid":
            skipped.append((key, "invalid"))
            continue
        if form == "uuid":
            rows = await conn.fetch(_UUID_SQL, value, context)
        else:
            rows = await conn.fetch(_SHORT_SQL, project_id, value, context)
        if not rows:
            skipped.append((key, "unknown"))
        elif len(rows) > 1:
            skipped.append((key, "ambiguous"))
        elif is_secret_kind(rows[0]["kind"]):
            skipped.append((key, "secret"))
        else:
            resolved[key] = rows[0]["id"]
    return RefResolution(resolved=resolved, skipped=skipped)
