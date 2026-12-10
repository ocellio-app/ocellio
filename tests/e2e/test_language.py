"""UI language in the browser (owner decision 2026-11-28: the e2e net checks the
English default, plus one German smoke test). English is the default; the
ocellio_lang cookie switches the software to German — server-rendered text and
the strings scripts take from the /i18n catalog — while content keeps the
language it was written in.
"""
from __future__ import annotations

from e2e_stack import page_problems
from ocellio.web.i18n import LANG_COOKIE


def _side(page):
    return (page.locator("html").get_attribute("lang"),
            page.locator("#pd-ego-h").text_content().strip(),
            page.locator(".pd-side .ego-info").inner_text())


def test_english_by_default_german_by_cookie(open_page, demo_stack):
    pid = demo_stack.summary.showcase_project_id
    page, watch = open_page(width=1440)
    page.goto(f"/projects/{pid}", wait_until="networkidle")
    page.wait_for_selector(".ego-svg .ego-node", timeout=10_000)
    assert _side(page) == ("en", "Neighborhood", "Click a node for details.")
    title = page.locator(".pd-head h1").inner_text()

    page.context.add_cookies([{"name": LANG_COOKIE, "value": "de",
                               "url": demo_stack.base_url}])
    page.goto(f"/projects/{pid}", wait_until="networkidle")
    page.wait_for_selector(".ego-svg .ego-node", timeout=10_000)
    assert _side(page) == ("de", "Nachbarschaft", "Knoten anklicken für Details.")
    assert page.locator(".pd-head h1").inner_text() == title      # content as written
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
