from dataclasses import dataclass, field
import asyncpg
from ocellio.canon.canonical_key import canonical_key

NEAR_MATCH_THRESHOLD = 0.45


@dataclass
class Hint:
    field: str
    surface: str
    kind: str                 # "auto_mapped" | "near_match" | "new_value"
    suggestion: str | None = None


@dataclass
class ResolveResult:
    canonical: str
    hints: list[Hint] = field(default_factory=list)


async def resolve_label(conn: asyncpg.Connection, scope: str, surface: str,
                        *, strict: bool) -> ResolveResult:
    key = canonical_key(surface)

    # Layer 1: canonical-key collision against known values in this scope.
    hit = await conn.fetchval(
        "SELECT canonical FROM canonical_keys WHERE scope=$1 AND key=$2",
        scope, key)
    if hit is not None:
        hints = ([Hint(scope, surface, "auto_mapped", hit)]
                 if hit != surface else [])
        return ResolveResult(hit, hints)

    # Layer 2: alias table (learned/admin-confirmed mappings).
    alias = await conn.fetchval(
        "SELECT canonical FROM label_aliases "
        "WHERE scope=$1 AND surface_form=$2", scope, surface)
    if alias is not None:
        return ResolveResult(alias, [Hint(scope, surface, "auto_mapped", alias)])

    # Layer 3: pg_trgm near-match — hint only, never auto-map.
    near = await conn.fetchval(
        "SELECT canonical FROM canonical_keys "
        "WHERE scope=$1 AND similarity(canonical, $2) > $3 "
        "ORDER BY similarity(canonical, $2) DESC LIMIT 1",
        scope, surface, NEAR_MATCH_THRESHOLD)
    if near is not None:
        return ResolveResult(surface, [Hint(scope, surface, "near_match", near)])

    # Layer 4 here = new value. Strict (context) flags it; soft is silent.
    if strict:
        return ResolveResult(surface, [Hint(scope, surface, "new_value")])
    return ResolveResult(surface, [])
