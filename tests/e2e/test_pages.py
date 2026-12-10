"""Smoke: the Puls-v3 pages render cleanly against the seeded stack.

Per page and width: HTTP 200, no console error, no uncaught page error, no
CSP violation, no horizontal scrolling at 390 px, and the title of the one
secret node in no HTML/JSON response and not in the rendered DOM.
"""
from __future__ import annotations

import pytest

from e2e_stack import page_problems

WIDTHS = (390, 1440)


def _paths(summary) -> dict[str, str]:
    return {
        "pulse": "/pulse",
        "entities": "/entities",
        "entity": f"/entities/{summary.showcase_entity_id}",
        "projekte": "/projects",
        "projekt": f"/projects/{summary.showcase_project_id}",
    }


PAGES = ("pulse", "entities", "entity", "projekte", "projekt")


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("name", PAGES)
def test_page_renders_clean(open_page, demo_stack, name, width):
    page, watch = open_page(width=width)
    resp = page.goto(_paths(demo_stack.summary)[name], wait_until="networkidle")
    assert resp is not None and resp.status == 200
    assert page.locator("main").is_visible()
    assert page_problems(page, watch, demo_stack.summary, width=width,
                         overflow=False) == []


# The entity page used to scroll 60 px sideways here (raw actor UUID in a
# nowrap history line); fixed with a41 (ADR-Nachtrag 06abbdf3, point 6).
@pytest.mark.parametrize("name", PAGES)
def test_no_horizontal_scroll_at_390(open_page, demo_stack, name):
    page, watch = open_page(width=390)
    page.goto(_paths(demo_stack.summary)[name], wait_until="networkidle")
    assert watch.horizontal_overflow() <= 0


def test_pulse_shows_the_seeded_activity(open_page, demo_stack):
    """The seed is not empty where it matters: project tiles, feed rows and
    the admin decisions with open proposals (Puls v3)."""
    page, _ = open_page()
    page.goto("/pulse", wait_until="networkidle")
    html = page.content()
    assert "Pulse dashboard" in html            # a project tile
    assert "Merge: " in html                   # pending merge proposal (decisions)
    assert "pushed" in html                    # GitHub push line in the feed


def test_dark_theme_is_applied_before_paint(open_page):
    page, _ = open_page(theme="dark")
    page.goto("/pulse", wait_until="domcontentloaded")
    assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "dark"


def test_login_page_without_session(open_page, demo_stack):
    page, watch = open_page(width=390, authed=False)
    resp = page.goto("/login", wait_until="networkidle")
    assert resp is not None and resp.status == 200
    assert page_problems(page, watch, demo_stack.summary, width=390) == []


def test_graph_payload_never_carries_the_secret(open_page, demo_stack):
    """Guardrail control via the API the graph page uses: the payload never
    carries the secret, even for the admin session."""
    page, watch = open_page()
    page.goto("/graph", wait_until="networkidle")
    payload = page.evaluate("() => fetch('/api/graph').then(r => r.text())")
    assert demo_stack.summary.secret_title not in payload
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
