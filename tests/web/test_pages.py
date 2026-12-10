import uuid

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.templates import ASSET_V


@pytest.mark.asyncio
async def test_login_page_is_public(client_factory):
    async with client_factory() as c:
        r = await c.get("/login")
    assert r.status_code == 200
    # Initial mode: the passkey button, then the token form (task 06ad32b8-f988).
    assert "Personal token or admin token" in r.text
    assert "Continue" in r.text
    assert 'id="login-btn"' in r.text
    assert "csrf_token" in r.text


@pytest.mark.asyncio
async def test_dashboard_requires_session(client_factory):
    async with client_factory() as c:
        r = await c.get("/dashboard")
    assert r.status_code == 302
    assert r.headers["location"].startswith("/login")


@pytest.mark.asyncio
async def test_login_redirect_preserves_next(client_factory):
    async with client_factory() as c:
        r = await c.get("/entities")
    assert r.status_code == 302
    assert r.headers["location"] == "/login?next=/entities"


@pytest.mark.asyncio
async def test_revoked_session_redirects(pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE user_sessions SET revoked_at=now()")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/dashboard")
    assert r.status_code == 302


@pytest.mark.asyncio
async def test_entity_detail_renders_body_and_edges(client_factory, seed_user,
                                                    mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="Node A", body="body of A")
    b = await seed_node(title="Node B")
    await seed_edge(a, b, label="depends_on")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/entities/{a}")
    assert r.status_code == 200
    assert "body of A" in r.text
    assert "Node B" in r.text and "depends_on" in r.text


@pytest.mark.asyncio
async def test_entity_detail_renders_markdown_and_share_link(client_factory, seed_user,
                                                            mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(title="MD node", body="## Heading\n\n- item one\n- item two")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/entities/{a}")
    assert r.status_code == 200
    assert "<h2>Heading</h2>" in r.text          # markdown rendered, not raw '## Heading'
    assert "<li>item one</li>" in r.text
    assert "markdown-body" in r.text
    # inline Share affordance on the article (v1 parity): step-up button + entity binding
    assert 'id="share-entity-btn"' in r.text
    assert f'data-entity-id="{a}"' in r.text
    assert "Share (step-up passkey)" in r.text
    assert "/share.js" in r.text                 # inline flow script loaded


@pytest.mark.asyncio
async def test_entity_detail_secret_has_no_share_button(client_factory, seed_user,
                                                       mint_session, seed_node):
    uid = await seed_user(is_admin=True)   # only an admin can view a secret detail page
    tok = await mint_session(uid)
    a = await seed_node(kind="secret", title="API key")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/entities/{a}")
    # admin can view a secret detail page, but it must never offer a share affordance
    assert "Secrets cannot be shared." in r.text  # v1-verbatim copy
    assert 'id="share-entity-btn"' not in r.text


@pytest.mark.asyncio
async def test_entity_detail_404(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/entities/{uuid.uuid4()}")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_entity_detail_non_uuid_is_404_not_500(client_factory, seed_user, mint_session):
    """A malformed id must 404 (not 500 from a raw ::uuid cast)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/entities/not-a-uuid")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_graph_and_shares_pages_render(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        g = await c.get("/graph")
        s = await c.get("/shares")
    assert g.status_code == 200 and 'id="graph-svg"' in g.text
    assert s.status_code == 200 and "Shared links" in s.text
    # S5-D Task 2: the Shares page headings/labels are German now.
    assert "Active" in s.text and "Redeemed" in s.text and "Expired / revoked" in s.text


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_graph_page_v1_layout(client_factory, seed_user, mint_session):
    """v1 parity (plexus graph.ts renderGraphPage): viewport-locked flex layout,
    150px legend (Graph heading, Context select defaulting to 'all', 14 kind
    checkboxes with TYPE_COLORS swatches, Meta section), D3 stage + tooltip,
    vendored d3 — all CSP-clean (no inline style=, no inline <script>)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/graph")
    assert r.status_code == 200
    t = r.text
    # page-scoped body class drives the v1 headExtra viewport lock via graph.css
    assert 'class="graph-page"' in t
    # legend panel with the heading + micro-labels, German since a47 (WP-4 F058)
    assert 'id="graph-legend"' in t
    assert ">Filter</span>" in t and 'for="graph-context-filter">Kontext</label>' in t
    assert '<h1 class="sr-only">Graph</h1>' in t      # Graph v3: full height, no page head
    assert ">Arten</div>" in t and ">Zahlen</div>" in t
    # context filter: single 'alle' option server-side, populated client-side
    assert 'id="graph-context-filter"' in t
    assert '<option value="">alle</option>' in t
    # all 14 kind checkboxes with the v1 palette (spot-check colors + initials)
    assert t.count("data-kind-filter=") == 15                # commit since a47
    for kind, color in [("concept", "#4a7a9b"), ("fact", "#7a4a9b"),
                        ("decision", "#9b7a4a"), ("template", "#4a9b7a"),
                        ("secret", "#9b4a4a"), ("config", "#6b7a9b"),
                        ("project", "#4a7a4a"), ("task", "#9b9b4a"),
                        ("document", "#5a6a8a"), ("note", "#8a8a5a"),
                        ("inbox_item", "#7a8a9a"), ("user", "#9a7a7a"),
                        ("tag", "#7a9a8a"), ("skill", "#c97a3a"),
                        ("commit", "#6a8a6a")]:
        assert f'data-kind-filter="{kind}"' in t, kind
        assert color in t, color
    assert ">#</text>" in t  # tag initial is the hash glyph (v1 TYPE_INITIALS)
    assert 'id="graph-meta"' in t
    # D3 stage: svg + tooltip; d3 stays vendored under the versioned mount
    assert 'id="graph-container"' in t and 'id="graph-svg"' in t
    assert 'id="graph-tooltip"' in t
    assert f'src="/assets/{ASSET_V}/d3.v7.min.js"' in t
    assert f'src="/assets/{ASSET_V}/graph.js"' in t
    # strict CSP: nothing inline
    assert "style=" not in t


@pytest.mark.asyncio
async def test_login_page_redirects_active_session(client_factory, seed_user,
                                                   mint_session):
    """A signed-in user opening /login goes straight to the dashboard (e.g.
    fresh from bootstrap) instead of staring at a useless login form."""
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/login")
    assert r.status_code == 302
    assert r.headers["location"] == "/dashboard"
