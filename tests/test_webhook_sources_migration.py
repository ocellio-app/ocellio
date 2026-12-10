import pytest


@pytest.mark.asyncio
async def test_webhook_sources_table_and_constraints(pool):
    async with pool.acquire() as conn:
        # github row: secret_enc set, secret_hash null — OK
        await conn.execute(
            "INSERT INTO webhook_sources (name, slug, type, secret_enc, target_context) "
            "VALUES ('gh', 'gh-1', 'github', '\\x00'::bytea, 'dev')")
        # generic row: secret_hash set, secret_enc null — OK
        await conn.execute(
            "INSERT INTO webhook_sources (name, slug, type, secret_hash, target_context) "
            "VALUES ('gen', 'gen-1', 'generic', 'abc', 'dev')")
        # CHECK violation: github with secret_hash instead of secret_enc
        with pytest.raises(Exception):
            await conn.execute(
                "INSERT INTO webhook_sources (name, slug, type, secret_hash, target_context) "
                "VALUES ('bad', 'bad-1', 'github', 'abc', 'dev')")
        # slug UNIQUE
        with pytest.raises(Exception):
            await conn.execute(
                "INSERT INTO webhook_sources (name, slug, type, secret_hash, target_context) "
                "VALUES ('dup', 'gen-1', 'generic', 'xyz', 'dev')")


def test_settings_have_webhook_fields():
    from ocellio.settings import settings
    assert settings.max_webhook_sources == 50
    assert hasattr(settings, "webhook_enc_key")
