"""Pure skill matcher — port of v1 mcp/skill_match.ts + semver.ts.

Operates on already-loaded kind='skill' node dicts (no DB / scope / IO). Tier 3
(BM25) and tier 4 (not_found recovery) live in the tool layer. Tiers 1 (exact name)
and 2 (exact trigger phrase) prefer the highest properties.version on ties.
"""
from __future__ import annotations

import re

_V_PREFIX = re.compile(r"^v", re.I)
_INT = re.compile(r"^\d+$")


def parse_skill_version(raw: str | None) -> tuple[int, int, int] | None:
    """Loose 'v1.2.0' → (1,2,0). None on failure (≤3 int parts, optional 'v')."""
    if not raw:
        return None
    stripped = _V_PREFIX.sub("", raw.strip())
    if not stripped:
        return None
    parts = stripped.split(".")
    if len(parts) > 3:
        return None
    nums: list[int] = []
    for p in parts:
        if not _INT.match(p):
            return None
        nums.append(int(p))
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def compare_skill_versions(a: str | None, b: str | None) -> int:
    """>0 if a>b, <0 if a<b, 0 equal. Unparseable sorts below parseable."""
    va, vb = parse_skill_version(a), parse_skill_version(b)
    if va is None and vb is None:
        return 0
    if va is None:
        return -1
    if vb is None:
        return 1
    for i in range(3):
        if va[i] != vb[i]:
            return va[i] - vb[i]
    return 0


def _attr(node: dict) -> dict:
    p = node.get("properties") or {}
    if not isinstance(p, dict):
        p = {}
    name = p.get("name") if isinstance(p.get("name"), str) else ""
    triggers = [t for t in (p.get("trigger_phrases") or []) if isinstance(t, str)]
    version = p.get("version") if isinstance(p.get("version"), str) else "v0.0.0"
    return {"name": name, "triggers": triggers, "version": version}


def _ver_key(node: dict) -> tuple[int, int, int]:
    v = parse_skill_version(_attr(node)["version"])
    return v if v is not None else (-1, -1, -1)  # unparseable sorts below


def suggest_candidates(query: str, skills) -> list[str]:
    """Up to 3 recovery names; score 2=prefix, 1=substring, stable within ties."""
    lower = query.lower()
    scored: list[tuple[int, int, str]] = []
    for idx, s in enumerate(skills):
        name = _attr(s)["name"]
        if not name:
            continue
        low = name.lower()
        score = 2 if low.startswith(lower) else (1 if lower in low else 0)
        scored.append((score, -idx, name))  # -idx keeps original order stable
    scored.sort(reverse=True)
    return [n for _, _, n in scored[:3]]


def match_skill(raw_query: str, skills) -> dict:
    """Tier 1 (name) → Tier 2 (trigger) → not_found(candidates).

    A name match also carries ``name_hits``: every skill of that name, highest
    version first (a missing version counts as v0.0.0), ties by id ascending.
    load_skill refuses the match as skill_ambiguous when there is more than
    one (ADR-AZ 06aca125) — a shadowing duplicate fails loudly, not silently.
    """
    query = (raw_query or "").strip().lower()
    if not query:
        return {"kind": "not_found", "candidates": suggest_candidates("", skills)}
    name_hits = [s for s in skills if _attr(s)["name"].lower() == query]
    if name_hits:
        ordered = sorted(name_hits, key=lambda s: (
            tuple(-part for part in _ver_key(s)), str(s.get("id"))))
        return {"kind": "match", "node": max(name_hits, key=_ver_key), "tier": "name",
                "name_hits": ordered}
    trigger_hits = [s for s in skills
                    if any(t.lower() == query for t in _attr(s)["triggers"])]
    if trigger_hits:
        return {"kind": "match", "node": max(trigger_hits, key=_ver_key), "tier": "trigger"}
    return {"kind": "not_found", "candidates": suggest_candidates(query, skills)}
