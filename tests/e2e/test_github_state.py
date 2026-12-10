"""The demo stack shows a configured GitHub App (Release T review): pushes in
the feed only exist for a configured app, so the admin page and the project
badges must show the connected state, not "App nicht eingerichtet"."""
from __future__ import annotations

from e2e_stack import page_problems


def test_integrations_page_shows_the_configured_app(open_page, demo_stack):
    page, watch = open_page()
    resp = page.goto("/integrations/github", wait_until="networkidle")
    assert resp is not None and resp.status == 200
    html = page.content()
    assert "Owner checklist" in html              # state B: app present
    assert "Secret can be decrypted" in html
    assert "Webhook confirmed" in html
    assert "OCELLIO_WEBHOOK_ENC_KEY is missing" not in html
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []


def test_projects_with_a_repo_read_connected(open_page, demo_stack):
    page, watch = open_page()
    page.goto("/projects", wait_until="networkidle")
    html = page.content()
    assert "GitHub ✓" in html
    assert "GitHub app missing" not in html
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
