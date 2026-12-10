async def test_migrate_creates_core_tables(pool):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        )
    names = {r["table_name"] for r in rows}
    assert {"events", "nodes", "edges", "embeddings", "proposals",
            "schema_registry", "label_aliases", "contexts"} <= names


async def test_migrate_is_idempotent(pool):
    from ocellio.db.migrate import migrate
    applied_again = await migrate(pool)  # already migrated by fixture
    assert applied_again == []


async def test_migrate_creates_canonical_keys(pool):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'")
    assert "canonical_keys" in {r["table_name"] for r in rows}


async def test_migrate_creates_hnsw_index(pool):
    async with pool.acquire() as conn:
        idx = await conn.fetch(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'embeddings'")
    assert "embeddings_vec_idx" in {r["indexname"] for r in idx}


async def test_migrate_creates_tsvector_index(pool):
    async with pool.acquire() as conn:
        idx = await conn.fetch(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'nodes'")
    assert "nodes_search_tsv_idx" in {r["indexname"] for r in idx}


async def test_migrate_creates_auth_tables(pool):
    """0005_auth.sql must create all eight auth tables."""
    expected = {
        "users",
        "personal_tokens",
        "oauth_clients",
        "oauth_auth_codes",
        "oauth_access_tokens",
        "user_sessions",
        "passkeys",
        "share_tokens",
    }
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        )
    names = {r["table_name"] for r in rows}
    assert expected <= names


async def test_migrate_auth_unique_index_on_token_hash(pool):
    """personal_tokens.token_hash must have a UNIQUE index."""
    async with pool.acquire() as conn:
        idx = await conn.fetch(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE tablename = 'personal_tokens'"
        )
    index_defs = {r["indexname"]: r["indexdef"] for r in idx}
    # The UNIQUE constraint creates an index; verify it exists
    unique_names = [name for name, defn in index_defs.items() if "UNIQUE" in defn]
    assert any(
        name for name in unique_names
        if "token_hash" in index_defs.get(name, "")
    ), f"No UNIQUE index on personal_tokens.token_hash; found: {index_defs}"


async def test_migrate_users_has_no_token_hash_column(pool):
    """AUTH-2: users table must NOT have a token_hash column (no unscoped fallback)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'users' AND table_schema = 'public'"
        )
    columns = {r["column_name"] for r in rows}
    assert "token_hash" not in columns


async def test_migrate_personal_tokens_has_revoked_and_expires(pool):
    """personal_tokens must have both revoked_at and expires_at columns."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'personal_tokens' AND table_schema = 'public'"
        )
    columns = {r["column_name"] for r in rows}
    assert "revoked_at" in columns
    assert "expires_at" in columns


async def test_passkeys_has_device_name(pool):
    """0008 adds passkeys.device_name (v1-parity Device column on /passkeys)."""
    async with pool.acquire() as conn:
        cols = {r["column_name"] for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='passkeys'")}
    assert "device_name" in cols


async def test_webauthn_challenges_user_id_nullable(pool):
    """0007 makes webauthn_challenges.user_id nullable for usernameless login challenges."""
    async with pool.acquire() as conn:
        is_nullable = await conn.fetchval(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name='webauthn_challenges' AND column_name='user_id'"
        )
    assert is_nullable == "YES"
    # And a NULL-user_id challenge row can actually be inserted.
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO webauthn_challenges (user_id, purpose, challenge) "
            "VALUES (NULL, 'login', 'test-challenge')"
        )
        n = await conn.fetchval(
            "SELECT count(*) FROM webauthn_challenges WHERE user_id IS NULL")
    assert n == 1


async def test_share_tokens_has_entity_binding(pool):
    """0006 adds share_tokens.node_id (FK→nodes) + consumed_at for one-time shares."""
    async with pool.acquire() as conn:
        cols = {
            r["column_name"]: r["data_type"]
            for r in await conn.fetch(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name = 'share_tokens'"
            )
        }
    assert "node_id" in cols
    assert "consumed_at" in cols
    # FK to nodes exists
    async with pool.acquire() as conn:
        fk = await conn.fetchval(
            """SELECT 1 FROM information_schema.table_constraints tc
               JOIN information_schema.constraint_column_usage ccu
                 ON tc.constraint_name = ccu.constraint_name
               WHERE tc.table_name = 'share_tokens'
                 AND tc.constraint_type = 'FOREIGN KEY'
                 AND ccu.table_name = 'nodes'"""
        )
    assert fk == 1


async def test_migrate_creates_proposals_pending_unique_index(pool):
    """0016: partial unique index enforcing at most ONE pending proposal per
    (action_type, context, target_refs, target_strings)."""
    async with pool.acquire() as conn:
        idx = await conn.fetch(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'proposals'")
    assert "proposals_pending_uniq" in {r["indexname"] for r in idx}


async def test_0016_dedup_keeps_earliest_pending_row(pool):
    """0016's defensive dedup: against a pre-index violated state (duplicate pending
    rows for one key), re-running the migration SQL keeps the earliest
    (created_at, id) row, deletes the rest, and leaves decided rows untouched."""
    from pathlib import Path

    from ocellio.domain.ids import new_id

    sql = (Path(__file__).parents[1] / "migrations"
           / "0016_proposals_pending_unique.sql").read_text()
    refs = sorted([new_id(), new_id()])
    ids = [new_id() for _ in range(3)]          # uuid7 → ids[0] is the earliest
    rejected = new_id()
    async with pool.acquire() as conn:
        await conn.execute("DROP INDEX proposals_pending_uniq")
        for i, pid in enumerate(ids):
            await conn.execute(
                "INSERT INTO proposals (id, action_type, payload, confidence, status, "
                "proposed_by, target_refs, context, created_at) VALUES "
                "($1,'link','{}'::jsonb,0.5,'pending','t',$2,'dev',"
                " now() + make_interval(secs => $3))",
                pid, refs, float(i))
        await conn.execute(  # same key but decided — must survive the dedup
            "INSERT INTO proposals (id, action_type, payload, confidence, status, "
            "proposed_by, target_refs, context) VALUES "
            "($1,'link','{}'::jsonb,0.5,'rejected','t',$2,'dev')", rejected, refs)
        await conn.execute(sql)
        pending = await conn.fetch("SELECT id FROM proposals WHERE status='pending'")
        total = await conn.fetchval("SELECT count(*) FROM proposals")
        idx = await conn.fetch(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'proposals'")
    assert [r["id"] for r in pending] == [ids[0]]
    assert total == 2                            # earliest pending + the rejected row
    assert "proposals_pending_uniq" in {r["indexname"] for r in idx}


def test_migrate_cli_applies_against_the_configured_database(pool, pg_dsn):
    """a57: `python -m ocellio.db.migrate` lets the pre-deploy gate run a release's
    migrations against a restored copy of production before the real deploy."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src"
    env = {**os.environ, "OCELLIO_DATABASE_URL": pg_dsn, "PYTHONPATH": str(src)}
    done = subprocess.run([sys.executable, "-m", "ocellio.db.migrate"], env=env,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    # The fixture already migrated this database: nothing is pending.
    assert done.stdout.strip().splitlines()[-1] == "migrate: applied 0 migration(s)"


def test_migrate_cli_is_guarded(pool, pg_dsn, tmp_path):
    """a58: the CLI must not be a way around the guard — a pending migration
    without a backup is refused and nothing is applied."""
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    from ocellio.db.migrate import _resolve_migrations_dir

    d = tmp_path / "m"
    shutil.copytree(_resolve_migrations_dir(), d)
    (d / "9001_x.sql").write_text("ALTER TABLE contexts ADD COLUMN cli_probe text;")
    src = Path(__file__).resolve().parents[1] / "src"
    env = {**os.environ, "OCELLIO_DATABASE_URL": pg_dsn, "PYTHONPATH": str(src),
           "OCELLIO_MIGRATIONS_DIR": str(d), "OCELLIO_MIGRATION_BACKUP_TIMEOUT_S": "1"}
    env.pop("OCELLIO_MIGRATION_BACKUP_REQUIRED", None)
    done = subprocess.run([sys.executable, "-m", "ocellio.db.migrate"], env=env,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode != 0
    assert "MigrationBlocked" in done.stderr
