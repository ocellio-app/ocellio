"""Projekte v3, review a43: text in an open or hovered explorer row stays at
4.5:1 or more in both themes — the grey time and the revoked text sit on
--raised there, and the links of the open panel too (explorer.css header,
a41 lesson "Kontrast ≥ 4.5:1 Text").

The scan comes from readability.py (a43): it paints colours on a canvas, so the
cross badge and the relation pill on their oklab fills are checked too — the
first version of this test skipped them — and every text keeps 12 px.
"""
from __future__ import annotations

import pytest

from e2e_stack import page_problems
from readability import problems, scan

OPEN = "#kanten details.kx-row[open]"


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_open_explorer_rows_keep_text_contrast(open_page, demo_stack, theme):
    page, watch = open_page(width=1440, theme=theme)
    page.goto(f"/projects/{demo_stack.summary.showcase_project_id}", wait_until="networkidle")
    rows = page.locator("#kanten details.kx-row")
    revoked = page.locator("#kanten details.kx-row.is-invalid")
    assert revoked.count() >= 1
    for row in (rows.first, revoked.first):
        row.locator("summary").click()
    assert page.locator(OPEN).count() == 2
    assert problems(scan(page, f"{OPEN} *")) == []
    # Hover puts a closed row on the same --raised background.
    closed = page.locator("#kanten details.kx-row:not([open])").first
    closed.locator("summary").hover()
    assert problems(scan(page, "#kanten details.kx-row:not([open]) > summary:hover *")) == []
    assert page_problems(page, watch, demo_stack.summary, width=1440) == []
