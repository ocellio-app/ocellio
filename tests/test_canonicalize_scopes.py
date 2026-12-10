"""F040 — backfill: canonicalize stored credential scopes.

Rows are written with raw SQL on purpose (past create_personal_token /
create_source) — that is exactly how pre-F040 rows look.

The start run (apply=True) may never widen a credential without a human
looking at it: it applies surface normalization only (same canonical_key),
reports alias redirects and stored empty lists, and leaves those rows as
they are. Redirects are applied only with apply_redirects=True (CLI
--apply --apply-redirects).
"""
from __future__ import annotations

import json
import logging
import uuid

import pytest

from ocellio.auth.auth_events import EVENT_TYPES
from ocellio.auth.scope import Scope
from ocellio.auth.users import create_personal_token, create_user
from ocellio.canon.registry import register_value
from ocellio.ops import canonicalize_scopes as cs
from ocellio.settings import settings

_OAUTH_TABLES = ("oauth_access_tokens", "oauth_refresh_tokens", "oauth_auth_codes")


async def _user(conn) -> str:
    return (await create_user(conn, name="Owner", is_admin=False))["id"]


async def _mint(conn, user_id: str, *, contexts=None, kinds=None) -> str:
    """A token minted through the production path (canonicalized at creation)."""
    row = await create_personal_token(
        conn, user_id=user_id, token_hash=uuid.uuid4().hex,
        scope=Scope(permission="write", contexts=contexts, kinds=kinds), label="f040")
    return str(row["id"])


async def _alias(conn, scope: str, surface: str, canonical: str) -> None:
    await conn.execute(
        "INSERT INTO label_aliases (scope, surface_form, canonical) VALUES ($1, $2, $3)",
        scope, surface, canonical)


def _redirects(report) -> list[tuple]:
    return [(r.table, r.row_id, r.column, r.old, r.new) for r in report.redirects]


def _warnings_naming(caplog, row_id: str) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and row_id in r.getMessage()]


async def _pt(conn, user_id: str, contexts, kinds=None) -> str:
    return str(await conn.fetchval(
        "INSERT INTO personal_tokens (user_id, token_hash, scope_permission, "
        "scope_contexts, scope_kinds) VALUES ($1::uuid, $2, 'write', $3, $4) "
        "RETURNING id", user_id, uuid.uuid4().hex, contexts, kinds))


async def _oauth_client(conn) -> str:
    return str(await conn.fetchval(
        "INSERT INTO oauth_clients (client_id, client_name, redirect_uris) "
        "VALUES ($1, 'c', ARRAY['https://c.test/cb']) RETURNING id",
        f"client_{uuid.uuid4().hex[:8]}"))


async def _oauth_row(conn, table: str, client: str, user_id: str,
                     contexts, kinds=None) -> str:
    if table == "oauth_auth_codes":
        return str(await conn.fetchval(
            "INSERT INTO oauth_auth_codes (code_hash, client_id, user_id, redirect_uri, "
            "code_challenge, scope_permission, scope_contexts, scope_kinds, resource) "
            "VALUES ($1, $2::uuid, $3::uuid, 'https://c.test/cb', 'x', 'write', $4, $5, "
            "'https://r.test') RETURNING id",
            uuid.uuid4().hex, client, user_id, contexts, kinds))
    return str(await conn.fetchval(
        f"INSERT INTO {table} (token_hash, client_id, user_id, scope_permission, "
        "scope_contexts, scope_kinds, resource) "
        "VALUES ($1, $2::uuid, $3::uuid, 'write', $4, $5, 'https://r.test') RETURNING id",
        uuid.uuid4().hex, client, user_id, contexts, kinds))


async def _webhook(conn, user_id: str, contexts, target: str, kinds=None) -> str:
    return str(await conn.fetchval(
        "INSERT INTO webhook_sources (name, slug, type, secret_hash, scope_permission, "
        "scope_contexts, scope_kinds, target_context, created_by) "
        "VALUES ('w', $1, 'generic', $2, 'write', $3, $4, $5, $6::uuid) RETURNING id",
        f"w-{uuid.uuid4().hex[:8]}", uuid.uuid4().hex, contexts, kinds, target, user_id))


async def _scope(conn, table: str, row_id: str):
    return await conn.fetchrow(
        f"SELECT scope_contexts, scope_kinds FROM {table} WHERE id=$1::uuid", row_id)


async def _events(conn) -> list:
    return await conn.fetch(
        "SELECT user_id, actor, source, detail FROM auth_events "
        "WHERE event_type = $1 ORDER BY seq", cs.EVENT_TYPE)


def test_event_type_is_registered():
    assert cs.EVENT_TYPE == "token_scope_canonicalized"
    assert cs.EVENT_TYPE in EVENT_TYPES


async def test_dry_run_reports_without_writing(pool):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "acme-labs")
        uid = await _user(conn)
        pt = await _pt(conn, uid, ["ACME Labs", "acme-labs"])

    report = await cs.run(pool, apply=False)

    assert report.applied is False
    assert report.checked == 1
    assert [(c.table, c.row_id, c.before["scope_contexts"], c.after["scope_contexts"])
            for c in report.changes] == [
        ("personal_tokens", pt, ["ACME Labs", "acme-labs"], ["acme-labs"])]
    async with pool.acquire() as conn:
        row = await _scope(conn, "personal_tokens", pt)
        assert list(row["scope_contexts"]) == ["ACME Labs", "acme-labs"]
        assert await _events(conn) == []


async def test_apply_rewrites_all_scope_tables_and_is_idempotent(pool):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "acme-labs")
        await register_value(conn, "kind", "decision")
        uid = await _user(conn)
        client = await _oauth_client(conn)
        rows = {"personal_tokens": await _pt(conn, uid, ["ACME Labs"], ["Decision"])}
        for table in _OAUTH_TABLES:
            rows[table] = await _oauth_row(conn, table, client, uid,
                                           ["ACME Labs", "acme-labs"], ["Decision"])
        hook = await _webhook(conn, uid, ["ACME Labs"], "ACME Labs")
        unrestricted = await _pt(conn, uid, None, None)
        unknown = await _pt(conn, uid, ["brand-new"])

    first = await cs.run(pool, apply=True)

    assert first.applied is True
    assert len(first.changes) == 5
    assert [(n.table, n.row_id) for n in first.unknown] == [("personal_tokens", unknown)]
    async with pool.acquire() as conn:
        for table, row_id in rows.items():
            row = await _scope(conn, table, row_id)
            assert list(row["scope_contexts"]) == ["acme-labs"], table
            assert list(row["scope_kinds"]) == ["decision"], table
        hook_row = await conn.fetchrow(
            "SELECT scope_contexts, target_context FROM webhook_sources WHERE id=$1::uuid",
            hook)
        assert list(hook_row["scope_contexts"]) == ["acme-labs"]
        assert hook_row["target_context"] == "acme-labs"
        null_row = await _scope(conn, "personal_tokens", unrestricted)
        assert null_row["scope_contexts"] is None and null_row["scope_kinds"] is None
        unknown_row = await _scope(conn, "personal_tokens", unknown)
        assert list(unknown_row["scope_contexts"]) == ["brand-new"]
        events = await _events(conn)
    assert len(events) == 5
    assert {str(e["user_id"]) for e in events} == {uid}
    assert {(e["actor"], e["source"]) for e in events} == {(cs.ACTOR, "ops")}
    hook_event = next(json.loads(e["detail"]) for e in events
                      if json.loads(e["detail"])["table"] == "webhook_sources")
    assert hook_event["row_id"] == hook
    assert hook_event["before"]["target_context"] == "ACME Labs"
    assert hook_event["after"]["target_context"] == "acme-labs"

    second = await cs.run(pool, apply=True)

    assert second.changes == []
    assert second.checked == first.checked
    async with pool.acquire() as conn:
        assert len(await _events(conn)) == 5


async def test_run_accepts_a_connection(pool):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "dev")
        uid = await _user(conn)
        pt = await _pt(conn, uid, ["DEV"])
        report = await cs.run(conn, apply=True)
        row = await _scope(conn, "personal_tokens", pt)
    assert len(report.changes) == 1
    assert list(row["scope_contexts"]) == ["dev"]


async def test_stored_empty_list_is_left_unchanged_and_reported(pool, caplog):
    """A stored [] means unrestricted in every path, like NULL (task
    16950805). The start run still never rewrites a credential without review
    — keep it, warn with table + id, because someone who stored [] may have
    meant "nothing". The other column of the same row is still normalized."""
    async with pool.acquire() as conn:
        await register_value(conn, "context", "dev")
        uid = await _user(conn)
        kinds_empty = await _pt(conn, uid, None, [])
        contexts_empty = await _pt(conn, uid, [], None)
        mixed = await _pt(conn, uid, ["DEV"], [])
    with caplog.at_level(logging.WARNING, logger=cs.log.name):
        report = await cs.run(pool, apply=True)
    async with pool.acquire() as conn:
        rows = {pt: await _scope(conn, "personal_tokens", pt)
                for pt in (kinds_empty, contexts_empty, mixed)}
    assert list(rows[kinds_empty]["scope_kinds"]) == []
    assert list(rows[contexts_empty]["scope_contexts"]) == []
    assert list(rows[mixed]["scope_contexts"]) == ["dev"]
    assert list(rows[mixed]["scope_kinds"]) == []
    assert [(c.row_id, c.after["scope_kinds"]) for c in report.changes] == [(mixed, [])]
    assert sorted((n.row_id, n.column) for n in report.empty_lists) == sorted([
        (kinds_empty, "scope_kinds"), (contexts_empty, "scope_contexts"),
        (mixed, "scope_kinds")])
    for pt in (kinds_empty, contexts_empty, mixed):
        assert _warnings_naming(caplog, pt), pt


def test_empty_list_message_states_the_unified_semantics():
    """Task 16950805 settled the meaning of []: unrestricted, like NULL. The
    report must say so instead of calling it ambiguous."""
    message = cs.EmptyList("personal_tokens", "row", "scope_kinds").message
    assert "ambiguous" not in message and "nothing readable" not in message
    assert "unrestricted" in message and "NULL" in message
    assert "left unchanged" in message


async def test_null_entry_row_is_skipped_not_a_crash(pool, caplog):
    """ARRAY['DEV', NULL] (manual SQL only) must not abort the start run with
    an AttributeError: the row is skipped and warned about, like a blank."""
    async with pool.acquire() as conn:
        await register_value(conn, "context", "dev")
        uid = await _user(conn)
        broken = await _pt(conn, uid, ["DEV", None])
        fine = await _pt(conn, uid, ["DEV"])
    with caplog.at_level(logging.WARNING, logger=cs.log.name):
        report = await cs.run(pool, apply=True)
    async with pool.acquire() as conn:
        row = await _scope(conn, "personal_tokens", broken)
    assert list(row["scope_contexts"]) == ["DEV", None]
    assert [(n.table, n.row_id) for n in report.skipped] == [("personal_tokens", broken)]
    assert [c.row_id for c in report.changes] == [fine]
    assert _warnings_naming(caplog, broken)


async def test_blank_entry_row_is_skipped_never_emptied(pool, caplog):
    """A stored blank entry must not crash the start-up run, and must not be
    dropped either (['  '] → [] would mean unrestricted): row stays, warning."""
    async with pool.acquire() as conn:
        await register_value(conn, "context", "dev")
        uid = await _user(conn)
        blank = await _pt(conn, uid, ["DEV", "  "])
    with caplog.at_level(logging.WARNING, logger=cs.log.name):
        report = await cs.run(pool, apply=True)
    async with pool.acquire() as conn:
        row = await _scope(conn, "personal_tokens", blank)
    assert report.changes == []
    assert [(n.table, n.row_id) for n in report.skipped] == [("personal_tokens", blank)]
    assert list(row["scope_contexts"]) == ["DEV", "  "]
    assert blank in caplog.text


async def test_optimistic_guard_skips_a_row_changed_underneath(pool, monkeypatch, caplog):
    """The UPDATE only lands if the row still holds the value that was read;
    otherwise the run reports a conflict instead of overwriting."""
    async with pool.acquire() as conn:
        await register_value(conn, "context", "dev")
        uid = await _user(conn)
        pt = await _pt(conn, uid, ["DEV"])

    original = cs.canonicalize_value

    async def _racing(conn, label_scope, value):
        # Simulate a concurrent writer between the read and the UPDATE.
        await conn.execute(
            "UPDATE personal_tokens SET scope_contexts = ARRAY['other'] "
            "WHERE id = $1::uuid", pt)
        return await original(conn, label_scope, value)

    monkeypatch.setattr(cs, "canonicalize_value", _racing)
    with caplog.at_level(logging.WARNING, logger=cs.log.name):
        report = await cs.run(pool, apply=True)
    async with pool.acquire() as conn:
        row = await _scope(conn, "personal_tokens", pt)
        assert await _events(conn) == []
    assert report.changes == []
    assert [(n.table, n.row_id) for n in report.conflicts] == [("personal_tokens", pt)]
    assert list(row["scope_contexts"]) == ["other"]


async def test_drift_warning_when_old_value_still_has_active_nodes(pool, caplog):
    """Kind aliases redirect forward only: nodes keep the old kind. Moving a
    token to the new canonical kind (a reviewed redirect, --apply-redirects)
    cuts it off from those nodes — warn."""
    async with pool.acquire() as conn:
        await register_value(conn, "kind", "decision")
        await conn.execute(
            "INSERT INTO label_aliases (scope, surface_form, canonical) "
            "VALUES ('kind', 'adr', 'decision')")
        await conn.execute(
            "INSERT INTO nodes (id, kind, title, properties, context, status, "
            "last_event_seq) VALUES ($1::uuid, 'adr', 'legacy', '{}'::jsonb, 'dev', "
            "'active', 0)", str(uuid.uuid4()))
        uid = await _user(conn)
        pt = await _pt(conn, uid, None, ["adr"])
    with caplog.at_level(logging.WARNING, logger=cs.log.name):
        report = await cs.run(pool, apply=True, apply_redirects=True)
    assert [c.after["scope_kinds"] for c in report.changes] == [["decision"]]
    assert [(n.table, n.row_id) for n in report.drift] == [("personal_tokens", pt)]
    assert "adr" in report.drift[0].message
    assert "drift" in caplog.text


# ---------------------------------------------------------------------------
# Alias redirects: reported by the start run, applied only after review
# ---------------------------------------------------------------------------


async def test_context_alias_after_mint_is_reported_not_applied(pool, caplog):
    """M3 across restarts: an alias created after the mint must not move the
    token into the alias target on the next start (apply=True is the start
    run). The scope stays, the redirect is a WARNING with table, id, old -> new."""
    async with pool.acquire() as conn:
        uid = await _user(conn)
        pt = await _mint(conn, uid, contexts=["sneaky"])
        await _alias(conn, "context", "sneaky", "prod")
    with caplog.at_level(logging.WARNING, logger=cs.log.name):
        report = await cs.run(pool, apply=True)
    async with pool.acquire() as conn:
        row = await _scope(conn, "personal_tokens", pt)
        assert await _events(conn) == []
    assert list(row["scope_contexts"]) == ["sneaky"]
    assert report.changes == [] and report.drift == []
    assert _redirects(report) == [
        ("personal_tokens", pt, "scope_contexts", "sneaky", "prod")]
    assert any("'sneaky' -> 'prod'" in m for m in _warnings_naming(caplog, pt))


async def test_kind_redirect_via_canonical_keys_is_reported_not_applied(pool):
    """The realistic kind path: curator/apply.py confirms an alias by bending the
    canonical_keys row of the variant (layer 1), not via label_aliases."""
    async with pool.acquire() as conn:
        await register_value(conn, "kind", "adr")
        await register_value(conn, "kind", "decision")
        uid = await _user(conn)
        pt = await _mint(conn, uid, kinds=["adr"])
        await conn.execute(
            "UPDATE canonical_keys SET canonical = 'decision' "
            "WHERE scope = 'kind' AND key = 'adr'")
    report = await cs.run(pool, apply=True)
    async with pool.acquire() as conn:
        row = await _scope(conn, "personal_tokens", pt)
        assert await _events(conn) == []
    assert list(row["scope_kinds"]) == ["adr"]
    assert report.changes == []
    assert _redirects(report) == [("personal_tokens", pt, "scope_kinds", "adr", "decision")]


async def test_apply_redirects_rewrites_and_records_the_event(pool):
    """After review: run(apply=True, apply_redirects=True) (CLI --apply
    --apply-redirects) applies the redirect, with its auth_event."""
    async with pool.acquire() as conn:
        uid = await _user(conn)
        pt = await _mint(conn, uid, contexts=["sneaky"])
        await _alias(conn, "context", "sneaky", "prod")
    report = await cs.run(pool, apply=True, apply_redirects=True)
    async with pool.acquire() as conn:
        row = await _scope(conn, "personal_tokens", pt)
        events = await _events(conn)
    assert list(row["scope_contexts"]) == ["prod"]
    assert [(c.row_id, c.after["scope_contexts"]) for c in report.changes] == [(pt, ["prod"])]
    assert _redirects(report) == [
        ("personal_tokens", pt, "scope_contexts", "sneaky", "prod")]
    assert len(events) == 1
    detail = json.loads(events[0]["detail"])
    assert (detail["row_id"], detail["before"]["scope_contexts"],
            detail["after"]["scope_contexts"]) == (pt, ["sneaky"], ["prod"])
    assert detail["redirects"] == [
        {"column": "scope_contexts", "old": "sneaky", "new": "prod"}]

    second = await cs.run(pool, apply=True)
    assert second.changes == [] and second.redirects == []


async def test_apply_redirects_needs_apply(pool):
    with pytest.raises(ValueError):
        await cs.run(pool, apply=False, apply_redirects=True)


async def test_mixed_row_applies_folds_and_keeps_redirects_verbatim(pool):
    """Fold parts are applied, the redirect value stays verbatim (never
    dropped), duplicates are removed afterwards with stable order."""
    async with pool.acquire() as conn:
        await register_value(conn, "context", "dev")
        uid = await _user(conn)
        pt = await _pt(conn, uid, ["DEV", "sneaky", "dev"])
        await _alias(conn, "context", "sneaky", "prod")
    report = await cs.run(pool, apply=True)
    async with pool.acquire() as conn:
        row = await _scope(conn, "personal_tokens", pt)
    assert list(row["scope_contexts"]) == ["dev", "sneaky"]
    assert [(c.before["scope_contexts"], c.after["scope_contexts"])
            for c in report.changes] == [(["DEV", "sneaky", "dev"], ["dev", "sneaky"])]
    assert _redirects(report) == [
        ("personal_tokens", pt, "scope_contexts", "sneaky", "prod")]


async def test_webhook_target_context_redirect_is_reported_not_applied(pool):
    """Same rule for webhook_sources.target_context: a folded target is
    applied, a redirected one stays and is reported."""
    async with pool.acquire() as conn:
        await register_value(conn, "context", "acme-labs")
        uid = await _user(conn)
        redirected = await _webhook(conn, uid, ["ACME Labs", "sneaky"], "sneaky")
        folded = await _webhook(conn, uid, ["ACME Labs"], "ACME Labs")
        await _alias(conn, "context", "sneaky", "prod")
    report = await cs.run(pool, apply=True)
    async with pool.acquire() as conn:
        rows = {hook: await conn.fetchrow(
            "SELECT scope_contexts, target_context FROM webhook_sources "
            "WHERE id = $1::uuid", hook) for hook in (redirected, folded)}
    assert list(rows[redirected]["scope_contexts"]) == ["acme-labs", "sneaky"]
    assert rows[redirected]["target_context"] == "sneaky"
    assert rows[folded]["target_context"] == "acme-labs"
    assert _redirects(report) == [
        ("webhook_sources", redirected, "scope_contexts", "sneaky", "prod"),
        ("webhook_sources", redirected, "target_context", "sneaky", "prod")]


async def test_summary_line_is_logged_at_warning(pool, caplog):
    """No logging config in the app: INFO would be dropped, the start log must
    still show that the backfill ran and what it did."""
    with caplog.at_level(logging.WARNING, logger=cs.log.name):
        await cs.run(pool, apply=True)
    assert "checked=0 changed=0 unknown_values=0" in caplog.text
    assert "redirects=0 empty_lists=0" in caplog.text


def test_cli_defaults_to_dry_run():
    assert cs.build_parser().parse_args([]).apply is False
    assert cs.build_parser().parse_args(["--apply"]).apply is True
    assert cs.build_parser().parse_args(["--apply"]).apply_redirects is False
    assert cs.build_parser().parse_args(
        ["--apply", "--apply-redirects"]).apply_redirects is True


def test_cli_apply_redirects_needs_apply(capsys):
    with pytest.raises(SystemExit):
        cs.main(["--apply-redirects"])
    assert "--apply-redirects requires --apply" in capsys.readouterr().err


def test_cli_prints_the_report_once(monkeypatch, capsys, caplog):
    """The CLI prints the report on stdout; the WARNING lines the run logs for
    the start log must not print it a second time (logging's last-resort
    handler would put them on stderr)."""
    async def _run_cli(*, apply: bool, apply_redirects: bool) -> cs.Report:
        cs.log.warning("apply personal_tokens row-1: {'scope_contexts': ['DEV']}")
        return cs.Report(applied=apply, checked=1)

    monkeypatch.setattr(cs, "run_cli", _run_cli)
    cs.main(["--apply"])
    assert [r for r in caplog.records if r.name == cs.log.name] == []
    assert "[apply] checked 1 row(s)" in capsys.readouterr().out


async def test_cli_runs_against_configured_database(pool, pg_dsn, monkeypatch):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "dev")
        pt = await _pt(conn, await _user(conn), ["DEV"])
    monkeypatch.setattr(settings, "database_url", pg_dsn)

    dry = await cs.run_cli(apply=False)
    async with pool.acquire() as conn:
        assert list((await _scope(conn, "personal_tokens", pt))["scope_contexts"]) == ["DEV"]
    applied = await cs.run_cli(apply=True)
    async with pool.acquire() as conn:
        assert list((await _scope(conn, "personal_tokens", pt))["scope_contexts"]) == ["dev"]

    text = cs.format_report(dry)
    assert "dry-run" in text and pt in text and "['DEV'] -> ['dev']" in text
    assert "apply" in cs.format_report(applied)


async def test_cli_report_lists_redirects_and_empty_lists(pool):
    async with pool.acquire() as conn:
        uid = await _user(conn)
        redirected = await _mint(conn, uid, contexts=["sneaky"])
        empty = await _pt(conn, uid, None, [])
        await _alias(conn, "context", "sneaky", "prod")
    text = cs.format_report(await cs.run(pool, apply=True))
    assert f"{redirected}: alias redirect scope_contexts 'sneaky' -> 'prod'" in text
    assert "--apply --apply-redirects" in text
    assert f"{empty}: scope_kinds" in text


@pytest.mark.parametrize("table", ["personal_tokens", *_OAUTH_TABLES])
async def test_every_credential_table_is_covered(pool, table):
    async with pool.acquire() as conn:
        await register_value(conn, "context", "dev")
        uid = await _user(conn)
        if table == "personal_tokens":
            row_id = await _pt(conn, uid, ["DEV"])
        else:
            row_id = await _oauth_row(conn, table, await _oauth_client(conn), uid, ["DEV"])
    report = await cs.run(pool, apply=False)
    assert [(c.table, c.row_id) for c in report.changes] == [(table, row_id)]
