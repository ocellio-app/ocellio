"""
ocellio.ops.demo_seed — synthetic, reproducible demo data (Release T).

ADR-Nachtrag 06abbdf3: acceptance screenshots and the Playwright net run
against synthetic demo data; no production data on a laptop. The scenario
(ops/demo_plan.py, vocabulary in ops/demo_vocab.py): 20 projects (three of
them sub-projects), ~300 entities of mixed kinds with part_of into projects
and a few orphans, intra- and cross-project edges (some invalidated, some
reverted), 14 days of activity from very busy to silent projects, GitHub-App
pushes with commit nodes, open merge/promotion proposals and auto-applied
(one of them reverted) link proposals as prod governance leaves them, exactly ONE
secret node (guardrail control), an admin with a Puls marker ~3 days back and
a second, non-admin user.

Every graph write goes through the real write paths — core create/update/
archive/invalidate/revert, curator submit/apply/revert_proposal and
run_promotion_once, hooks.github_push.handle_push, integrations.github_app.
store_app — so events, nodes and edges stay consistent. Only the wall clock is
replaced: ids are minted by a virtual clock and all timestamps are rebased
onto it afterwards (ops/demo_time.py); users, the GitHub installation and the
Puls markers are plain rows.

Safety: refuses unless every host the DSN names is local (localhost /
127.0.0.1 / ::1; the e2e harness may add its testcontainers host explicitly),
the database is empty and the CLI got --i-know-this-is-local.

    python -m ocellio.ops.demo_seed --database-url postgresql://…@localhost:5432/demo \
        --i-know-this-is-local [--now 2026-09-29T14:30:00+00:00] [--seed 20260929]
"""
from __future__ import annotations

import argparse
import asyncio
import random
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

import asyncpg
from cryptography.fernet import Fernet

from ocellio.auth.scope import is_secret_kind
from ocellio.auth.users import create_user
from ocellio.core.edges import create_edge, invalidate_edge
from ocellio.core.nodes import archive_node, create_node_with_edges, update_node
from ocellio.core.revert import revert_event
from ocellio.curator import proposals as curator_proposals
from ocellio.curator.apply import apply_proposal, revert_proposal
from ocellio.curator.governance import from_settings
from ocellio.curator.linking import LinkCandidate, _weak_rationale
from ocellio.curator.promotion import run_promotion_once
from ocellio.curator.service import submit_proposal
from ocellio.db.migrate import migrate
from ocellio.db.pool import make_pool
from ocellio.domain.events import CreateEdge, CreateNode, UpdateNode
from ocellio.hooks.github_push import handle_push
from ocellio.integrations import github_app
from ocellio.ops import demo_vocab as V
from ocellio.ops.demo_plan import Op, build_plan
from ocellio.ops.demo_time import (
    DemoClock, assert_nothing_after, minted_ids, rebase_timestamps,
)
from ocellio.settings import Settings, settings

DEFAULT_SEED = 20260929
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Rows in any of these mean "somebody's data" — the seed never mixes into it.
DOMAIN_TABLES = ("events", "nodes", "edges", "users", "proposals", "github_pushes",
                 "github_app", "github_installations", "personal_tokens", "share_tokens",
                 "webhook_sources")
_ID_SALT = 0x5EED_1D5
# Curator governance as prod runs it by default (settings.py: link proposals
# at/above curator_link_auto_threshold auto-apply, everything else waits for a
# human) — from the defaults, not from this process's environment.
_PROD_GOVERNANCE = from_settings(Settings.model_construct())


class DemoTargetRefused(RuntimeError):
    """The target is not a local, empty database — nothing was written."""


@dataclass(frozen=True)
class SeedSummary:
    now: datetime
    admin_id: str
    member_id: str
    projects: dict[str, str]
    showcase_project_id: str
    showcase_entity_id: str
    secret_title: str
    # The guardrail control: the secret, its project and the config that
    # depends on it — the pages where a leak would show first.
    secret_id: str
    secret_project_id: str
    secret_neighbor_id: str
    counts: dict[str, int] = field(default_factory=dict)


# ------------------------------------------------------------------ guards

def _host_of(spec: str) -> str:
    """Host part of one host-list entry: '[::1]:5432' → '::1', 'db:5432' → 'db'."""
    if spec.startswith("["):
        return spec[1:].partition("]")[0]
    return spec.partition(":")[0]


def _dsn_hosts(dsn: str) -> list[str]:
    """Every host the DSN names, read so that no parser can pick another one.
    asyncpg splits user info at the FIRST '@' and takes the LAST value of a
    repeated query parameter, urllib the opposite — so a second '@' is refused
    outright and every netloc host plus every ?host= value is a candidate."""
    parts = urlsplit(dsn)
    if parts.netloc.count("@") > 1:
        raise DemoTargetRefused(
            "refusing to seed: more than one '@' in the DSN authority — the host is "
            "ambiguous (percent-encode '@' in user or password)")
    specs = parts.netloc.rpartition("@")[2].split(",")
    for value in parse_qs(parts.query).get("host", []):
        specs += value.split(",")
    return [unquote(_host_of(s)).lower() for s in specs if s]


def assert_local_target(dsn: str, *, extra_hosts: Iterable[str] = ()) -> None:
    """Refuse every DSN that names a host other than this machine — each entry
    of a host list and every ?host= value counts. A unix-socket DSN is refused
    too: inside a container that socket may well be production; so is a DSN
    without host (libpq would fall back to PGHOST or a service file)."""
    hosts = _dsn_hosts(dsn)
    allowed = LOCAL_HOSTS | {h.lower() for h in extra_hosts}
    foreign = [h for h in hosts if h not in allowed]
    if not hosts or foreign:
        shown = ", ".join(repr(h) for h in foreign) or "(no host)"
        raise DemoTargetRefused(
            f"refusing to seed {shown}: the demo seed only writes to a "
            f"local database ({', '.join(sorted(LOCAL_HOSTS))})")


async def assert_empty(conn: asyncpg.Connection) -> None:
    """Refuse a database that holds any domain row. Missing tables (a fresh
    database before migrate) count as empty."""
    filled = []
    for table in DOMAIN_TABLES:
        if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
            continue
        if await conn.fetchval(f"SELECT EXISTS (SELECT 1 FROM {table})"):
            filled.append(table)
    if filled:
        raise DemoTargetRefused(
            f"target database is not empty ({', '.join(filled)}) — the demo seed "
            "only writes into an empty database")


@contextmanager
def _no_curator_trigger() -> Iterator[None]:
    """No curator worker runs in the demo stack; a trigger per write would
    leave a backlog of ~350 unprocessed queue rows on the Puls footer."""
    previous = settings.curator_trigger_enabled
    settings.curator_trigger_enabled = False
    try:
        yield
    finally:
        settings.curator_trigger_enabled = previous


@contextmanager
def _webhook_key(key: str | None) -> Iterator[None]:
    """store_app seals the app's webhook secret with settings.webhook_enc_key:
    the given key, else the configured one, else a throwaway key. The app row
    exists either way (project badges read "GitHub ✓"); with a key the server
    does not know, /integrations/github says "Secret cannot be decrypted"."""
    previous = settings.webhook_enc_key
    settings.webhook_enc_key = key or previous or Fernet.generate_key().decode()
    try:
        yield
    finally:
        settings.webhook_enc_key = previous


# ---------------------------------------------------------------- executor

class _Executor:
    def __init__(self, pool: asyncpg.Pool, clock: DemoClock, rng: random.Random) -> None:
        self.pool, self.clock, self.rng = pool, clock, rng
        self.ids: dict[str, UUID] = {}          # plan key → node / edge id
        self.proposals: dict[str, dict] = {}
        self.decided: dict[UUID, datetime] = {}
        self.pushed: dict[str, datetime] = {}
        self.users: dict[str, str] = {}

    def actor(self, who: str) -> str:
        return self.users[who]

    async def setup(self) -> None:
        async with self.pool.acquire() as conn:
            for who, (name, email), admin in (("admin", V.ADMIN, True),
                                              ("member", V.MEMBER, False)):
                row = await create_user(conn, name=name, is_admin=admin, email=email)
                fixed = uuid.UUID(int=self.rng.getrandbits(128), version=4)
                await conn.execute("UPDATE users SET id = $1 WHERE id = $2", fixed, row["id"])
                self.users[who] = str(fixed)
            # The GitHub App as the manifest flow stores it — pushes only arrive
            # for a configured app, its secret signs the webhook — and its
            # installation as the installation webhook would have recorded it;
            # the push handler only acts for known installations.
            await github_app.store_app(
                conn, app_id=V.GITHUB_APP_ID, slug=V.GITHUB_APP_SLUG, name=V.GITHUB_APP_NAME,
                html_url=f"https://github.com/apps/{V.GITHUB_APP_SLUG}",
                owner_login=V.GITHUB_ACCOUNT,
                webhook_secret=f"demo-{self.rng.getrandbits(128):032x}",
                created_by=self.users["admin"])
            await conn.execute(
                "INSERT INTO github_installations (installation_id, account_login, "
                "account_type, repository_selection) VALUES ($1, $2, 'Organization', "
                "'selected')", V.GITHUB_INSTALLATION_ID, V.GITHUB_ACCOUNT)

    async def run(self, op: Op) -> None:
        await getattr(self, f"_{op.action}")(op.at, **op.data)

    async def _version(self, node_id: UUID) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval("SELECT version FROM nodes WHERE id = $1", node_id)

    async def _project(self, at, *, key, title, context, body, properties, parent, actor):
        specs = [{"to_id": self.ids[parent], "relation": "part_of"}] if parent else []
        res = await create_node_with_edges(
            self.pool, CreateNode(title=title, kind="project", body=body,
                                  properties=properties, context=context),
            specs, actor=self.actor(actor))
        self.ids[key] = res["id"]

    async def _entity(self, at, *, key, kind, title, body, properties, context, project,
                      links, actor):
        specs = [{"to_id": self.ids[project], "relation": "part_of"}] if project else []
        specs += [{"to_id": self.ids[to], "relation": rel} for _, to, rel in links]
        res = await create_node_with_edges(
            self.pool, CreateNode(title=title, kind=kind, body=body, properties=properties,
                                  context=context), specs, actor=self.actor(actor))
        self.ids[key] = res["id"]
        for (edge_key, _, _), edge in zip(links, res["edges"][1 if project else 0:]):
            self.ids[edge_key] = edge["id"]

    async def _link(self, at, *, key, src, dst, relation, context, actor):
        edge = await create_edge(
            self.pool, CreateEdge(src_id=self.ids[src], dst_id=self.ids[dst],
                                  label=relation, context=context),
            actor=self.actor(actor))
        self.ids[key] = edge["id"]

    async def _update(self, at, *, key, actor, body=None, properties_patch=None):
        nid = self.ids[key]
        await update_node(self.pool, UpdateNode(
            id=nid, expected_version=await self._version(nid), body=body,
            properties_patch=properties_patch), actor=self.actor(actor))

    async def _archive(self, at, *, key, actor):
        nid = self.ids[key]
        await archive_node(self.pool, nid, await self._version(nid), actor=self.actor(actor))

    async def _invalidate(self, at, *, edge, actor):
        await invalidate_edge(self.pool, self.ids[edge], actor=self.actor(actor))

    async def _revert_edge(self, at, *, edge, actor):
        async with self.pool.acquire() as conn:
            ev = await conn.fetchval(
                "SELECT id FROM events WHERE target = 'edge' AND target_id = $1 "
                "AND event_type = 'edge_created'", self.ids[edge])
        await revert_event(self.pool, ev, self.actor(actor))

    async def _revert_update(self, at, *, key, actor):
        async with self.pool.acquire() as conn:
            ev = await conn.fetchrow(
                "SELECT e.id, e.event_type FROM events e JOIN nodes n "
                "ON n.last_event_seq = e.seq WHERE n.id = $1", self.ids[key])
        if ev["event_type"] != "node_updated":
            raise RuntimeError(f"plan drift: latest event of {key} is {ev['event_type']}")
        await revert_event(self.pool, ev["id"], self.actor(actor))

    async def _merge_proposal(self, at, *, into, merged, approve, confidence, context,
                              into_title, merged_title):
        a, b = self.ids[into], self.ids[merged]
        # Wording of consolidation.run_consolidation (title near-duplicates).
        prop = await submit_proposal(
            self.pool, action_type="merge", payload={"into_id": str(a), "from_id": str(b)},
            confidence=confidence, proposed_by="consolidation", target_refs=[a, b],
            context=context, config=_PROD_GOVERNANCE,
            rationale=f"near-duplicate via title (sim={confidence:.3f}): "
                      f"'{merged_title}' → '{into_title}'")
        if prop is None or prop["status"] != "pending":
            raise RuntimeError(f"plan drift: merge proposal {merged} → {into} not pending")
        if approve:
            await apply_proposal(self.pool, prop, decided_by=self.users["admin"],
                                 status="approved", decider_is_admin=True)
            self.decided[prop["id"]] = at

    async def _link_proposal(self, at, *, key, src, dst, confidence, edge, context,
                             src_title, dst_title):
        a, b = self.ids[src], self.ids[dst]
        cand = LinkCandidate(src_id=str(a), dst_id=str(b), src_title=src_title,
                             dst_title=dst_title, confidence=confidence)
        prop = await submit_proposal(
            self.pool, action_type="link", confidence=confidence, proposed_by="linking",
            payload={"src_id": str(a), "dst_id": str(b), "label": "mentions"},
            target_refs=[a, b], context=context, rationale=_weak_rationale(cand),
            config=_PROD_GOVERNANCE)
        if prop is None or prop["status"] != "auto_applied":
            raise RuntimeError(f"plan drift: link proposal {key} was not auto-applied")
        async with self.pool.acquire() as conn:
            self.ids[edge] = await conn.fetchval(
                "SELECT target_id FROM events WHERE id = $1",
                UUID(str(prop["payload"]["applied_event_id"])))
        self.proposals[key] = prop
        self.decided[prop["id"]] = at

    async def _proposal_revert(self, at, *, proposal, actor):
        prop = await curator_proposals.get_proposal(self.pool, self.proposals[proposal]["id"])
        await revert_proposal(self.pool, prop, self.actor(actor), decider_is_admin=True)
        self.decided[prop["id"]] = at

    async def _promotion_scan(self, at, *, approve):
        for prop in await run_promotion_once(self.pool):
            if approve:
                await apply_proposal(self.pool, prop, decided_by=self.users["admin"],
                                     status="approved", decider_is_admin=True)
                self.decided[prop["id"]] = at

    async def _push(self, at, *, project, repo, branch, commits, before, delivery):
        rows = []
        for c in commits:
            refs = []
            if c["ref"] is not None:
                refs.append(self.ids[c["ref"]].hex[-8:])
            if c["bogus_ref"]:
                refs.append("0badc0de")              # a typo'd trailer (Spec §6.3.5)
            message = c["subject"] + (f"\n\nRefs: {', '.join(refs)}" if refs else "")
            name, email = c["author"]
            rows.append({"id": c["sha"], "message": message, "distinct": True,
                         "timestamp": c["at"].isoformat(),
                         "url": f"https://github.com/{repo}/commit/{c['sha']}",
                         "author": {"name": name, "email": email}})
        payload = {
            "ref": f"refs/heads/{branch}", "before": before, "after": rows[-1]["id"],
            "created": False, "deleted": False, "forced": False,
            "compare": f"https://github.com/{repo}/compare/{before[:12]}...{rows[-1]['id'][:12]}",
            "repository": {"full_name": repo, "default_branch": "main"},
            "pusher": {"name": commits[-1]["author"][0]},
            "installation": {"id": V.GITHUB_INSTALLATION_ID}, "commits": rows}
        if await handle_push(self.pool, delivery_id=delivery, payload=payload) is None:
            raise RuntimeError(f"push {delivery} for {project} was ignored by the handler")
        self.pushed[delivery] = at


async def _set_markers(conn: asyncpg.Connection, users: dict[str, str], now: datetime) -> None:
    """Puls markers as /pulse would have left them: the admin was last here
    about three days ago, the member nine days ago."""
    for who, days in (("admin", 3), ("member", 9)):
        last = now - timedelta(days=days)
        await conn.execute(
            "UPDATE users SET pulse_seen_prev = $2, pulse_seen_last = $3 WHERE id = $1::uuid",
            users[who], last - timedelta(hours=2), last)


# Cross edges as Puls counts them (ADR N5, Plan B5): active, no part_of, both
# ends active, no secret end, no commit source, project sets of both ends
# non-empty and disjoint. A node's set = its active projects plus their parent
# projects (one level); a project node belongs to itself. Counted from the
# data after the seed — a running tally would include parent↔sub-project
# links and edges that were later invalidated or reverted.
_MEMBER_SQL = """
SELECT e.src_id, e.dst_id FROM edges e
  JOIN nodes p ON p.id = e.dst_id AND p.kind = 'project' AND p.status = 'active'
 WHERE e.label = 'part_of' AND e.valid_to IS NULL"""
_EDGE_SQL = """
SELECT e.src_id, e.dst_id, s.kind AS src_kind, d.kind AS dst_kind FROM edges e
  JOIN nodes s ON s.id = e.src_id AND s.status = 'active'
  JOIN nodes d ON d.id = e.dst_id AND d.status = 'active'
 WHERE e.valid_to IS NULL AND e.label <> 'part_of'"""


async def _cross_edges(conn: asyncpg.Connection) -> int:
    projects = {r[0] for r in await conn.fetch(
        "SELECT id FROM nodes WHERE kind = 'project' AND status = 'active'")}
    direct: dict[UUID, set[UUID]] = {}
    for r in await conn.fetch(_MEMBER_SQL):
        direct.setdefault(r["src_id"], set()).add(r["dst_id"])

    def sets(node: UUID) -> set[UUID]:
        base = direct.get(node, set()) | ({node} if node in projects else set())
        return base.union(*(direct.get(p, set()) for p in base))

    n = 0
    for r in await conn.fetch(_EDGE_SQL):
        if is_secret_kind(r["src_kind"]) or is_secret_kind(r["dst_kind"]) \
                or r["src_kind"] == "commit":
            continue
        a, b = sets(r["src_id"]), sets(r["dst_id"])
        n += bool(a and b and a.isdisjoint(b))
    return n


async def _counts(conn: asyncpg.Connection) -> dict[str, int]:
    q = {
        "projects": "SELECT count(*) FROM nodes WHERE kind = 'project'",
        "entities": "SELECT count(*) FROM nodes WHERE kind NOT IN ('project', 'commit')",
        "commits": "SELECT count(*) FROM nodes WHERE kind = 'commit'",
        "edges": "SELECT count(*) FROM edges",
        "events": "SELECT count(*) FROM events",
        "pushes": "SELECT count(*) FROM github_pushes",
        "pending_proposals": "SELECT count(*) FROM proposals WHERE status = 'pending'",
    }
    out = {k: await conn.fetchval(sql) for k, sql in q.items()}
    out["cross_edges"] = await _cross_edges(conn)
    return out


async def seed_demo(pool: asyncpg.Pool, *, now: datetime | None = None,
                    seed: int = DEFAULT_SEED,
                    webhook_enc_key: str | None = None) -> SeedSummary:
    """Seed an empty, migrated database. Deterministic in (now, seed): the
    same arguments give the same ids, titles, timestamps and proposals.
    webhook_enc_key: the Fernet key (OCELLIO_WEBHOOK_ENC_KEY) of the server
    that will show the data — see _webhook_key."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    async with pool.acquire() as conn:
        await assert_empty(conn)
    ops = build_plan(now, seed)
    clock = DemoClock(random.Random(seed ^ _ID_SALT), start=ops[0].at - timedelta(days=1))
    users_created = clock.now
    ex = _Executor(pool, clock, random.Random(seed))
    with minted_ids(clock), _no_curator_trigger(), _webhook_key(webhook_enc_key):
        await ex.setup()
        for op in ops:
            clock.set(op.at)
            await ex.run(op)
    async with pool.acquire() as conn, conn.transaction():
        await rebase_timestamps(conn, clock, proposal_decided=ex.decided,
                                push_received=ex.pushed, users_created=users_created)
        await _set_markers(conn, ex.users, now)
        await assert_nothing_after(conn, now)
        counts = await _counts(conn)
    projects = {p.key: str(ex.ids[p.key]) for p in V.PROJECTS}
    return SeedSummary(
        now=now, admin_id=ex.users["admin"], member_id=ex.users["member"],
        projects=projects, showcase_project_id=projects[V.HUB_PROJECT],
        showcase_entity_id=str(ex.ids[f"{V.HUB_PROJECT}.hub"]),
        secret_title=V.SECRET_TITLE, secret_id=str(ex.ids[f"{V.SECRET_PROJECT}.secret"]),
        secret_project_id=projects[V.SECRET_PROJECT],
        secret_neighbor_id=str(ex.ids[f"{V.SECRET_PROJECT}.secretcfg"]), counts=counts)


# --------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ocellio.ops.demo_seed",
        description="Seed an EMPTY local database with synthetic demo data.")
    parser.add_argument("--database-url", default=settings.database_url,
                        help="target DSN (default: OCELLIO_DATABASE_URL); host must be local")
    parser.add_argument("--i-know-this-is-local", action="store_true", dest="local_ok",
                        help="required: confirms the target is a throwaway local database")
    parser.add_argument("--now", type=datetime.fromisoformat, default=None,
                        help="virtual 'now' (ISO 8601 with offset); default: current time")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="RNG seed")
    return parser


async def _run_cli(dsn: str, now: datetime | None, seed: int) -> SeedSummary:
    pool = await make_pool(dsn)
    try:
        async with pool.acquire() as conn:
            await assert_empty(conn)
        await migrate(pool)
        return await seed_demo(pool, now=now, seed=seed)
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.local_ok:
        parser.error("refusing to seed without --i-know-this-is-local")
    try:
        assert_local_target(args.database_url)
        summary = asyncio.run(_run_cli(args.database_url, args.now, args.seed))
    except DemoTargetRefused as exc:
        parser.error(str(exc))
    print(f"demo seed written (now={summary.now.isoformat()}):")
    for name, n in summary.counts.items():
        print(f"  {name}: {n}")
    print(f"  showcase project: /projects/{summary.showcase_project_id}")
    print(f"  showcase entity:  /entities/{summary.showcase_entity_id}")


if __name__ == "__main__":
    main()
