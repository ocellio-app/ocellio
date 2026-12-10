"""S5-B task 3: project list (/projects) + project detail page (/projects/{id}).
Render assertions as string checks on r.text (convention from test_pages.py).
Task 8 (GitHub App): badges per connection state via the github_app tables
(migration 0024), admin deep links for admins only, push status line, commit counter."""
import json
import re

import pytest
from cryptography.fernet import Fernet
from uuid_extensions import uuid7

from ocellio import crypto
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.settings import settings


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



@pytest.fixture(autouse=True)
def _enc_key(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())


async def _project(pool, *, repo=None, ctx="dev", title="PJ"):
    pid = str(uuid7())
    props = json.dumps({"github_repo": repo} if repo else {})
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO nodes (id, kind, title, body, properties, context, status,"
            " last_event_seq) VALUES ($1::uuid,'project',$2,'',$3::jsonb,$4,'active',0)",
            pid, title, props, ctx)
    return pid


# ---- Task 8: seeds for the github_app tables (DDL spec §5, migration 0024) --
# The states are NOT mocked but derived from real rows
# (github_app.project_connection_status). For "connected"/"connected_stale"
# both github_repos.last_push_at AND a github_pushes row are set, so that
# the derivation is right regardless of which of the two sources it reads.

async def _seed_app(pool, *, slug="ocellio"):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO github_app (id, app_id, slug, name, html_url, owner_login,"
            " webhook_secret_enc) VALUES (1, 4711, $1, $1, 'https://github.com/apps/' || $1,"
            " 'owner', $2)", slug, crypto.encrypt("s3cret"))


async def _seed_installation(pool, *, installation_id=1, account="acme-org", selection="all"):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO github_installations (installation_id, account_login, account_type,"
            " repository_selection) VALUES ($1, $2, 'Organization', $3)",
            installation_id, account, selection)


async def _seed_repo(pool, *, full_name, installation_id=1, days_ago=None):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO github_repos (full_name, installation_id, last_push_at, last_push_ref)"
            " VALUES ($1, $2, CASE WHEN $3::int IS NULL THEN NULL"
            " ELSE now() - make_interval(days => $3::int) END, 'refs/heads/main')",
            full_name, installation_id, days_ago)


async def _seed_push(pool, *, project_id, repo, days_ago=0, branch="main",
                     head_title="feat: Login", older_titles=()):
    """Push row directly via SQL. `commits` is oldest-first — the head commit
    is the LAST element (this is how github_app.latest_push reads the head_title)."""
    head_sha, before = "b" * 40, "a" * 40
    shas = [str(i) * 40 for i in range(len(older_titles))] + [head_sha]
    commits = [{"sha": s, "short_sha": s[:7], "title": ti,
                "url": f"https://github.com/{repo}/commit/{s}", "author": "owner",
                "at": "2026-09-10T10:00:00Z", "refs": []}
               for s, ti in zip(shas, [*older_titles, head_title], strict=True)]
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO github_pushes (delivery_id, project_id, repo, ref, branch,"
            " is_default_branch, before_sha, after_sha, compare_url, pusher, forced,"
            " commit_count, commits, received_at)"
            " VALUES ($1, $2::uuid, $3, 'refs/heads/' || $4, $4, true, $5, $6, $7, 'owner',"
            " false, $10, $8::jsonb, now() - make_interval(days => $9))",
            f"dlv-{uuid7()}", project_id, repo, branch, before, head_sha,
            f"https://github.com/{repo}/compare/{before}...{head_sha}",
            json.dumps(commits), days_ago, len(commits))


async def _page(client_factory, seed_user, mint_session, path, *, is_admin):
    tok = await mint_session(await seed_user(is_admin=is_admin))
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        return await c.get(path)


INSTALL_URL = "https://github.com/apps/ocellio/installations/new"


# ---- List ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_projekte_list_renders_cards_and_last_line(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    uid = await seed_user()
    tok = await mint_session(uid)
    proj = await seed_node(kind="project", title="AlphaProj")
    doc = await seed_node(kind="document", title="DocA")
    await seed_edge(doc, proj, label="part_of")
    await seed_event(doc, event_type="node_created", actor=str(uid))
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/projects")
    assert r.status_code == 200
    assert "AlphaProj" in r.text                       # project name
    assert 'class="pl-row' in r.text                    # row markup (spec §5.3)
    # Owner 2026-12-08: sort chips instead of the legend line; the freshness dot
    # explains itself (title + sr-only).
    assert 'aria-label="Sortierung"' in r.text and ">Aktivität</a>" in r.text
    assert "Nach Bewegung sortiert" not in r.text and "&lt;24 h" not in r.text
    # "What changed last" row (actor "Human" via seed_user)
    assert "Human legte 1 Entität an — DocA · gerade eben" in r.text     # title-Tooltip
    assert 'title="aktiv in den letzten 24 Stunden"' in r.text     # dot explains itself


@pytest.mark.asyncio
async def test_projekte_list_orphan_row_last(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    uid = await seed_user()
    tok = await mint_session(uid)
    proj = await seed_node(kind="project", title="AlphaProj")
    doc = await seed_node(kind="document", title="DocA")
    await seed_edge(doc, proj, label="part_of")
    await seed_event(doc, event_type="node_created", actor=str(uid))
    # Loose node seeded LAST → newest last_change → would, without the sort fix,
    # come first; the route forces the orphan row stably to the end.
    await seed_node(kind="concept", title="LoseNotiz")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/projects")
    assert "Ohne Projekt" in r.text
    assert r.text.index("AlphaProj") < r.text.index("Ohne Projekt")


@pytest.mark.asyncio
async def test_projekte_list_empty_state(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/projects")
    assert r.status_code == 200
    assert "Noch keine Projekte" in r.text


@pytest.mark.asyncio
async def test_projekte_list_github_badge(pool, client_factory, seed_user, mint_session):
    """Repo set, no GitHub app → app_missing. The list card is itself
    an <a>, hence always a span (no nested link), also for admins."""
    await _project(pool, repo="acme-org/unconn", title="RepoProj")
    r = await _page(client_factory, seed_user, mint_session, "/projects", is_admin=True)
    assert r.status_code == 200
    assert '<span class="badge" title="GitHub-App fehlt">GitHub-App fehlt</span>' in r.text
    assert '<a class="badge"' not in r.text


@pytest.mark.asyncio
async def test_projektliste_zeigt_taskzeile(client_factory, seed_user, mint_session,
                                            seed_node, seed_edge, pool):
    proj = await seed_node(kind="project", title="Alpha")
    t = await seed_node(kind="task", title="Klemmt")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET properties = '{\"status\":\"blocked\"}'::jsonb "
                           "WHERE id = $1::uuid", t)
    await seed_edge(t, proj, label="part_of")
    sid = await mint_session(await seed_user())
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/projects")
    assert r.status_code == 200
    assert "1 blockiert" in r.text and "bs-blocked" in r.text


# ---- Detail ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_projekt_detail_renders(pool, client_factory, seed_user, mint_session,
                                      seed_node, seed_edge, seed_event):
    uid = await seed_user()
    tok = await mint_session(uid)
    proj = await seed_node(kind="project", title="AlphaProj",
                           body="# Beschreibung\nKern-Idee.")
    doc = await seed_node(kind="document", title="DocMember")
    task = await seed_node(kind="task", title="Bau X")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE nodes SET properties = '{\"bucket\":\"doing\"}'::jsonb "
            "WHERE id = $1::uuid", task)
    await seed_edge(doc, proj, label="part_of")
    await seed_edge(task, proj, label="part_of")
    await seed_event(doc, event_type="node_created", actor=str(uid))
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/projects/{proj}")
    assert r.status_code == 200
    assert "AlphaProj" in r.text
    assert "<h1>Beschreibung</h1>" in r.text            # markdown rendered server-side
    assert "legte 1 Entität an" in r.text                # history row
    assert "1 in Arbeit" in r.text and "Board öffnen →" in r.text  # board summary (S5-G)
    assert f'href="/entities/{doc}"' in r.text            # member linked
    assert "als Entität ansehen" in r.text               # footer
    assert "◎ Nachbarschaft" in r.text                    # ego graph CTA


@pytest.mark.asyncio
async def test_projektseite_zeigt_board(client_factory, seed_user, mint_session,
                                        seed_node, seed_edge, pool):
    proj = await seed_node(kind="project", title="Alpha")
    t = await seed_node(kind="task", title="Klemmt")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE nodes SET properties = "
            "'{\"status\":\"blocked\",\"priority\":\"P1\",\"reopen_count\":1}'::jsonb "
            "WHERE id = $1::uuid", t)
    await seed_edge(t, proj, label="part_of")
    sid = await mint_session(await seed_user())
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/projects/{proj}")
    assert r.status_code == 200
    # S5-G: the detail page now only carries the compact summary + CTA to the board page —
    # no task-group text blocks any more (owner's sign-off finding "wall of text").
    assert f'href="/projects/{proj}/board"' in r.text
    assert "1 blockiert" in r.text and "bs-blocked" in r.text
    assert "Blockiert · 1" not in r.text and "board-row" not in r.text


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_board_seite_zeigt_spalten(client_factory, seed_user, mint_session,
                                         seed_node, seed_edge, pool):
    proj = await seed_node(kind="project", title="Alpha")
    t1 = await seed_node(kind="task", title="Klemmt")
    t2 = await seed_node(kind="task", title="Bau X")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE nodes SET properties = "
            "'{\"status\":\"blocked\",\"priority\":\"P1\",\"reopen_count\":1}'::jsonb "
            "WHERE id = $1::uuid", t1)
        await conn.execute(
            "UPDATE nodes SET properties = '{\"status\":\"open\",\"priority\":\"P2\"}'::jsonb "
            "WHERE id = $1::uuid", t2)
    await seed_edge(t1, proj, label="part_of")
    await seed_edge(t2, proj, label="part_of")
    sid = await mint_session(await seed_user())
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/projects/{proj}/board")
    assert r.status_code == 200
    # Four active columns always — empty ones also show structure ("In Arbeit · 0").
    assert "Blockiert · 1" in r.text and "In Arbeit · 0" in r.text
    assert "Offen · 1" in r.text and "Erledigt · wartet auf Review · 0" in r.text
    assert "boardp-col" in r.text and "↺ 1" in r.text
    assert f'href="/entities/{t1}"' in r.text
    assert f'href="/projects/{proj}"' in r.text          # back to the project page


@pytest.mark.asyncio
async def test_board_seite_unknown_uuid_404(client_factory, seed_user, mint_session):
    sid = await mint_session(await seed_user())
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        assert (await c.get("/projects/kaputt/board")).status_code == 404
        assert (await c.get(
            "/projects/00000000-0000-0000-0000-000000000000/board")).status_code == 404


@pytest.mark.asyncio
async def test_projektseite_ohne_tasks_ohne_board(client_factory, seed_user,
                                                  mint_session, seed_node):
    proj = await seed_node(kind="project", title="Leer")
    sid = await mint_session(await seed_user())
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/projects/{proj}")
    assert r.status_code == 200 and 'id="board"' not in r.text


@pytest.mark.asyncio
async def test_projekt_detail_unknown_uuid_404(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/projects/00000000-0000-0000-0000-000000000000")
    assert r.status_code == 404
    assert "Projekt nicht gefunden" in r.text


@pytest.mark.asyncio
async def test_projekt_detail_malformed_uuid_404(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/projects/not-a-uuid")
    assert r.status_code == 404
    assert "Projekt nicht gefunden" in r.text


@pytest.mark.asyncio
async def test_projekt_detail_non_project_404(client_factory, seed_user, mint_session, seed_node):
    """A valid UUID that is not a project is not found on this route."""
    uid = await seed_user()
    tok = await mint_session(uid)
    doc = await seed_node(kind="document", title="Kein Projekt")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/projects/{doc}")
    assert r.status_code == 404


# ---- Entity routing (S5-B task 4) ------------------------------------------

@pytest.mark.asyncio
async def test_project_entity_redirects_to_projektseite(client_factory, seed_user, mint_session, seed_node):
    proj = await seed_node(kind="project", title="Alpha")
    sid = await mint_session(await seed_user())
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/entities/{proj}")
        assert r.status_code == 302 and r.headers["location"] == f"/projects/{proj}"
        raw = await c.get(f"/entities/{proj}?raw=1")
        assert raw.status_code == 200 and "Alpha" in raw.text


@pytest.mark.asyncio
async def test_nonproject_entity_not_redirected(client_factory, seed_user, mint_session, seed_node):
    doc = await seed_node(kind="document", title="Doku")
    sid = await mint_session(await seed_user())
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        assert (await c.get(f"/entities/{doc}")).status_code == 200


# ---- Redirect exceptions: peek (?partial=1) + time travel (?as_of=) -----------

@pytest.mark.asyncio
async def test_project_entity_partial_not_redirected(client_factory, seed_user, mint_session, seed_node):
    """Peek slide-over: ?partial=1 must deliver the fragment. A 302 that the
    fetch follows would trigger the full-page guard and navigate away (a18)."""
    proj = await seed_node(kind="project", title="Alpha")
    sid = await mint_session(await seed_user())
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/entities/{proj}?partial=1")
    assert r.status_code == 200
    assert "<!doctype" not in r.text.lower()   # fragment, not a full page


@pytest.mark.asyncio
async def test_project_entity_as_of_not_redirected(client_factory, seed_user, mint_session, seed_node):
    """Time travel: ?as_of= stays on the entity view — a bounce to
    /projects would lose the as_of."""
    proj = await seed_node(kind="project", title="Alpha")
    sid = await mint_session(await seed_user())
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/entities/{proj}?as_of=2026-01-01")
    assert r.status_code == 200
    assert "Alpha" in r.text


@pytest.mark.asyncio
async def test_archived_project_entity_not_redirected(
        pool, client_factory, seed_user, mint_session, seed_node):
    """Archived projects keep the raw entity view (no redirect)."""
    proj = await seed_node(kind="project", title="Alpha")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET status='archived' WHERE id=$1::uuid", proj)
    sid = await mint_session(await seed_user())
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/entities/{proj}")
    assert r.status_code == 200 and "Alpha" in r.text


# ---- UUID normalization on /projects/{id} --------------------------------

@pytest.mark.asyncio
async def test_projekt_detail_urn_uuid_form_404_not_500(client_factory, seed_user, mint_session):
    """urn:uuid: form parses as a UUID, but raw it would blow up the ::uuid cast
    (500). normalize_uuid canonicalizes → clean 404 for the unknown id."""
    uid = await seed_user()
    tok = await mint_session(uid)
    absent = str(uuid7())
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/projects/urn:uuid:{absent}")
    assert r.status_code == 404
    assert "Projekt nicht gefunden" in r.text


@pytest.mark.asyncio
async def test_projekt_detail_uppercase_uuid_normalized(
        pool, client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    """Uppercase UUID: the page renders, and the history (pulse_feed uses
    string comparison against the row id) is NOT empty — thanks to normalization."""
    uid = await seed_user()
    tok = await mint_session(uid)
    proj = await seed_node(kind="project", title="AlphaProj")
    doc = await seed_node(kind="document", title="DocMember")
    await seed_edge(doc, proj, label="part_of")
    await seed_event(doc, event_type="node_created", actor=str(uid))
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/projects/{proj.upper()}")
    assert r.status_code == 200
    assert "AlphaProj" in r.text
    assert "legte 1 Entität an" in r.text   # history filled → normalization takes effect


# ---- Session gating + layout contract ---------------------------------------

@pytest.mark.asyncio
async def test_projekte_list_requires_session(client_factory):
    async with client_factory({"ocellio_lang": "de"}) as c:
        r = await c.get("/projects")
    assert r.status_code == 302
    assert r.headers["location"] == "/login?next=/projects"


@pytest.mark.asyncio
async def test_projekt_detail_requires_session(client_factory, seed_node):
    proj = await seed_node(kind="project", title="Alpha")
    async with client_factory({"ocellio_lang": "de"}) as c:
        r = await c.get(f"/projects/{proj}")
    assert r.status_code == 302
    assert r.headers["location"] == f"/login?next=/projects/{proj}"


@pytest.mark.asyncio
async def test_projekt_detail_uses_two_column_grid(
        client_factory, seed_user, mint_session, seed_node):
    """Template renders the two-column layout (spec §5.4) and explorer.css defines it."""
    from ocellio.web import templates as _t
    uid = await seed_user()
    tok = await mint_session(uid)
    proj = await seed_node(kind="project", title="Alpha")
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/projects/{proj}")
    assert r.status_code == 200
    assert 'class="pd-cols"' in r.text
    css = (_t._TEMPLATES_DIR.parent / "static" / "explorer.css").read_text(encoding="utf-8")
    assert "grid-template-columns: minmax(0, 1fr) minmax(260px, 340px)" in css


# ---- Task 8: badges per state (detail page) --------------------------------

@pytest.mark.asyncio
async def test_detail_badge_app_missing_admin_link_member_span(
        pool, client_factory, seed_user, mint_session):
    pid = await _project(pool, repo="acme-org/ocellio")
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{pid}", is_admin=True)
    assert r.status_code == 200
    assert '<a class="badge" href="/integrations/github">GitHub-App fehlt ↗</a>' in r.text
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{pid}", is_admin=False)
    assert '<span class="badge" title="GitHub-App fehlt">GitHub-App fehlt</span>' in r.text
    assert 'href="/integrations/github"' not in r.text


@pytest.mark.asyncio
async def test_detail_badge_not_installed_deep_link_only_for_admin(
        pool, client_factory, seed_user, mint_session):
    await _seed_app(pool)
    pid = await _project(pool, repo="https://github.com/acme-org/ocellio.git")
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{pid}", is_admin=True)
    assert (f'<a class="badge" href="{INSTALL_URL}" target="_blank" rel="noopener noreferrer">'
            "GitHub-App für acme-org installieren ↗</a>") in r.text
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{pid}", is_admin=False)
    assert '<span class="badge" title="GitHub-App für acme-org installieren">GitHub-App für acme-org installieren</span>' in r.text
    assert INSTALL_URL not in r.text


@pytest.mark.asyncio
async def test_detail_badge_repo_not_selected(pool, client_factory, seed_user, mint_session):
    await _seed_app(pool)
    await _seed_installation(pool, selection="selected")
    pid = await _project(pool, repo="acme-org/ocellio")
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{pid}", is_admin=True)
    assert ('<a class="badge" href="https://github.com/settings/installations" target="_blank"'
            ' rel="noopener noreferrer">Repo in GitHub freigeben ↗</a>') in r.text


@pytest.mark.asyncio
async def test_detail_badge_installed_no_push(pool, client_factory, seed_user, mint_session):
    await _seed_app(pool)
    await _seed_installation(pool)
    await _seed_repo(pool, full_name="acme-org/ocellio")
    pid = await _project(pool, repo="acme-org/ocellio")
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{pid}", is_admin=False)
    assert '<span class="badge" title="GitHub ✓ · wartet auf ersten Push">GitHub ✓ · wartet auf ersten Push</span>' in r.text
    assert "Letzter Push" not in r.text


@pytest.mark.asyncio
async def test_detail_connected_badge_and_push_status_line(
        pool, client_factory, seed_user, mint_session):
    await _seed_app(pool)
    await _seed_installation(pool)
    await _seed_repo(pool, full_name="acme-org/ocellio", days_ago=0)
    pid = await _project(pool, repo="acme-org/ocellio")
    await _seed_push(pool, project_id=pid, repo="acme-org/ocellio", head_title="feat: Login")
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{pid}", is_admin=False)
    assert r.status_code == 200
    assert '<span class="badge" title="GitHub ✓">GitHub ✓</span>' in r.text
    assert "Letzter Push gerade eben · main · 1 Commit — „feat: Login“" in r.text
    compare = f"https://github.com/acme-org/ocellio/compare/{'a' * 40}...{'b' * 40}"
    assert f'<a href="{compare}" target="_blank" rel="noopener noreferrer">↗ compare</a>' in r.text
    assert "force-push" not in r.text


@pytest.mark.asyncio
async def test_detail_push_head_title_is_the_newest_commit(
        pool, client_factory, seed_user, mint_session):
    """`commits` is oldest-first: the head is the LAST element. The
    status line must show the NEWER title, not the first of the list."""
    await _seed_app(pool)
    await _seed_installation(pool)
    await _seed_repo(pool, full_name="acme-org/ocellio", days_ago=0)
    pid = await _project(pool, repo="acme-org/ocellio")
    await _seed_push(pool, project_id=pid, repo="acme-org/ocellio",
                     older_titles=("fix: alter Commit",), head_title="feat: neuer Commit")
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{pid}", is_admin=False)
    assert "· 2 Commits — „feat: neuer Commit“" in r.text
    # The older commit is in the history (the feed renders every commit of the row),
    # but NOT as the head title of the status line.
    assert "— „fix: alter Commit“" not in r.text


@pytest.mark.asyncio
async def test_detail_connected_stale_badge_shows_days(
        pool, client_factory, seed_user, mint_session):
    await _seed_app(pool)
    await _seed_installation(pool)
    await _seed_repo(pool, full_name="acme-org/ocellio", days_ago=30)
    pid = await _project(pool, repo="acme-org/ocellio")
    await _seed_push(pool, project_id=pid, repo="acme-org/ocellio", days_ago=30)
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{pid}", is_admin=False)
    assert '<span class="badge" title="GitHub ⚠ seit 30 Tagen still">GitHub ⚠ seit 30 Tagen still</span>' in r.text
    assert "Letzter Push" in r.text


@pytest.mark.asyncio
async def test_detail_commit_counter_in_head_no_commit_group(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    proj = await seed_node(kind="project", title="Alpha")
    doc = await seed_node(kind="document", title="Doku")
    c1 = await seed_node(kind="commit", title="feat: a")
    c2 = await seed_node(kind="commit", title="fix: b")
    await seed_edge(doc, proj, label="part_of")
    await seed_edge(c1, proj, label="part_of")
    await seed_edge(c2, proj, label="part_of")
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{proj}", is_admin=False)
    assert '<span class="pd-m">2 Commits</span>' in r.text
    assert 'commit <span class="pd-kind-n">' not in r.text
    assert 'document <span class="pd-kind-n">1</span>' in r.text
    assert f'href="/entities/{c1}"' not in r.text


@pytest.mark.asyncio
async def test_detail_single_commit_singular(client_factory, seed_user, mint_session,
                                             seed_node, seed_edge):
    proj = await seed_node(kind="project", title="Alpha")
    c1 = await seed_node(kind="commit", title="feat: a")
    await seed_edge(c1, proj, label="part_of")
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{proj}", is_admin=False)
    assert '<span class="pd-m">1 Commit</span>' in r.text


@pytest.mark.asyncio
async def test_projekte_list_not_installed_badge_is_span_with_owner(
        pool, client_factory, seed_user, mint_session):
    await _seed_app(pool)
    await _project(pool, repo="acme-org/ocellio", title="RepoProj")
    r = await _page(client_factory, seed_user, mint_session, "/projects", is_admin=True)
    assert '<span class="badge" title="GitHub-App für acme-org installieren">GitHub-App für acme-org installieren</span>' in r.text
    assert INSTALL_URL not in r.text


@pytest.mark.asyncio
async def test_projekte_list_stale_badge_days(pool, client_factory, seed_user, mint_session):
    await _seed_app(pool)
    await _seed_installation(pool)
    await _seed_repo(pool, full_name="acme-org/ocellio", days_ago=30)
    pid = await _project(pool, repo="acme-org/ocellio", title="StillProj")
    await _seed_push(pool, project_id=pid, repo="acme-org/ocellio", days_ago=30)
    r = await _page(client_factory, seed_user, mint_session, "/projects", is_admin=False)
    assert '<span class="badge" title="GitHub ⚠ seit 30 Tagen still">GitHub ⚠ seit 30 Tagen still</span>' in r.text


@pytest.mark.asyncio
async def test_entity_raw_view_has_no_repo_connect_banner(
        pool, client_factory, seed_user, mint_session):
    """Task 8: the banner "Repo, aber kein Webhook" on the entity view is
    gone — the connection status lives as a badge on the project page."""
    pid = await _project(pool, repo="acme-org/ocellio")
    r = await _page(client_factory, seed_user, mint_session, f"/entities/{pid}?raw=1",
                    is_admin=True)
    assert r.status_code == 200
    assert "banner-warn" not in r.text
    assert f"/webhooks?project={pid}" not in r.text
    assert "keinen verbundenen Webhook" not in r.text


# ---- Legibility a43: head of the project page --------------------------------
# Key figures and last push line as two paragraphs instead of one long
# meta line; a long commit subject truncates with "…", the full one is in the
# title (a41 lesson: no truncated text without a tooltip).

_LONG_SUBJECT = ("feat(puls): Zaehler 2 nennt sein Ziel und die Zahl dort, gezaehlt nach den "
                 "Projektmengen wie der Explorer-Filter")


async def _detail_with_push(pool, client_factory, seed_user, mint_session, head_title):
    await _seed_app(pool)
    await _seed_installation(pool)
    await _seed_repo(pool, full_name="acme-org/ocellio", days_ago=0)
    pid = await _project(pool, repo="acme-org/ocellio")
    await _seed_push(pool, project_id=pid, repo="acme-org/ocellio", head_title=head_title)
    r = await _page(client_factory, seed_user, mint_session, f"/projects/{pid}", is_admin=False)
    assert r.status_code == 200
    return r.text


@pytest.mark.asyncio
async def test_head_counts_and_last_push_are_two_lines(
        pool, client_factory, seed_user, mint_session):
    html = await _detail_with_push(pool, client_factory, seed_user, mint_session, "feat: Login")
    meta = re.search(r'<p class="pd-meta">(.*?)</p>', html, re.S).group(1)
    push = re.search(r'<p class="pd-push">(.*?)</p>', html, re.S).group(1)
    assert "Entität" in meta and "Letzter Push" not in meta
    assert ('<span class="pd-push-t" title="feat: Login">Letzter Push gerade eben · main · '
            "1 Commit — „feat: Login“</span>") in push
    assert "↗ compare</a>" in push


@pytest.mark.asyncio
async def test_head_cuts_a_long_commit_subject_with_full_title(
        pool, client_factory, seed_user, mint_session):
    html = await _detail_with_push(pool, client_factory, seed_user, mint_session, _LONG_SUBJECT)
    push = re.search(r'<span class="pd-push-t" title="([^"]*)">([^<]*)</span>', html)
    assert push.group(1) == _LONG_SUBJECT
    shown = push.group(2).split(" — „", 1)[1].rstrip("“")
    assert shown.endswith("…") and len(shown) <= 60
    assert _LONG_SUBJECT.startswith(shown[:-1].rstrip())



# ---- Sort (owner 2026-12-08: "die sortierung muss dann einstellbar sein,
# neustes, ältestes etc.") ---------------------------------------------------

def test_order_rows_sorts_by_creation_and_name():
    from datetime import datetime, timedelta, timezone

    from ocellio.web.project_list import order_rows
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [{"id": "b", "name": "beta", "created_at": t0 + timedelta(days=2), "last_change": t0},
            {"id": "a", "name": "Alpha", "created_at": t0, "last_change": t0 + timedelta(days=5)},
            {"id": None, "name": "No project", "created_at": None, "last_change": t0},
            {"id": "c", "name": "gamma", "created_at": t0 + timedelta(days=1), "last_change": None}]
    ids = lambda sort: [r["id"] for r in order_rows(rows, [], sort)]   # noqa: E731
    assert ids("newest") == ["b", "c", "a", None]
    assert ids("oldest") == ["a", "c", "b", None]
    assert ids("name") == ["a", "b", "c", None]          # case-insensitive, "No project" last
    assert ids("activity") == ["a", "b", "c", None]      # by last movement when no window counts


@pytest.mark.asyncio
@pytest.mark.parametrize("query,active", [("", "activity"), ("?sort=newest", "newest"),
                                          ("?sort=bogus", "activity")])
async def test_sort_chip_marks_the_current_order(client_factory, seed_user, mint_session,
                                                 query, active):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects" + query)
    assert r.status_code == 200
    href = "/projects" if active == "activity" else f"/projects?sort={active}"
    assert f'<a class="chip is-active" href="{href}" aria-current="true">' in r.text
