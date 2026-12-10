"""Flash messages follow the UI language (task 06b09311).

The routes set flashes in English; the German catalog covers them. Refusals
from the auth layer carry English text and are translated via
``ocellio.web.refusals``: every message raised there must be listed.
"""
import ast
import json
import re
from http.cookies import SimpleCookie
from pathlib import Path

import pytest

from ocellio.auth import agents as auth_agents
from ocellio.auth.agents import AgentRefused
from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web import i18n
from ocellio.web.refusals import MESSAGES, refusal_text

AUTH = Path(auth_agents.__file__).parent
REFUSING_MODULES = ("agents.py", "principals_admin.py", "roles.py")


def _flash(resp) -> dict | None:
    jar = SimpleCookie()
    for h in resp.headers.get_list("set-cookie"):
        jar.load(h)
    m = jar.get("ocellio_flash")
    return json.loads(m.value) if m else None


def _refusal_messages() -> list[ast.expr]:
    """The message argument of every ``raise ...Refused(code, message)``."""
    found = []
    for name in REFUSING_MODULES:
        tree = ast.parse((AUTH / name).read_text())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
                    and getattr(node.exc.func, "id", "").endswith("Refused")
                    and len(node.exc.args) == 2):
                found.append(node.exc.args[1])
    return found


def test_every_auth_refusal_is_listed_for_translation():
    msgs = _refusal_messages()
    assert len(msgs) > 20  # the scan really sees the raise sites
    for arg in msgs:
        if isinstance(arg, ast.Constant):
            assert arg.value in MESSAGES, arg.value
        else:
            assert isinstance(arg, ast.JoinedStr)
            pattern = "".join(re.escape(v.value) if isinstance(v, ast.Constant) else ".+"
                              for v in arg.values)
            assert any(re.fullmatch(pattern, m) for m in MESSAGES), pattern


def test_formatted_refusals_match_their_listed_text():
    assert (f"Token lifetime must be 1–{auth_agents.MAX_LIFETIME_DAYS} days or blank."
            in MESSAGES)


def test_refusal_text_follows_the_ui_language():
    exc = AgentRefused("not_found", "Agent not found.")
    assert refusal_text(exc) == "Agent not found."
    token = i18n.set_locale("de")
    try:
        assert refusal_text(exc) == "Agent nicht gefunden."
        # Unknown text passes through unchanged instead of failing.
        assert refusal_text(AgentRefused("x", "Something new.")) == "Something new."
    finally:
        i18n._current.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("lang,expected", [
    ("en", "An agent gets read or write."),
    ("de", "Ein Agent bekommt Lesen oder Schreiben."),
])
async def test_refusal_flash_in_both_languages(client_factory, seed_user, mint_session,
                                               lang, expected):
    uid = await seed_user()
    cookies = {COOKIE_NAME: await mint_session(uid), CSRF_COOKIE: "t", "ocellio_lang": lang}
    async with client_factory(cookies) as c:
        r = await c.post("/agents/create", data={"csrf_token": "t", "name": "bot",
                                                 "permission": "admin"})
    assert r.status_code == 303
    assert _flash(r)["msg"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("lang,expected", [
    ("en", "Token not found."),
    ("de", "Token nicht gefunden."),
])
async def test_route_flash_in_both_languages(client_factory, seed_user, mint_session,
                                             lang, expected):
    uid = await seed_user()
    cookies = {COOKIE_NAME: await mint_session(uid), CSRF_COOKIE: "t", "ocellio_lang": lang}
    async with client_factory(cookies) as c:
        r = await c.post("/tokens/not-a-uuid/revoke", data={"csrf_token": "t"})
    assert r.status_code == 303
    assert _flash(r)["msg"] == expected
