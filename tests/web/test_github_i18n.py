"""GitHub status vocabulary and the admin pages in both languages (task 06b09311)."""
import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.integrations import github_app
from ocellio.web import i18n
from ocellio.web.github_text import LABELS, status_text


def test_every_status_label_is_listed_for_translation():
    labels = {v for v in github_app.STATUS_LABEL.values() if v and v != "GitHub ✓"}
    labels.add(github_app.REPO_UNASSIGNED_LABEL)
    assert labels <= set(LABELS)


def test_status_text_follows_the_ui_language():
    assert status_text("app_missing") == "GitHub app missing"
    assert status_text("unassigned") == "No project assigned"
    assert status_text("no_repo") == ""
    token = i18n.set_locale("de")
    try:
        assert status_text("app_missing") == "GitHub-App fehlt"
        assert status_text("unassigned") == "Kein Projekt zugeordnet"
        assert status_text("connected") == "GitHub ✓"
    finally:
        i18n._current.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("path,lang,expected", [
    ("/webhooks", "en", "Create a generic source"),
    ("/webhooks", "de", "Generische Quelle anlegen"),
    ("/integrations/github", "en", "Create GitHub app"),
    ("/integrations/github", "de", "GitHub-App anlegen"),
])
async def test_admin_pages_in_both_languages(client_factory, seed_user, mint_session,
                                             path, lang, expected):
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": lang}) as c:
        r = await c.get(path)
    assert r.status_code == 200
    assert expected in r.text
    assert f'<html lang="{lang}">' in r.text
