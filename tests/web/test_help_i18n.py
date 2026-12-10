"""Help is a document: one template per language (task 06b09311).

Both versions must keep the same structure, so neither falls behind."""
import re
from pathlib import Path

import pytest

from ocellio.auth.sessions import COOKIE_NAME

TEMPLATES = Path(__file__).resolve().parents[2] / "src/ocellio/web/templates"


def _shape(name: str) -> dict:
    s = (TEMPLATES / name).read_text()
    return {
        "h2": len(re.findall(r"<h2>", s)),
        "pre": s.count("<pre>"),
        "p": s.count("<p "),
        "hrefs": sorted(re.findall(r'href="([^"]+)"', s)),
        "endpoint": s.count("{{ mcp_endpoint }}"),
        "admin": s.count("{% if is_admin %}"),
        "commands": sorted(re.findall(r"(?:save_entity|connect_repo|claude mcp add)\(?", s)),
    }


def test_help_versions_have_the_same_structure():
    assert _shape("_help_en.html") == _shape("_help_de.html")


@pytest.mark.asyncio
@pytest.mark.parametrize("lang,head,title", [
    ("en", "Help", "How ocellio works"),
    ("de", "Hilfe", "So funktioniert ocellio"),
])
async def test_help_page_follows_the_ui_language(client_factory, seed_user, mint_session,
                                                 lang, head, title):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": lang}) as c:
        r = await c.get("/help")
    assert r.status_code == 200
    # Same page head as every page (spec 2026-07-21 §4); the article title is h2.
    assert f"<h1>{head}</h1>" in r.text
    assert f"<h2>{title}</h2>" in r.text
