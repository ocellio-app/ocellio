"""
ocellio.ops.canonicalize_scopes — backfill canonical credential scopes (F040).

ADR 2026-07-02 ("Token-Scopes sind kanonisch"): credentials carry canonical
context/kind names. New ones are canonicalized at creation
(create_personal_token, create_source); this module brings stored rows in
line — pre-F040 rows, and rows that drift later when an admin confirms a new
alias (those only after review, see below). It cannot be a SQL migration:
canonical_key (German fold, NFKD, Unicode isalnum, hash fallback) has no
exact SQL equivalent.

A run never widens a credential without a human looking at it:
- Surface normalization is applied: the stored value and its canonical value
  share a canonical_key ('ACME Labs' -> 'acme-labs').
- An alias redirect is only reported: the keys differ, because a label_aliases
  entry or a canonical_keys row bent by a curator alias maps the value to
  another one ('sneaky' -> 'prod', 'adr' -> 'decision'). Writing it would
  grant the credential read and write rights in the alias target (M3). The
  value stays verbatim and lands in the 'redirects' bucket (WARNING); only
  apply_redirects=True (CLI --apply --apply-redirects, after review) writes it.
- A stored [] is left alone and reported ('empty_lists', WARNING). Every
  path reads it as unrestricted, like NULL (task 16950805), so rewriting it
  would change nothing — but whoever stored [] may have meant "nothing", and
  an unrestricted credential nobody asked for needs a human to look at it.

Covered: personal_tokens, oauth_access_tokens, oauth_refresh_tokens,
oauth_auth_codes (scope_contexts/scope_kinds) and webhook_sources (plus
target_context). NULL scopes stay NULL; unknown values stay verbatim and are
only reported. One transaction per run; every UPDATE is guarded by the value
that was read (IS NOT DISTINCT FROM), and every change is written as an
auth_event of type token_scope_canonicalized plus a log line.

The app runs it with apply=True on every start, right after migrate()
(api._lifespan) — idempotent, so a start without drift changes nothing.
Manual use (dry run by default):

    python -m ocellio.ops.canonicalize_scopes
    python -m ocellio.ops.canonicalize_scopes --apply
    python -m ocellio.ops.canonicalize_scopes --apply --apply-redirects
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import uuid
from dataclasses import dataclass, field

import asyncpg

from ocellio.auth.auth_events import record_auth_event
from ocellio.auth.scope_canon import InvalidScopeValue, LabelScope, canonicalize_value
from ocellio.canon.canonical_key import canonical_key
from ocellio.canon.resolve import Hint
from ocellio.db.pool import make_pool

log = logging.getLogger("ocellio.ops.canonicalize_scopes")

EVENT_TYPE = "token_scope_canonicalized"
ACTOR = "system:canonicalize_scopes"
_REVIEW_HINT = "not applied — review, then rerun with --apply --apply-redirects"

Value = list[str] | str | None


@dataclass(frozen=True)
class _Table:
    name: str
    owner_column: str
    has_target_context: bool = False


# Fixed identifiers only — they are interpolated into SQL below.
_TABLES = (
    _Table("personal_tokens", "user_id"),
    _Table("oauth_access_tokens", "user_id"),
    _Table("oauth_refresh_tokens", "user_id"),
    _Table("oauth_auth_codes", "user_id"),
    _Table("webhook_sources", "created_by", has_target_context=True),
)
_LIST_COLUMNS: tuple[tuple[str, LabelScope], ...] = (
    ("scope_contexts", "context"), ("scope_kinds", "kind"))


@dataclass(frozen=True)
class Change:
    table: str
    row_id: str
    user_id: str | None
    before: dict[str, Value]
    after: dict[str, Value]


@dataclass(frozen=True)
class Note:
    table: str
    row_id: str
    message: str


@dataclass(frozen=True)
class Redirect:
    """A stored value that resolves under a DIFFERENT canonical_key."""
    table: str
    row_id: str
    column: str
    old: str
    new: str

    @property
    def message(self) -> str:
        return f"alias redirect {self.column} {self.old!r} -> {self.new!r}"


@dataclass(frozen=True)
class EmptyList:
    """A stored [] scope column, left as it is."""
    table: str
    row_id: str
    column: str

    @property
    def message(self) -> str:
        return (f"{self.column} is [] — unrestricted in every path, like NULL "
                "(task 16950805), left unchanged; if the credential was meant "
                "to be restricted, recreate it with an explicit list")


@dataclass
class Report:
    applied: bool
    redirects_applied: bool = False
    checked: int = 0
    changes: list[Change] = field(default_factory=list)
    unknown: list[Note] = field(default_factory=list)    # kept verbatim
    skipped: list[Note] = field(default_factory=list)    # blank/NULL entry, row untouched
    conflicts: list[Note] = field(default_factory=list)  # guard missed, row untouched
    drift: list[Note] = field(default_factory=list)      # old value still on nodes
    redirects: list[Redirect] = field(default_factory=list)  # written only if redirects_applied
    empty_lists: list[EmptyList] = field(default_factory=list)  # column untouched


@dataclass
class _Mapped:
    """What one row would become, before anything is written."""
    after: dict[str, Value] = field(default_factory=dict)
    hints: list[Hint] = field(default_factory=list)
    redirects: list[tuple[str, str, str]] = field(default_factory=list)  # column, old, new
    empty: list[str] = field(default_factory=list)                       # columns holding []


async def run(conn_or_pool: asyncpg.Pool | asyncpg.Connection, *, apply: bool,
              apply_redirects: bool = False) -> Report:
    """Canonicalize every stored credential scope; write only when *apply*.

    Alias redirects are written only with *apply_redirects* as well — after a
    human reviewed the report. The app start never passes it."""
    if apply_redirects and not apply:
        raise ValueError("apply_redirects requires apply")
    if isinstance(conn_or_pool, asyncpg.Pool):
        async with conn_or_pool.acquire() as conn:
            return await _run(conn, apply=apply, apply_redirects=apply_redirects)
    return await _run(conn_or_pool, apply=apply, apply_redirects=apply_redirects)


async def _run(conn: asyncpg.Connection, *, apply: bool, apply_redirects: bool) -> Report:
    report = Report(applied=apply, redirects_applied=apply_redirects)
    async with conn.transaction(readonly=not apply):
        if apply:
            # Two starting containers (deploy overlap) serialize here; the
            # second one then finds canonical rows and changes nothing.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('ocellio_canonicalize_scopes'))")
        for table in _TABLES:
            await _process_table(conn, table, report)
    # WARNING, not INFO: the app has no logging config, so INFO never reaches
    # the container log — and the start log must show that this ran.
    log.warning(
        "token scope canonicalization (%s): checked=%d changed=%d unknown_values=%d "
        "skipped=%d conflicts=%d drift=%d redirects=%d empty_lists=%d",
        _mode(report), report.checked, len(report.changes), len(report.unknown),
        len(report.skipped), len(report.conflicts), len(report.drift),
        len(report.redirects), len(report.empty_lists))
    return report


async def _process_table(conn: asyncpg.Connection, table: _Table, report: Report) -> None:
    columns = [c for c, _ in _LIST_COLUMNS]
    if table.has_target_context:
        columns.append("target_context")
        where = ""  # target_context is NOT NULL, so every source row is checked
    else:
        where = "WHERE scope_contexts IS NOT NULL OR scope_kinds IS NOT NULL"
    rows = await conn.fetch(
        f"SELECT id, {table.owner_column} AS owner, {', '.join(columns)} "
        f"FROM {table.name} {where} ORDER BY id")
    for row in rows:
        report.checked += 1
        await _process_row(conn, table, row, columns, report)


async def _process_row(conn: asyncpg.Connection, table: _Table, row: asyncpg.Record,
                       columns: list[str], report: Report) -> None:
    row_id = str(row["id"])
    before: dict[str, Value] = {c: row[c] for c in columns}
    try:
        mapped = await _canonical(conn, table, row, report.redirects_applied)
    except InvalidScopeValue as exc:
        # Never drop the blank/NULL entry (a restricted list could become [] =
        # unrestricted) and never fail the start over one bad row: keep it,
        # warn, and let a human revoke or recreate the credential.
        _note(report.skipped, table.name, row_id, f"left unchanged: {exc}")
        return
    _report_findings(table.name, row_id, mapped, report)
    after = mapped.after
    if after == before:
        return
    change = Change(table.name, row_id,
                    str(row["owner"]) if row["owner"] is not None else None, before, after)
    if report.applied and not await _update(conn, table, row["id"], before, after):
        _note(report.conflicts, table.name, row_id,
              "row changed while canonicalizing — left unchanged, rerun to retry")
        return
    report.changes.append(change)
    log.warning("%s %s %s: %s -> %s", _mode(report), table.name, row_id,
                _changed(before, after), _changed(after, before))
    await _check_drift(conn, change, report)
    if report.applied:
        applied_redirects = ([{"column": c, "old": o, "new": n} for c, o, n in mapped.redirects]
                             if report.redirects_applied else [])
        await record_auth_event(
            conn, event_type=EVENT_TYPE, user_id=change.user_id, actor=ACTOR,
            source="ops", detail={"table": table.name, "row_id": row_id,
                                  "before": before, "after": after,
                                  "redirects": applied_redirects})


def _report_findings(table: str, row_id: str, mapped: _Mapped, report: Report) -> None:
    for hint in mapped.hints:
        if hint.kind in ("near_match", "new_value"):
            note = Note(table, row_id, _describe_unknown(hint))
            report.unknown.append(note)
            # INFO on purpose: an unknown value is legitimate (a token for a
            # context without nodes yet) and stays unknown on every start, so
            # WARNING would repeat the same lines in every start log. The
            # summary counts them (unknown_values=); the details are in the
            # CLI dry run.
            log.info("%s %s: %s", note.table, note.row_id, note.message)
    # Redirects and empty lists need a human, so they stay on WARNING (with
    # table and id) on every start until someone resolved them.
    for column in mapped.empty:
        empty = EmptyList(table, row_id, column)
        report.empty_lists.append(empty)
        log.warning("%s %s: %s", table, row_id, empty.message)
    for column, old, new in mapped.redirects:
        redirect = Redirect(table, row_id, column, old, new)
        report.redirects.append(redirect)
        log.warning("%s %s: %s — %s", table, row_id, redirect.message,
                    "applied after review (--apply-redirects)"
                    if report.redirects_applied else _REVIEW_HINT)


async def _canonical(conn: asyncpg.Connection, table: _Table, row: asyncpg.Record,
                     apply_redirects: bool) -> _Mapped:
    mapped = _Mapped()
    for column, label_scope in _LIST_COLUMNS:
        stored = row[column]
        if stored is not None and not stored:
            mapped.empty.append(column)
            mapped.after[column] = stored
            continue
        mapped.after[column] = await _canonical_list(
            conn, label_scope, column, stored, mapped, apply_redirects)
    if table.has_target_context:
        mapped.after["target_context"] = await _canonical_one(
            conn, "context", "target_context", row["target_context"], mapped,
            apply_redirects)
    return mapped


async def _canonical_list(conn: asyncpg.Connection, label_scope: LabelScope, column: str,
                          values: list[str] | None, mapped: _Mapped,
                          apply_redirects: bool) -> list[str] | None:
    if values is None:
        return None
    result: list[str] = []
    for value in values:
        canonical = await _canonical_one(
            conn, label_scope, column, value, mapped, apply_redirects)
        # Stable dedup after mapping: a non-empty list never becomes empty.
        if canonical not in result:
            result.append(canonical)
    return result


async def _canonical_one(conn: asyncpg.Connection, label_scope: LabelScope, column: str,
                         value: str, mapped: _Mapped, apply_redirects: bool) -> str:
    """The value to store: the canonical one for a surface variant; for an
    alias redirect the stored one, unless redirects are applied."""
    canonical, hints = await canonicalize_value(conn, label_scope, value)
    mapped.hints.extend(hints)
    if canonical_key(value) == canonical_key(canonical):
        return canonical
    mapped.redirects.append((column, value, canonical))
    return canonical if apply_redirects else value


async def _check_drift(conn: asyncpg.Connection, change: Change, report: Report) -> None:
    """Warn when a value mapped away is still carried by active nodes: kind
    aliases redirect forward only (curator/apply.py), so those nodes keep the
    old value and the credential no longer matches them."""
    namespaces: dict[str, LabelScope] = dict(_LIST_COLUMNS)
    namespaces["target_context"] = "context"
    for column, after_value in change.after.items():
        new = _as_list(after_value)
        for old in _as_list(change.before[column]):
            if old in new:
                continue
            # namespace is 'context' | 'kind' — both are nodes columns.
            count = await conn.fetchval(
                f"SELECT count(*) FROM nodes WHERE status = 'active' "
                f"AND {namespaces[column]} = $1", old)
            if count:
                _note(report.drift, change.table, change.row_id,
                      f"alias drift: {column} value {old!r} still has {count} active "
                      "node(s); the credential no longer matches them")


async def _update(conn: asyncpg.Connection, table: _Table, row_id: uuid.UUID,
                  before: dict[str, Value], after: dict[str, Value]) -> bool:
    columns = list(after)
    n = len(columns)
    sets = ", ".join(f"{c} = ${i + 2}" for i, c in enumerate(columns))
    guards = " AND ".join(
        f"{c} IS NOT DISTINCT FROM ${i + 2 + n}" for i, c in enumerate(columns))
    status = await conn.execute(
        f"UPDATE {table.name} SET {sets} WHERE id = $1 AND {guards}",
        row_id, *(after[c] for c in columns), *(before[c] for c in columns))
    return status == "UPDATE 1"


def _note(bucket: list[Note], table: str, row_id: str, message: str) -> None:
    note = Note(table, row_id, message)
    bucket.append(note)
    log.warning("%s %s: %s", note.table, note.row_id, note.message)


def _describe_unknown(hint: Hint) -> str:
    text = f"{hint.field} {hint.surface!r} kept verbatim ({hint.kind})"
    return f"{text}, similar: {hint.suggestion!r}" if hint.suggestion else text


def _as_list(value: Value) -> list[str]:
    if value is None:
        return []
    return [value] if isinstance(value, str) else value


def _changed(side: dict[str, Value], other: dict[str, Value]) -> dict[str, Value]:
    return {c: v for c, v in side.items() if other[c] != v}


def _mode(report: Report) -> str:
    return "apply" if report.applied else "dry-run"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ocellio.ops.canonicalize_scopes",
        description="Canonicalize stored token/webhook scopes (dry run by default).")
    parser.add_argument("--apply", action="store_true",
                        help="write the changes (default: only report them)")
    parser.add_argument("--apply-redirects", action="store_true",
                        help="with --apply: also write the alias redirects of the "
                             "report — review them first; the app start never does")
    return parser


async def run_cli(*, apply: bool, apply_redirects: bool = False) -> Report:
    pool = await make_pool()
    try:
        return await run(pool, apply=apply, apply_redirects=apply_redirects)
    finally:
        await pool.close()


def format_report(report: Report) -> str:
    lines = [f"[{_mode(report)}] checked {report.checked} row(s), "
             f"{len(report.changes)} change(s)"]
    for change in report.changes:
        lines.append(f"  {change.table} {change.row_id} (owner {change.user_id or '-'})")
        for column, after in _changed(change.after, change.before).items():
            lines.append(f"    {column} {change.before[column]!r} -> {after!r}")
    sections: tuple[tuple[str, list[Note] | list[Redirect] | list[EmptyList]], ...] = (
        ("alias redirects", report.redirects), ("empty lists", report.empty_lists),
        ("unknown values", report.unknown), ("skipped", report.skipped),
        ("conflicts", report.conflicts), ("drift", report.drift))
    for title, notes in sections:
        if notes:
            lines.append(f"{title}:")
            lines.extend(f"  {n.table} {n.row_id}: {n.message}" for n in notes)
    if report.redirects and not report.redirects_applied:
        lines.append(f"alias redirects {_REVIEW_HINT}")
    if not report.applied and report.changes:
        lines.append("nothing written — rerun with --apply")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.apply_redirects and not args.apply:
        parser.error("--apply-redirects requires --apply")
    # The report printed below already lists every change and finding. The
    # WARNING lines this module logs for the start log would print it a second
    # time on stderr (logging's last-resort handler — the CLI configures no
    # logging), so they are muted for the run.
    previous_level = log.level
    log.setLevel(logging.ERROR)
    try:
        report = asyncio.run(run_cli(apply=args.apply,
                                     apply_redirects=args.apply_redirects))
    finally:
        log.setLevel(previous_level)
    print(format_report(report))


if __name__ == "__main__":
    main()
