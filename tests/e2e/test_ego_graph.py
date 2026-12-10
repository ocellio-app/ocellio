"""The radial ego graph (ego.js): which kinds get a colour class and which
initial each node shows. Before a46 ego.js held its own palette; since F064
it reads kind_palette via data-ego-kinds. commit is themed since a44 (class
k-commit, initial "H" instead of the fallback "C"); a47 adds its legend row.
"""
from __future__ import annotations

from e2e_stack import page_problems
from ocellio.web.kind_palette import KIND_COLORS, KIND_INITIALS

THEMED = set(KIND_COLORS)               # commit included since a44


def test_ego_graph_themes_the_same_kinds(open_page, demo_stack):
    s = demo_stack.summary
    page, watch = open_page()
    with page.expect_response(lambda r: "/api/graph?" in r.url
                              and f"focus={s.showcase_project_id}" in r.url) as info:
        page.goto(f"/projects/{s.showcase_project_id}", wait_until="domcontentloaded")
    data = info.value.json()
    page.wait_for_selector(".ego-svg .ego-node")
    drawn = page.evaluate("""() => Array.from(document.querySelectorAll('.ego-svg .ego-node'))
      .map(g => [g.getAttribute('class'), g.querySelector('.ego-initial').textContent,
                 g.getAttribute('aria-label')])""")
    by_label = {f"{n['title']} — {n['kind'] or 'node'}": n for n in data["nodes"]}
    kinds = set()
    for cls, initial, label in drawn:
        # only the kind class and the focus mark are pinned here; other marks
        # (a43: "is-new" plus a " · …" suffix on the label) may come and go
        n = next(v for k, v in by_label.items() if label == k or label.startswith(k + " · "))
        kind = n["kind"]
        kinds.add(kind)
        tokens = cls.split()
        assert tokens[0] == "ego-node", label
        assert [t for t in tokens if t.startswith("k-")] == [
            "k-" + (kind if kind in THEMED else "none")], label
        assert ("is-focus" in tokens) is (n["id"] == s.showcase_project_id), label
        assert initial == (KIND_INITIALS[kind] if kind in THEMED else kind[0].upper()), label
    # the drawn neighbourhood holds commit nodes, themed since a44
    assert "commit" in kinds and len(kinds & THEMED) >= 3
    assert page_problems(page, watch, s, width=1440) == []
