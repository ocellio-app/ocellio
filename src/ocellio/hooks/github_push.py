"""Push handling of the app webhook (spec §6.3).

Installation binding → filter → learning upsert of the repo row → fan-out to
active project nodes (normalized github_repo) → resolve the references of all
commits against THAT project → push row per project or unassigned →
commit node per project+SHA with implements→targets and part_of→project.

Write limits are fixed in code (spec §7): only kind=commit in the context of the
matched project, implements only to targets from ingest/refs.resolve_refs
(active project members or active nodes in the project context, never
secret kinds), part_of only to the project. All writes are event-sourced with
actor="github", source="github"."""
from __future__ import annotations

import logging
from uuid import UUID

import asyncpg

from ocellio.core.edges import create_edge
from ocellio.core.nodes import create_node_with_edges
from ocellio.domain.errors import InvalidOperation, NotFound
from ocellio.domain.events import CreateEdge, CreateNode
from ocellio.ingest.adapters.github import ParsedCommit, PushMeta, parse_push_all
from ocellio.ingest.refs import RefResolution, resolve_refs
from ocellio.ingest.validation import validate_node_write
from ocellio.integrations import github_app

_log = logging.getLogger("ocellio.hooks.github_push")

ACTOR = "github"
SOURCE = "github"


def push_ignorable(meta: PushMeta, commits: list[ParsedCommit]) -> bool:
    """Spec §6.3.2: branch deletions, tag refs and empty pushes create neither a
    push row nor nodes (also applies to the legacy route)."""
    return bool(meta.deleted) or meta.ref.startswith("refs/tags/") or not commits


def commit_rows(commits: list[ParsedCommit],
                resolved: dict[str, str] | None = None) -> list[dict]:
    """jsonb form for github_pushes.commits; record_push caps it at 50 and sets
    commit_count = len(commits). skipped_refs = the tokens of this commit that
    had no target for THE row's project (spec §6.3.5 — a mistyped short id
    must be visible in the push row, not only in the log)."""
    def _skipped(pc: ParsedCommit) -> list[str]:
        # resolved=None: nothing was resolved for this row (unassigned push,
        # legacy route) — then nothing was skipped, just nothing attempted.
        return [] if resolved is None else [t for t in pc.refs if t not in resolved]

    return [{
        "sha": pc.sha, "short_sha": pc.short_sha, "title": pc.title, "url": pc.url,
        "author": pc.properties.get("author", ""),
        "at": pc.properties.get("committed_at", ""),
        "refs": list(pc.refs),
        "skipped_refs": _skipped(pc),
    } for pc in commits]


def _counters() -> dict:
    return {"pushes": 0, "created": 0, "linked": 0, "skipped": 0, "idempotent_hits": 0}


def _installation_id(payload: dict) -> int | None:
    inst = payload.get("installation")
    raw = inst.get("id") if isinstance(inst, dict) else None
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _repo_key(value: str | None) -> str:
    """Comparison key: normalized + lower-case (GitHub is case-insensitive)."""
    return (github_app.normalize_repo(value) or "").lower()


async def _matching_projects(conn: asyncpg.Connection, full_name: str) -> list[dict]:
    """Active project nodes whose normalized github_repo == full_name."""
    want = _repo_key(full_name)
    if not want:
        return []
    rows = await conn.fetch(
        "SELECT id, context, properties->>'github_repo' AS repo FROM nodes "
        "WHERE status='active' AND kind='project' "
        "AND properties->>'github_repo' IS NOT NULL ORDER BY created_at")
    return [{"id": str(r["id"]), "context": r["context"]}
            for r in rows if _repo_key(r["repo"]) == want]


async def _resolve_for_project(pool: asyncpg.Pool, project: dict,
                               commits: list[ParsedCommit]) -> RefResolution:
    """Resolve the references of ALL commits (also distinct=false) against THAT
    project — before record_push, so the push row carries the unresolved tokens."""
    tokens = sorted({t for pc in commits for t in pc.refs})
    if not tokens:
        return RefResolution()
    async with pool.acquire() as conn:
        res = await resolve_refs(conn, project_id=project["id"],
                                 context=project["context"], tokens=tokens)
    if res.skipped:
        _log.info("github push: %d reference(s) not resolved for project %s: %s",
                  len(res.skipped), project["id"], res.skipped)
    return res


async def _edge_exists(conn: asyncpg.Connection, src_id: str, dst_id: str,
                       label: str) -> bool:
    return await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM edges WHERE src_id = $1::uuid AND dst_id = $2::uuid "
        "AND label = $3 AND valid_to IS NULL)", src_id, dst_id, label)


async def _link_replayed(pool: asyncpg.Pool, *, node_id: str, repo: str,
                         context: str, pairs: list[tuple[str, str]],
                         counters: dict) -> None:
    """Replay (node exists, spec §6.3.6): only missing edges, each with its own
    key 'gh:<node_id>:<target>'. The key hangs off the node, not the repo:
    since K8 the node key carries the project id, so the same repo+SHA gets
    its own node per project — a repo-wide edge key would be used up after the
    first node and the second edge would silently drop out. The edges of the
    initial creation carry no key, hence the existence check before the
    write."""
    for target, relation in pairs:
        async with pool.acquire() as conn:
            if await _edge_exists(conn, node_id, target, relation):
                continue
        cmd = CreateEdge(src_id=UUID(node_id), dst_id=UUID(target), label=relation,
                         context=context, idempotency_key=f"gh:{node_id}:{target}")
        try:
            await create_edge(pool, cmd, actor=ACTOR, source=SOURCE)
        except (NotFound, InvalidOperation) as exc:
            _log.info("github push %s: edge %s→%s (%s) skipped: %s",
                      repo, node_id, target, relation, exc)
            counters["skipped"] += 1
            continue
        if relation == "implements":
            counters["linked"] += 1


async def _write_commit_nodes(pool: asyncpg.Pool, *, project: dict, meta: PushMeta,
                              commits: list[ParsedCommit], resolution: RefResolution,
                              counters: dict) -> None:
    """Spec §6.3.5/6: one commit node per commit with at least one resolved target,
    with implements→targets and part_of→project. Idempotency key
    'gh:<project_id>:<repo>:<sha>' — the project id comes first because a repo
    can belong to two projects and the same commit then needs its own node per
    project (and context); a globally keyed node could exist in one context
    only."""
    for pc in commits:
        if not pc.refs:
            continue
        if not pc.sha:
            counters["skipped"] += len(pc.refs)
            continue
        targets: list[str] = []
        for tok in pc.refs:
            nid = resolution.resolved.get(tok)
            if nid is None:
                counters["skipped"] += 1
            elif nid not in targets:
                targets.append(nid)
        if not targets:
            continue
        edge_specs = [{"to_id": t, "relation": "implements"} for t in targets]
        edge_specs.append({"to_id": project["id"], "relation": "part_of"})
        if validate_node_write("commit", pc.properties, edge_specs):
            counters["skipped"] += 1
            continue
        cmd = CreateNode(
            title=pc.title, kind="commit", body=pc.body, properties=pc.properties,
            context=project["context"],
            idempotency_key=f"gh:{project['id']}:{meta.repo}:{pc.sha}")
        try:
            result = await create_node_with_edges(
                pool, cmd, edge_specs, actor=ACTOR, source=SOURCE)
        except (NotFound, InvalidOperation) as exc:
            _log.info("github push %s: commit %s skipped: %s",
                      meta.repo, pc.short_sha, exc)
            counters["skipped"] += 1
            continue
        if result.get("replayed"):
            counters["idempotent_hits"] += 1
            pairs = [(t, "implements") for t in targets] + [(project["id"], "part_of")]
            await _link_replayed(pool, node_id=str(result["id"]), repo=meta.repo,
                                 context=project["context"], pairs=pairs,
                                 counters=counters)
        else:
            counters["created"] += 1
            counters["linked"] += len(targets)


async def handle_push(pool: asyncpg.Pool, *, delivery_id: str, payload: dict) -> dict | None:
    """Spec §6.3. None = push ignored (installation unknown/inactive, deleted,
    tag ref, 0 commits) → router answers 204. Otherwise counters (→ 200):
    pushes = written github_pushes rows (incl. unassigned), created = new
    commit nodes, linked = written implements edges, skipped = unresolved/
    rejected references, idempotent_hits = redeliveries per
    (delivery_id, project_id) + node replays."""
    inst_id = _installation_id(payload)
    if inst_id is None:
        return None
    async with pool.acquire() as conn:
        if not await github_app.installation_active(conn, inst_id):
            return None
    meta, commits = parse_push_all(payload)
    if push_ignorable(meta, commits):
        return None

    counters = _counters()
    async with pool.acquire() as conn:
        try:
            await github_app.touch_repo(conn, full_name=meta.repo,
                                        installation_id=inst_id, ref=meta.ref)
        except asyncpg.PostgresError as exc:
            _log.warning("github push: touch_repo(%s) failed: %s", meta.repo, exc)
        projects = await _matching_projects(conn, meta.repo)
        if not projects:
            inserted = await github_app.record_push(
                conn, delivery_id=delivery_id, project_id=None, meta=meta,
                commits=commit_rows(commits))
            counters["pushes" if inserted else "idempotent_hits"] += 1
            return counters

    for project in projects:
        resolution = await _resolve_for_project(pool, project, commits)
        async with pool.acquire() as conn:
            inserted = await github_app.record_push(
                conn, delivery_id=delivery_id, project_id=project["id"], meta=meta,
                commits=commit_rows(commits, resolution.resolved))
        if not inserted:
            counters["idempotent_hits"] += 1   # Redelivery → no-op (Spec §6.3.4)
            continue
        counters["pushes"] += 1
        await _write_commit_nodes(pool, project=project, meta=meta, commits=commits,
                                  resolution=resolution, counters=counters)
    return counters
