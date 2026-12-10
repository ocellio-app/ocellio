"""Seed the canonical skills as kind='skill' nodes. Manual one-shot (like v1's
import_seed_skills), NOT an auto-applied migration:

    python -m ocellio.seeds.seed_skills --context dev

Idempotent: skips a skill whose properties.name is already active in the context.
Skill = node{ kind:'skill', title:name, body:markdown,
              properties:{name, description, version, category, trigger_phrases} }.
"""
from __future__ import annotations

import argparse
import asyncio
import re
from pathlib import Path

import asyncpg

from ocellio.core.nodes import create_node
from ocellio.db.pool import make_pool
from ocellio.domain.events import CreateNode

_SKILLS_DIR = Path(__file__).parent / "skills"
_KV = re.compile(r"^([A-Za-z0-9_]+):\s*(.*)$")
_LIST_ITEM = re.compile(r"^\s+-\s+(.*)$")


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Minimal YAML-frontmatter parser for the controlled seed format: scalar
    `key: value` lines plus a `trigger_phrases:` list of `- "item"` entries.
    Returns (metadata, body)."""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    fm, body = text[3:end].strip(), text[end + 4:].lstrip("\n")
    meta: dict = {}
    cur_list: str | None = None
    for line in fm.splitlines():
        if not line.strip():
            continue
        item = _LIST_ITEM.match(line)
        if cur_list and item:
            meta[cur_list].append(item.group(1).strip().strip('"').strip("'"))
            continue
        m = _KV.match(line)
        if not m:
            continue
        key, raw = m.group(1), m.group(2).strip()
        if raw == "":
            meta[key] = []
            cur_list = key
        else:
            meta[key] = raw.strip('"').strip("'")
            cur_list = None
    return meta, body


async def seed_skills(pool: asyncpg.Pool, context: str, actor: str = "seed") -> dict:
    async with pool.acquire() as conn:
        existing = {r["name"] for r in await conn.fetch(
            "SELECT properties->>'name' AS name FROM nodes "
            "WHERE kind='skill' AND status='active' AND context=$1", context)}
    created, skipped = [], []
    for path in sorted(_SKILLS_DIR.glob("*.md")):
        meta, body = parse_frontmatter(path.read_text())
        name = meta.get("name") or path.stem
        if name in existing:
            skipped.append(name)
            continue
        props = {
            "name": name,
            "description": meta.get("description", ""),
            "version": meta.get("version", "v1.0.0"),
            "category": meta.get("category"),
            "trigger_phrases": meta.get("trigger_phrases", []),
        }
        await create_node(pool, CreateNode(title=name, kind="skill", body=body,
                                           properties=props, context=context), actor=actor)
        created.append(name)
    return {"created": created, "skipped": skipped}


async def _run(args: argparse.Namespace) -> None:
    pool = await make_pool()
    try:
        res = await seed_skills(pool, args.context)
        print(f"skills[{args.context}]: created {len(res['created'])} "
              f"({', '.join(res['created']) or '—'}), skipped {len(res['skipped'])}")
    finally:
        await pool.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ocellio.seeds.seed_skills",
                                description="Seed canonical skills as kind='skill' nodes")
    p.add_argument("--context", required=True)
    return p


def main() -> None:
    asyncio.run(_run(build_parser().parse_args()))


if __name__ == "__main__":
    main()
