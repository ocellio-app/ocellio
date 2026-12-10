import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_projekte_list_counts_exclude_secrets(client_factory, seed_user,
                                                    mint_session, seed_node):
    """The project list must not count or surface secret nodes (no existence/
    count leak). Two visible + one secret, all unparented → the 'Ohne Projekt'
    row counts exactly the two visible members."""
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="concept", title="C1")
    await seed_node(kind="concept", title="C2")
    await seed_node(kind="secret", title="SECRETLEAK", body="x")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    assert "2 Entitäten" in r.text          # secret excluded from the count
    assert "SECRETLEAK" not in r.text        # secret title never reaches the browser


@pytest.mark.asyncio
async def test_secret_absent_from_browse(client_factory, seed_user, mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="secret", title="DB password", body="hunter2")
    await seed_node(kind="SECRET", title="API key UPPER", body="sk-xyz")  # AUTH-3
    await seed_node(kind="concept", title="Normal")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/entities")
    assert "Normal" in r.text
    assert "DB password" not in r.text and "hunter2" not in r.text
    assert "API key UPPER" not in r.text and "sk-xyz" not in r.text


@pytest.mark.asyncio
async def test_secret_detail_404_for_non_admin(client_factory, seed_user, mint_session, seed_node):
    uid = await seed_user(is_admin=False)
    tok = await mint_session(uid)
    sid = await seed_node(kind="secret", title="S", body="topsecret")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/entities/{sid}")
    assert r.status_code == 404
    assert "topsecret" not in r.text


@pytest.mark.asyncio
async def test_secret_detail_redacted_body_for_admin(client_factory, seed_user,
                                                     mint_session, seed_node):
    uid = await seed_user(is_admin=True)
    tok = await mint_session(uid)
    sid = await seed_node(kind="secret", title="S", body="topsecret")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/entities/{sid}")
    assert r.status_code == 200
    assert "topsecret" not in r.text          # body never rendered
    assert "redacted" in r.text


@pytest.mark.asyncio
async def test_secret_peer_omitted_from_edges(client_factory, seed_user, mint_session,
                                              seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(kind="concept", title="Visible A")
    s = await seed_node(kind="secret", title="SecretPeer", body="x")
    await seed_edge(a, s)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/entities/{a}")
    assert r.status_code == 200
    assert "SecretPeer" not in r.text
