"""Acceptance a43, known bug (owner 2026-10-08): pulse counter 2 named a global
number (e.g. 9) while its target showed the cross edges of the top project
(e.g. 12). The sub-line now names the target project and the number shown
there ("4 of them in …"), uncut at 390 and 1440, and the explorer of the
target repeats that number above its rows ("· 4 new since you").
"""
from __future__ import annotations

import re

import pytest

from e2e_stack import page_problems

FITS = "e => e.scrollWidth <= e.clientWidth + 1 && e.scrollHeight <= e.clientHeight + 1"


@pytest.mark.parametrize("width", [390, 1440])
def test_cross_counter_names_target_and_number(open_page, demo_stack, width):
    page, watch = open_page(width=width)
    page.goto("/pulse", wait_until="networkidle")
    card = page.locator("a.ctr-linked")
    sub = card.locator(".ctr-sub")
    m = re.fullmatch(r"(?:(\d+) of them|all) in (.+)", sub.inner_text())
    assert m, sub.inner_text()
    total = int(card.locator(".ctr-n").inner_text())
    n = int(m.group(1)) if m.group(1) else total
    assert 0 < n <= total
    assert sub.evaluate(FITS), "the target name is not cut off"
    card.click()
    page.wait_for_url(re.compile(r"\?kanten=cross#kanten$"))
    assert page.locator(".pd-head h1").inner_text() == m.group(2)
    caption = page.locator(".kx-caption")
    assert caption.is_visible()
    assert caption.inner_text().endswith(f"· {n} new since you")
    assert page.locator("#kanten details.kx-row .new-dot").count() == n
    assert page_problems(page, watch, demo_stack.summary, width=width) == []
