"""
ocellio.ops.demo_plan — the demo scenario as a chronological list of ops.

Pure planning, no database: build_plan(now, rng) turns the vocabulary into
intents (who does what, roughly when), sorts them by time and then resolves
each intent against the state the earlier ones left behind — so an update
only ever hits an entity that exists and is still active, a revert only ever
targets the latest event of its edge, a merge only a pair that was never
touched by random ops. The executor (demo_seed) replays the ops through the
real write paths in exactly this order.

Keys are symbolic ("puls.7", "e42", "prop3"); the executor maps them to the
ids minted at write time.
"""
from __future__ import annotations

import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from ocellio.ops import demo_vocab as V

HISTORY_DAYS = 60
WINDOW_DAYS = 14
ORPHANS = 24


@dataclass(frozen=True)
class Op:
    at: datetime
    action: str
    data: dict


@dataclass
class _Entity:
    key: str
    kind: str
    project: str | None
    context: str
    created: datetime
    title: str
    body: str
    props: dict
    status: str = "active"          # active | archived | merged
    last: str = "created"           # latest node event: created | updated | reverted
    locked: bool = False            # never picked by random intents
    # (body, props) before the latest update — what a revert restores
    # (core/revert.py puts the full pre-image back).
    pre: tuple[str, dict] | None = None


@dataclass
class _Edge:
    key: str
    src: str
    dst: str
    created: datetime
    origin: str = "link"            # link | curator
    state: str = "active"           # active | invalidated | reverted


@dataclass
class _Plan:
    now: datetime
    rng: random.Random
    ops: list[Op] = field(default_factory=list)
    entities: dict[str, _Entity] = field(default_factory=dict)
    edges: dict[str, _Edge] = field(default_factory=dict)
    members: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    pairs: set[frozenset[str]] = field(default_factory=set)      # linked or proposed
    specs: dict[str, list[str]] = field(default_factory=dict)    # project → kinds to draw
    used_titles: set[str] = field(default_factory=set)
    auto_links: list[tuple[str, str]] = field(default_factory=list)  # (proposal, edge)
    counter: int = 0


def _next(plan: _Plan, prefix: str) -> str:
    plan.counter += 1
    return f"{prefix}{plan.counter}"


def _actor(plan: _Plan) -> str:
    return "admin" if plan.rng.random() < 0.7 else "member"


# ---------------------------------------------------------------- content helpers

def _title(plan: _Plan, kind: str, topics: tuple[str, ...]) -> tuple[str, str]:
    """Unused (title, topic) for kind; title templates × topics in random order."""
    combos = [(tpl, t) for tpl in V.KIND_TITLES[kind] for t in topics]
    plan.rng.shuffle(combos)
    for tpl, topic in combos:
        title = tpl.format(t=topic, T=topic.upper())
        if title not in plan.used_titles:
            plan.used_titles.add(title)
            return title, topic
    tpl, topic = combos[0]
    title = f"{tpl.format(t=topic)} ({len(plan.used_titles)})"
    plan.used_titles.add(title)
    return title, topic


def _body(plan: _Plan, kind: str, topic: str) -> str:
    points = plan.rng.sample(V.BODY_POINTS, 3)
    lines = [V.BODY_OPENERS[kind].format(t=topic), ""]
    lines += [f"- {p}" for p in points]
    return "\n".join(lines)


def _props(plan: _Plan, kind: str, topic: str, *, in_window: bool) -> dict:
    rng = plan.rng
    if kind == "task":
        states = (("open", 60), ("in_progress", 30), ("blocked", 10)) if in_window else \
            (("done", 35), ("closed", 20), ("open", 25), ("in_progress", 10), ("blocked", 10))
        status = rng.choices([s for s, _ in states], [w for _, w in states])[0]
        return {"status": status, "priority": rng.choice(("P1", "P2", "P2", "P3"))}
    if kind == "decision":
        return {"status": "proposed" if in_window and rng.random() < 0.5 else "accepted"}
    if kind == "fact" and rng.random() < 0.5:
        return {"severity": rng.choice(("low", "medium", "high"))}
    if kind == "document":
        return {"doc_type": rng.choice(("runbook", "design", "protokoll"))}
    if kind == "config":
        slug = "".join(c for c in topic.upper() if c.isalpha())[:12]
        return {"env": f"DEMO_{slug}", "default": str(rng.choice((30, 60, 300, 900)))}
    if kind == "note":
        return {"source": f"https://docs.example.test/{rng.randrange(1000, 9999)}"}
    return {}


def _entity_kinds(plan: _Plan, n: int) -> list[str]:
    kinds = list(V.KIND_WEIGHTS)
    weights = [V.KIND_WEIGHTS[k] for k in kinds]
    return [plan.rng.choices(kinds, weights)[0] for _ in range(n)]


# ----------------------------------------------------------------------- state

def _active(plan: _Plan, key: str, *, before: datetime, allow_locked: bool = False) -> bool:
    e = plan.entities[key]
    return e.status == "active" and e.created < before and (allow_locked or not e.locked)


def _pick(plan: _Plan, keys: list[str], at: datetime, **kw) -> str | None:
    pool = [k for k in keys if _active(plan, k, before=at - timedelta(minutes=10), **kw)]
    return plan.rng.choice(pool) if pool else None


def _relation(src: _Entity, dst: _Entity) -> str:
    return V.RELATIONS.get((src.kind, dst.kind), "mentions")


def _emit(plan: _Plan, at: datetime, action: str, **data) -> None:
    plan.ops.append(Op(at, action, data))


def _add_edge(plan: _Plan, at: datetime, src: str, dst: str, origin: str = "link") -> str:
    key = _next(plan, "e")
    plan.edges[key] = _Edge(key, src, dst, at, origin)
    plan.pairs.add(frozenset((src, dst)))
    return key


def _new_entity(plan: _Plan, at: datetime, *, key: str, kind: str, project: str | None,
                context: str, title: str, body: str, props: dict,
                locked: bool = False) -> _Entity:
    e = _Entity(key, kind, project, context, at, title, body, props, locked=locked)
    plan.entities[key] = e
    if project is not None:
        plan.members[project].append(key)
    return e


def _top(project: str | None) -> str | None:
    spec = next((p for p in V.PROJECTS if p.key == project), None)
    return spec.parent or spec.key if spec else None


# -------------------------------------------------------------------- handlers

def _do_project(plan: _Plan, at: datetime, spec: V.ProjectSpec) -> None:
    props = {"status": "active"}
    if spec.repo:
        props["github_repo"] = spec.repo
    body = _body(plan, "project", spec.title)
    _new_entity(plan, at, key=spec.key, kind="project", project=None, context=spec.context,
                title=spec.title, body=body, props=props, locked=True)
    _emit(plan, at, "project", key=spec.key, title=spec.title, context=spec.context,
          body=body, properties=props, parent=spec.parent, actor="admin")


def _do_entity(plan: _Plan, at: datetime, project: str | None, *, in_window: bool) -> None:
    rng = plan.rng
    if project is None:
        kind = rng.choice(("note", "concept", "inbox_item", "fact", "document"))
        topics, context = V.ORPHAN_TOPICS, rng.choice(("dev", "lab", "clients"))
    else:
        spec = next(p for p in V.PROJECTS if p.key == project)
        kind, topics, context = plan.specs[project].pop(0), spec.topics, spec.context
    title, topic = _title(plan, kind, topics)
    key = f"{project or 'orphan'}.{_next(plan, '')}"
    body, props = _body(plan, kind, topic), _props(plan, kind, topic, in_window=in_window)
    e = _new_entity(plan, at, key=key, kind=kind, project=project, context=context,
                    title=title, body=body, props=props)
    links: list[tuple[str, str, str]] = []
    if project is not None and rng.random() < 0.55:
        hub = f"{V.HUB_PROJECT}.hub"
        target = hub if (project == V.HUB_PROJECT and in_window and rng.random() < 0.45
                         and kind in ("task", "document", "decision", "fact")) else \
            _pick(plan, [k for k in plan.members[project] if k != key], at)
        if target is not None:
            rel = _relation(e, plan.entities[target])
            links.append((_add_edge(plan, at, key, target), target, rel))
    _emit(plan, at, "entity", key=key, kind=kind, title=title, body=body, properties=props,
          context=context, project=project, links=links, actor=_actor(plan))


def _do_fixed(plan: _Plan, at: datetime, *, key: str, kind: str, project: str,
              title: str, body: str, props: dict, locked: bool) -> None:
    spec = next(p for p in V.PROJECTS if p.key == project)
    plan.used_titles.add(title)
    _new_entity(plan, at, key=key, kind=kind, project=project, context=spec.context,
                title=title, body=body, props=props, locked=locked)
    _emit(plan, at, "entity", key=key, kind=kind, title=title, body=body, properties=props,
          context=spec.context, project=project, links=[], actor="admin")


def _do_update(plan: _Plan, at: datetime, project: str) -> None:
    key = _pick(plan, [k for k in plan.members[project]
                       if plan.entities[k].kind != "commit"], at)
    if key is None:
        return
    e, rng = plan.entities[key], plan.rng
    note = f"{rng.choice(V.UPDATE_NOTES)} ({at:%d.%m.})."
    e.pre = (e.body, dict(e.props))
    if e.kind == "task" and e.props.get("status") in V.TASK_FLOW:
        patch = {"status": V.TASK_FLOW[e.props["status"]]}
        e.props = {**e.props, **patch}
        _emit(plan, at, "update", key=key, properties_patch=patch, actor=_actor(plan))
    elif e.kind == "decision" and e.props.get("status") == "proposed":
        e.props = {**e.props, "status": "accepted"}
        _emit(plan, at, "update", key=key, properties_patch={"status": "accepted"},
              actor=_actor(plan))
    else:
        e.body = f"{e.body}\n\n{note}"
        _emit(plan, at, "update", key=key, body=e.body, actor=_actor(plan))
    e.last = "updated"


def _do_link(plan: _Plan, at: datetime, project: str, *, cross: bool) -> None:
    rng = plan.rng
    src = _pick(plan, plan.members[project], at)
    if src is None:
        return
    if cross:
        others = [p.key for p in V.PROJECTS if p.key != project]
        same_top = [p for p in others if _top(p) == _top(project)]
        pool_projects = same_top if same_top and rng.random() < 0.2 else \
            [p for p in others if _top(p) != _top(project)]
        candidates = [k for p in pool_projects for k in plan.members[p]]
    else:
        candidates = [k for k in plan.members[project] if k != src]
    candidates = [k for k in candidates if frozenset((src, k)) not in plan.pairs]
    dst = _pick(plan, candidates, at)
    if dst is None:
        return
    rel = _relation(plan.entities[src], plan.entities[dst])
    key = _add_edge(plan, at, src, dst)
    _emit(plan, at, "link", key=key, src=src, dst=dst, relation=rel,
          context=plan.entities[src].context, actor=_actor(plan))


def _do_invalidate(plan: _Plan, at: datetime) -> None:
    pool = sorted(k for k, g in plan.edges.items()
                  if g.origin == "link" and g.state == "active"
                  and g.created < at - timedelta(hours=12))
    if pool:
        key = plan.rng.choice(pool)
        plan.edges[key].state = "invalidated"
        _emit(plan, at, "invalidate", edge=key, actor=_actor(plan))


def _do_revert_edge(plan: _Plan, at: datetime) -> None:
    pool = sorted(k for k, g in plan.edges.items()
                  if g.origin == "link" and g.state == "active"
                  and at - timedelta(days=2) < g.created < at - timedelta(minutes=10))
    if pool:
        key = plan.rng.choice(pool)
        plan.edges[key].state = "reverted"
        _emit(plan, at, "revert_edge", edge=key, actor="admin")


def _do_archive(plan: _Plan, at: datetime) -> None:
    hot = [p.key for p in V.PROJECTS if p.profile in ("hot", "warm")]
    pool = [k for p in hot for k in plan.members[p]
            if plan.entities[k].kind in ("note", "inbox_item", "fact", "concept")]
    key = _pick(plan, pool, at - timedelta(days=1))
    if key is not None:
        plan.entities[key].status = "archived"
        _emit(plan, at, "archive", key=key, actor=_actor(plan))


def _do_revert_update(plan: _Plan, at: datetime) -> None:
    pool = sorted(k for k, e in plan.entities.items()
                  if e.status == "active" and e.last == "updated" and not e.locked)
    if pool:
        key = plan.rng.choice(pool)
        e = plan.entities[key]
        e.body, e.props = e.pre
        e.pre, e.last = None, "reverted"
        _emit(plan, at, "revert_update", key=key, actor="admin")


def _do_link_proposal(plan: _Plan, at: datetime) -> None:
    """A link the curator auto-applies. Prod defaults (settings.py) apply a
    candidate at/above 0.80 at once and drop one below it — no link proposal
    is ever left pending, so the plan draws only from the auto band."""
    rng = plan.rng
    active = [p.key for p in V.PROJECTS if p.profile != "dormant"]
    a_project = rng.choice(active)
    b_project = a_project if rng.random() < 0.6 else rng.choice(active)
    src = _pick(plan, plan.members[a_project], at)
    cand = [k for k in plan.members[b_project]
            if k != src and frozenset((src, k)) not in plan.pairs]
    dst = _pick(plan, cand, at) if src else None
    if src is None or dst is None:
        return
    # The linker orients by id: smaller uuid7 = src, i.e. the older node.
    if plan.entities[dst].created < plan.entities[src].created:
        src, dst = dst, src
    key = _next(plan, "prop")
    conf = round(rng.uniform(0.81, 0.96), 3)
    edge = _add_edge(plan, at, src, dst, origin="curator")
    plan.auto_links.append((key, edge))
    _emit(plan, at, "link_proposal", key=key, src=src, dst=dst, confidence=conf,
          edge=edge, context=plan.entities[src].context,
          src_title=plan.entities[src].title, dst_title=plan.entities[dst].title)


def _do_proposal_revert(plan: _Plan, at: datetime) -> None:
    for key, edge_key in plan.auto_links:
        edge = plan.edges[edge_key]
        if edge.state == "active" and edge.created < at - timedelta(hours=6):
            edge.state = "reverted"
            _emit(plan, at, "proposal_revert", proposal=key, actor="admin")
            return


def _do_push(plan: _Plan, at: datetime, spec: V.ProjectSpec, n: int, *, bogus: bool) -> None:
    rng = plan.rng
    branch = "main" if rng.random() < 0.75 else f"feat/{rng.choice(spec.topics).lower()}"
    refs_pool = [k for k in plan.members[spec.key]
                 if plan.entities[k].kind in ("task", "decision")]
    commits = []
    for i in range(n):
        topic = rng.choice(spec.topics)
        subject = rng.choice(V.COMMIT_SUBJECTS).format(t=topic)
        ref = _pick(plan, refs_pool, at, allow_locked=True) if rng.random() < 0.6 else None
        author = rng.choice(V.AUTHORS)
        commits.append({"sha": f"{rng.getrandbits(160):040x}", "subject": subject,
                        "ref": ref, "bogus_ref": bogus and i == n - 1,
                        "author": author,
                        "at": at - timedelta(minutes=7 * (n - i))})
    _emit(plan, at, "push", project=spec.key, repo=spec.repo, branch=branch,
          commits=commits, before=f"{rng.getrandbits(160):040x}",
          delivery=f"demo-{rng.getrandbits(64):016x}")


# ---------------------------------------------------------------------- timing

def _day_start(plan: _Plan, days_back: int) -> datetime:
    d = (plan.now - timedelta(days=days_back)).date()
    return datetime.combine(d, time(0), tzinfo=plan.now.tzinfo)


def _window_time(plan: _Plan, *, recent_bias: bool, min_back: int = 0) -> datetime:
    """A moment inside the 14-day window, working hours, never later than
    50 minutes before now. recent_bias weights the last days (hot projects)."""
    rng = plan.rng
    days = list(range(min_back, WINDOW_DAYS))
    weights = [(WINDOW_DAYS - d) if recent_bias else 1 for d in days]
    for _ in range(20):
        back = rng.choices(days, weights)[0]
        at = _day_start(plan, back) + timedelta(minutes=rng.randrange(6 * 60, 21 * 60))
        if at <= plan.now - timedelta(minutes=50):
            return at
    return plan.now - timedelta(minutes=rng.randrange(50, 180))


def _history_time(plan: _Plan, after: datetime) -> datetime:
    end = plan.now - timedelta(days=WINDOW_DAYS + 1)
    span = max(3600, int((end - after).total_seconds()))
    return after + timedelta(seconds=plan.rng.randrange(3600, span))


# ------------------------------------------------------------------ the scenario

def _fixed_intents(plan: _Plan, add, created: dict[str, datetime]) -> None:
    """Hub decision, the one secret (+ a config that depends on it), the
    near-duplicate pairs behind the merge proposals."""
    rng = plan.rng
    hub_at = created[V.HUB_PROJECT] + timedelta(hours=2)
    add(hub_at, _do_fixed, key=f"{V.HUB_PROJECT}.hub", kind="decision",
        project=V.HUB_PROJECT, title=V.HUB_TITLE,
        body=_body(plan, "decision", "Puls") + "\n\n" + V.HUB_BODY,
        props={"status": "accepted"}, locked=False)
    sec_at = created[V.SECRET_PROJECT] + timedelta(hours=3)
    secret, cfg = f"{V.SECRET_PROJECT}.secret", f"{V.SECRET_PROJECT}.secretcfg"
    add(sec_at, _do_fixed, key=secret, kind="secret", project=V.SECRET_PROJECT,
        title=V.SECRET_TITLE, body=V.SECRET_BODY, props={}, locked=True)
    add(sec_at + timedelta(hours=1), _do_fixed, key=cfg, kind="config",
        project=V.SECRET_PROJECT, title="Config signature check",
        body=_body(plan, "config", "signature check"),
        props={"env": "DEMO_SIGNING_KEY_REF", "default": "vault"}, locked=True)
    add(sec_at + timedelta(hours=2), _do_secret_link, src=cfg, dst=secret)
    add(_window_time(plan, recent_bias=False, min_back=3), _do_secret_update, key=secret)
    for idx, (project, old, new) in enumerate(V.DUPLICATES):
        a, b = f"dup{idx}.a", f"dup{idx}.b"
        old_at = _history_time(plan, created[project])
        new_at = _window_time(plan, recent_bias=False, min_back=5)
        body = _body(plan, "concept", old.split()[0])
        add(old_at, _do_fixed, key=a, kind="concept", project=project, title=old,
            body=body, props={}, locked=True)
        add(new_at, _do_fixed, key=b, kind="concept", project=project, title=new,
            body=body, props={}, locked=True)
        add(new_at + timedelta(hours=rng.randrange(6, 30)), _do_merge, into=a, merged=b,
            approve=idx == 0, confidence=round(rng.uniform(0.86, 0.97), 3))


def _do_secret_link(plan: _Plan, at: datetime, *, src: str, dst: str) -> None:
    key = _next(plan, "e")
    plan.edges[key] = _Edge(key, src, dst, at, origin="fixed")
    plan.pairs.add(frozenset((src, dst)))
    _emit(plan, at, "link", key=key, src=src, dst=dst, relation="depends_on",
          context=plan.entities[src].context, actor="admin")


def _do_secret_update(plan: _Plan, at: datetime, *, key: str) -> None:
    e = plan.entities[key]
    e.body = f"{e.body}\n\nRotation scheduled ({at:%d %b})."
    _emit(plan, at, "update", key=key, body=e.body, actor="admin")


def _do_merge(plan: _Plan, at: datetime, *, into: str, merged: str, approve: bool,
              confidence: float) -> None:
    if approve:
        plan.entities[merged].status = "merged"
    plan.pairs.add(frozenset((into, merged)))
    _emit(plan, at, "merge_proposal", into=into, merged=merged, approve=approve,
          confidence=confidence, context=plan.entities[into].context,
          into_title=plan.entities[into].title, merged_title=plan.entities[merged].title)


def _do_promotion(plan: _Plan, at: datetime, *, approve: bool) -> None:
    _emit(plan, at, "promotion_scan", approve=approve)


def _project_intents(plan: _Plan, add, created: dict[str, datetime]) -> None:
    rng = plan.rng
    for spec in V.PROJECTS:
        n, share, updates, links, crosses = V.PROFILES[spec.profile]
        n_window = round(n * share)
        hot = spec.profile == "hot"
        plan.specs[spec.key] = _entity_kinds(plan, n)
        for _ in range(n - n_window):
            add(_history_time(plan, created[spec.key]), _do_entity, project=spec.key,
                in_window=False)
        for _ in range(n_window):
            add(_window_time(plan, recent_bias=hot), _do_entity, project=spec.key,
                in_window=True)
        n_updates = rng.randint(1, 3) if spec.profile == "quiet" else updates
        for _ in range(n_updates):
            add(_window_time(plan, recent_bias=hot), _do_update, project=spec.key)
        for _ in range(links):
            add(_window_time(plan, recent_bias=hot), _do_link, project=spec.key, cross=False)
        for _ in range(crosses):
            add(_window_time(plan, recent_bias=hot), _do_link, project=spec.key, cross=True)
        if spec.repo:
            for i in range(5 if hot else 2):
                add(_window_time(plan, recent_bias=hot), _do_push, spec=spec,
                    n=rng.randint(1, 4), bogus=spec.key == V.SECRET_PROJECT and i == 0)


def _global_intents(plan: _Plan, add, start: datetime) -> None:
    rng, now = plan.rng, plan.now
    moving = [p.key for p in V.PROJECTS if p.profile in ("hot", "warm")]
    for i in range(ORPHANS):
        at = _history_time(plan, start + timedelta(days=1)) if i % 2 else \
            _window_time(plan, recent_bias=False)
        add(at, _do_entity, project=None, in_window=not i % 2)
    for _ in range(8):
        add(_history_time(plan, start + timedelta(days=28)), _do_link,
            project=rng.choice(moving), cross=True)
    add(now - timedelta(days=WINDOW_DAYS, hours=18), _do_promotion, approve=True)
    add(_day_start(plan, 2) + timedelta(hours=9), _do_promotion, approve=False)
    for back in range(WINDOW_DAYS):          # at least one change on every day
        at = min(_day_start(plan, back) + timedelta(minutes=rng.randrange(480, 1080)),
                 now - timedelta(minutes=rng.randrange(60, 120)))
        add(at, _do_update, project=rng.choice(moving))
    for handler, n in ((_do_invalidate, 6), (_do_revert_edge, 4), (_do_archive, 3),
                       (_do_revert_update, 2)):
        for _ in range(n):
            add(_window_time(plan, recent_bias=False), handler)
    for _ in range(8):
        add(_window_time(plan, recent_bias=False, min_back=1), _do_link_proposal)
    add(_day_start(plan, 1) + timedelta(hours=15), _do_proposal_revert)


def build_plan(now: datetime, seed: int) -> list[Op]:
    """The whole scenario, chronological. Deterministic in (now, seed)."""
    plan = _Plan(now=now, rng=random.Random(seed))
    intents: list[tuple[datetime, int, object, dict]] = []

    def add(at: datetime, handler, **kwargs) -> None:
        intents.append((at, len(intents), handler, kwargs))

    start = now - timedelta(days=HISTORY_DAYS)
    ordered = [p for p in V.PROJECTS if p.parent is None] + \
        [p for p in V.PROJECTS if p.parent is not None]
    created: dict[str, datetime] = {}
    for i, spec in enumerate(ordered):
        created[spec.key] = start + timedelta(hours=34 * i, minutes=plan.rng.randrange(600))
        add(created[spec.key], _do_project, spec=spec)
    _fixed_intents(plan, add, created)
    _project_intents(plan, add, created)
    _global_intents(plan, add, start)

    last = start - timedelta(days=1)
    for at, _, handler, kwargs in sorted(intents, key=lambda i: (i[0], i[1])):
        at = max(at, last + timedelta(seconds=1))    # strictly increasing instants
        last = at
        handler(plan, at, **kwargs)
    return plan.ops
