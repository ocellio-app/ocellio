"""Settings, admin and help pages on the shared grid (owner 2026-12-08: "bitte
durchgehend das grid und design durchsetzen"; spec 2026-07-21 §4: one head
anatomy on every page, inside the content column). The page title starts at
the same left edge as on Projects, and table cells with dates, IPs, numbers,
badges and buttons stay on one line instead of breaking ("Re / vo / ke").
"""
from __future__ import annotations

import pytest

PAGES = ["/settings", "/settings/profile", "/settings/sign-in", "/settings/agents",
         "/shares", "/users", "/settings/integrations", "/settings/logs", "/audit",
         "/audit/auth", "/webhooks", "/proposals", "/help"]
TABLE_PAGES = ["/settings/sign-in", "/settings/agents", "/users", "/audit", "/audit/auth",
               "/shares", "/webhooks"]

_H1_LEFT = "() => document.querySelector('main h1').getBoundingClientRect().left"

# Lines a cell's text occupies: the tops of its text rectangles, merged when
# they lie within a few pixels (a badge and its text sit on one line).
_MULTILINE_CELLS = """() => {
  const sel = 'table.entities td:not(:first-child):not(.wrap):not(.actions):not([colspan]),'
            + 'table.shares td:not(:first-child):not(.wrap):not(.actions):not([colspan])';
  return [...document.querySelectorAll(sel)]
    .filter(td => td.getClientRects().length && td.textContent.trim())
    .map(td => {
      const r = document.createRange(); r.selectNodeContents(td);
      const tops = [...r.getClientRects()].filter(x => x.width > 0)
        .map(x => x.top).sort((a, b) => a - b);
      let lines = 0, last = -1e9;
      for (const t of tops) { if (t - last > 6) { lines++; last = t; } }
      return [td.textContent.trim().replace(/\\s+/g, ' ').slice(0, 40), lines];
    })
    .filter(([, n]) => n > 1);
}"""


@pytest.mark.parametrize("width", [1440, 390])
def test_page_title_starts_where_projects_does(open_page, width):
    page, _ = open_page(width=width)
    page.goto("/projects", wait_until="networkidle")
    ref = page.evaluate(_H1_LEFT)
    off = {}
    for path in PAGES:
        page.goto(path, wait_until="networkidle")
        left = page.evaluate(_H1_LEFT)
        if abs(left - ref) > 1:
            off[path] = left
    assert off == {}, f"Projects title at {ref}px"


def test_table_cells_stay_on_one_line(open_page):
    page, _ = open_page(width=1440)
    broken = {}
    for path in TABLE_PAGES:
        page.goto(path, wait_until="networkidle")
        found = page.evaluate(_MULTILINE_CELLS)
        if found:
            broken[path] = found
    assert broken == {}
