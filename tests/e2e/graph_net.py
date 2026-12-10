"""Shared helpers for the /graph browser net: the payload behind the current
view, the requests the graph modules fire, and JS snapshots of what they drew.

The snapshots read SVG attributes, classes and element styles straight from
the DOM, so the tests pin behaviour, not source. a46 wrote them against the
v1 drawing; a47 (Graph v3, Spec §5.6) moved them to the v3 anatomy: nodes are
``g.gn`` with state classes, edges ``line.g-edge``, hulls ``a.g-hull``, and
the page asks /api/graph with ``timeline=1`` (ended edges of the last 14
days ride along; "now" shows only edges without valid_to).
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit

NODE = "#graph-svg g.gn"
EDGE = "#graph-svg line.g-edge"
GRAPH_API = re.compile(r"/api/graph(\?|$)")


def is_graph(url: str) -> bool:
    return bool(GRAPH_API.search(url))


def graph_api(page, predicate: Callable[[str], bool] = lambda url: True):
    return page.expect_response(lambda r: is_graph(r.url) and predicate(r.url))


def moved_api(page):
    return page.expect_response(lambda r: "/api/graph/moved" in r.url)


def graph_requests(page) -> list[str]:
    """Every /api/graph request URL from now on (clear() the list between steps)."""
    seen: list[str] = []
    page.on("request", lambda r: seen.append(r.url) if is_graph(r.url) else None)
    return seen


def load(page, path: str = "/graph") -> dict:
    """Open path and return the /api/graph payload the page rendered. Only a
    response of the document at that path counts: the page before it may still
    be fetching /api/graph — since a44 the entity page loads its ego graph
    (focus=&depth=2) at once on the desktop, and that response, caught here,
    would be gone with the navigation."""
    target = urlsplit(path).path
    with page.expect_response(lambda r: is_graph(r.url)
                              and urlsplit(r.frame.url).path == target) as info:
        page.goto(path, wait_until="domcontentloaded")
    data = info.value.json()
    if data["nodes"]:
        page.wait_for_function("n => document.querySelectorAll(%r).length === n" % NODE,
                               arg=len(data["nodes"]))
        page.wait_for_function("() => document.getElementById('graph-stand-count').textContent")
    return data


@contextmanager
def rerender(page) -> Iterator[None]:
    """Wait until the graph has replaced the SVG root (a real re-render)."""
    page.evaluate("() => { window.__oldRoot = document.getElementById('graph-root'); }")
    yield
    page.wait_for_function(
        "() => { const r = document.getElementById('graph-root');"
        " return r && r !== window.__oldRoot; }")


def index_of(data: dict, node_id: str) -> int:
    return next(i for i, n in enumerate(data["nodes"]) if n["id"] == node_id)


def now_edges(data: dict) -> list[dict]:
    """The edges of "now": the payload minus the ended time-travel edges."""
    return [e for e in data["edges"] if not e.get("valid_to")]


def neighbours(data: dict, node_id: str) -> list[tuple[str, str, str]]:
    """(peer, relation, dir) over the edges of "now", in payload order."""
    rows = []
    for e in now_edges(data):
        if e["source"] == node_id:
            rows.append((e["target"], e["relation"], "out"))
        elif e["target"] == node_id:
            rows.append((e["source"], e["relation"], "in"))
    return rows


def edges_label(n: int) -> str:
    return f"{n} edge" if n == 1 else f"{n} edges"


def nodes_label(n: int) -> str:
    return f"{n} node" if n == 1 else f"{n} nodes"


_NODES_JS = """(sel) => Array.from(document.querySelectorAll(sel)).map(g => {
  const a = (el, n) => el && el.getAttribute(n);
  const main = g.querySelector(':scope > circle.gn-c');
  const init = g.querySelector(':scope > text.gn-i');
  const label = document.querySelector('#graph-svg text.gn-l[data-for="' + CSS.escape(g.getAttribute('data-id')) + '"]');
  const cs = getComputedStyle(main);
  return {
    id: g.getAttribute('data-id'), cls: g.getAttribute('class'),
    r: a(main, 'r'), stroke: a(main, 'stroke'),
    fill: cs.fill, strokeCss: cs.stroke, sw: cs.strokeWidth,
    initial: init && init.textContent, initialColor: a(init, 'color'),
    label: label && label.textContent,
    labelShown: !!label && g.style.display !== 'none' && getComputedStyle(label).display !== 'none',
    glow: !!g.querySelector(':scope > circle.gn-glow'),
    ring: !!g.querySelector(':scope > circle.gn-ring'),
    halo: !!g.querySelector(':scope > circle.gn-halo'),
    opacity: getComputedStyle(g).opacity, display: g.style.display,
    transform: a(g, 'transform'),
  };
})"""

_EDGES_JS = """(sel) => Array.from(document.querySelectorAll(sel)).map(l => {
  const cs = getComputedStyle(l);
  return {cls: l.getAttribute('class'), display: l.style.display, stroke: cs.stroke,
          sw: cs.strokeWidth, op: cs.strokeOpacity, dash: cs.strokeDasharray,
          anim: cs.animationName};
})"""


def node_snapshot(page) -> list[dict]:
    return page.evaluate(_NODES_JS, NODE)


def edge_snapshot(page) -> list[dict]:
    return page.evaluate(_EDGES_JS, EDGE)


def classes(snap: dict) -> set[str]:
    return set((snap["cls"] or "").split())


def root_transform(page) -> str:
    return page.evaluate("() => document.getElementById('graph-root').getAttribute('transform')")


def zoom_k(page) -> float:
    return page.evaluate("() => d3.zoomTransform(document.getElementById('graph-svg')).k")


def wheel_zoom(page, delta: int = -300) -> None:
    """One wheel gesture over the middle of the canvas (d3.zoom applies it at once)."""
    before = zoom_k(page)
    box = page.locator("#graph-svg").bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.45, box["y"] + box["height"] * 0.55)
    page.mouse.wheel(0, delta)
    page.wait_for_function("k => d3.zoomTransform(document.getElementById('graph-svg')).k !== k",
                           arg=before)
    page.wait_for_timeout(300)               # d3.zoom ends a wheel gesture after 150 ms idle


def settle(page, timeout_ms: int = 30_000) -> None:
    """Wait until the force layout stops moving (four equal samples in a row)."""
    page.evaluate("() => { window.__settle = []; }")
    page.wait_for_function(
        """() => {
          const s = Array.from(document.querySelectorAll('#graph-svg g.gn'))
            .map(g => g.getAttribute('transform')).join('|');
          window.__settle = (window.__settle || []).concat([s]).slice(-4);
          const w = window.__settle;
          return w.length === 4 && w.every(x => x === w[0]);
        }""", polling=250, timeout=timeout_ms)


def translate_of(transform: str) -> tuple[float, float]:
    m = re.match(r"translate\(([-\d.e]+),\s*([-\d.e]+)\)", transform)
    assert m, transform
    return float(m.group(1)), float(m.group(2))


def scale_of(transform: str) -> float:
    m = re.search(r"scale\(([-\d.e]+)\)", transform)
    return float(m.group(1)) if m else 1.0


def mouse(locator, event_type: str, x: float = 0, y: float = 0) -> None:
    """A real MouseEvent with coordinates (Playwright's dispatch_event builds a
    plain Event for mouseenter, without clientX/clientY)."""
    locator.evaluate("(el, a) => el.dispatchEvent(new MouseEvent(a[0], "
                     "{clientX: a[1], clientY: a[2]}))", [event_type, x, y])


def select(page, i: int, **init) -> None:
    page.locator(NODE).nth(i).dispatch_event("click", init or None)


def panel_rows(page) -> list[tuple[str, str]]:
    rows = page.locator("#graph-panel-neighbors .gp-row")
    return [(rows.nth(k).locator(".rel-label").text_content(),
             rows.nth(k).locator(".gp-row-title").text_content())
            for k in range(rows.count())]


def trail(page) -> list[tuple[str, str | None]]:
    chips = page.locator("#graph-panel-trail .graph-trail-chip")
    return [(chips.nth(k).text_content(), chips.nth(k).get_attribute("aria-current"))
            for k in range(chips.count())]


def chip_text(title: str) -> str:
    return title[:18] + "…" if len(title) > 18 else title


def slider(page) -> int:
    return int(page.locator("#graph-slider").input_value())


def stand(page) -> str:
    return page.locator("#graph-stand-value").text_content()
