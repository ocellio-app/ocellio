#!/usr/bin/env python3
"""Acceptance screenshots + style dumps against the seeded demo stack (Release T).

Starts the same stack as the browser net (tests/e2e/e2e_stack.py: Postgres
container, demo seed, frozen clock, uvicorn), visits every page at every
width and theme and writes full-page PNGs plus manifest.json. With --styles
it also dumps the computed styles of all visible elements per shot. --compare
diffs two such directories (style diff + byte comparison of the PNGs — Pillow
is not in the lock) and exits 1 on any difference.

Run with the e2e extras installed (README, Develop):

    PYTHONPATH=src ../.venv-e2e/bin/python scripts/screenshots.py --out /tmp/shots --styles
    PYTHONPATH=src ../.venv-e2e/bin/python scripts/screenshots.py --compare A B

Determinism: fixed seed and seed-now, database now() frozen to it, browser
clock fixed, reduced motion + CSS animations disabled, fonts awaited, the D3
graph waited until its layout stops moving, a fresh browser context per shot,
one Chromium raster thread (e2e_stack.DETERMINISTIC_ARGS), a fixed server
port (the host shows in rendered URLs), pinned session/share ids. Share pages
consume a one-time token and write an audit event, so they run last.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[1]
WIDTHS = (390, 1440)
THEMES = ("light", "dark")
PORT = 18765                  # fixed: the host:port shows up in rendered URLs
HEIGHTS = {390: 844}          # viewport height; full-page shots grow beyond it


@dataclass(frozen=True)
class PageSpec:
    name: str
    path: str                  # {entity} {project} {share} are filled from the seed
    authed: bool = True


# Order matters: /share consumes a token and writes an audit event → last.
PAGES: tuple[PageSpec, ...] = (
    PageSpec("pulse", "/pulse"),
    PageSpec("entities", "/entities"),
    PageSpec("entity", "/entities/{entity}"),
    PageSpec("projekte", "/projekte"),
    PageSpec("projekt", "/projekte/{project}"),
    PageSpec("graph", "/graph"),
    PageSpec("board", "/projekte/{project}/board"),
    PageSpec("help", "/help"),
    PageSpec("einstellungen", "/einstellungen"),
    PageSpec("shares", "/shares"),
    PageSpec("users", "/users"),
    PageSpec("audit", "/audit"),
    PageSpec("audit-auth", "/audit/auth"),
    PageSpec("proposals", "/proposals"),
    PageSpec("webhooks", "/webhooks"),
    PageSpec("github", "/integrations/github"),
    PageSpec("not-found", "/entities/00000000-0000-7000-8000-000000000000"),
    PageSpec("login", "/login", authed=False),
    PageSpec("share", "/share/{share}", authed=False),
)
DEFAULT_PAGES = ",".join(p.name for p in PAGES)

STYLE_PROPS = (
    "display", "position", "z-index", "box-sizing", "width", "height",
    "margin-top", "margin-right", "margin-bottom", "margin-left",
    "padding-top", "padding-right", "padding-bottom", "padding-left",
    "border-top", "border-right", "border-bottom", "border-left", "border-radius",
    "outline", "box-shadow", "color", "background-color", "background-image",
    "opacity", "font-family", "font-size", "font-weight", "font-style", "line-height",
    "letter-spacing", "text-transform", "text-decoration-line", "text-align",
    "white-space", "flex-direction", "flex-wrap", "justify-content", "align-items",
    "gap", "grid-template-columns", "overflow-x", "overflow-y", "visibility",
    "cursor", "transform", "fill", "stroke",
)

# Stable DOM path = tag + #id (stops there) or :nth-of-type among same-tag
# siblings; classes are recorded separately so a renamed class shows as a diff
# instead of breaking every path. Inside the D3 canvas positions are SVG
# attributes, not styles — only the <svg> itself is recorded.
_STYLES_JS = """(props) => {
  const path = (el) => {
    const parts = [];
    while (el && el.nodeType === 1) {
      let seg = el.tagName.toLowerCase();
      if (el.id) { parts.unshift(seg + '#' + el.id); break; }
      const p = el.parentElement;
      if (p) {
        const same = Array.from(p.children).filter(c => c.tagName === el.tagName);
        if (same.length > 1) seg += ':nth-of-type(' + (same.indexOf(el) + 1) + ')';
      }
      parts.unshift(seg);
      el = p;
    }
    return parts.join('>');
  };
  const styles = [], index = new Map(), elements = [];
  const origin = location.origin;
  for (const el of document.querySelectorAll('body, body *')) {
    if (el.closest('#graph-svg') && el.id !== 'graph-svg') continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    const s = {};
    for (const p of props) s[p] = cs.getPropertyValue(p).split(origin).join('');
    const key = JSON.stringify(s);
    if (!index.has(key)) { index.set(key, styles.length); styles.push(s); }
    elements.push({path: path(el), cls: el.getAttribute('class') || '',
                   box: [Math.round(r.left + scrollX), Math.round(r.top + scrollY),
                         Math.round(r.width), Math.round(r.height)],
                   style: index.get(key)});
  }
  return {styles, elements};
}"""

_GRAPH_JS = """() => Array.from(document.querySelectorAll('#graph-svg g[transform]'))
  .map(g => g.getAttribute('transform')).join('|')"""


# ------------------------------------------------------------------ capture

def _settle_graph(page, timeout: float = 30.0) -> None:
    """The force layout runs ~300 ticks; wait until three samples in a row agree."""
    deadline, prev, stable = time.monotonic() + timeout, None, 0
    while time.monotonic() < deadline:
        cur = page.evaluate(_GRAPH_JS)
        stable = stable + 1 if cur and cur == prev else 0
        if stable >= 3:
            return
        prev = cur
        page.wait_for_timeout(250)
    raise RuntimeError("graph layout did not settle")


def _git_state() -> dict:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True,
                              check=False).stdout.strip()
    return {"head": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain"))}


def _png_size(data: bytes) -> list[int]:
    width, height = struct.unpack(">II", data[16:24])     # IHDR follows the signature
    return [width, height]


def _shoot(browser, stack, spec: PageSpec, width: int, theme: str, out: Path, *,
           styles: bool, share_tokens: list[str]) -> dict:
    import e2e_stack

    shot_id = f"{spec.name}__{width}__{theme}"
    fill = {"entity": stack.summary.showcase_entity_id,
            "project": stack.summary.showcase_project_id}
    if "{share}" in spec.path:
        fill["share"] = share_tokens.pop()
    path = spec.path.format(**fill)
    ctx = e2e_stack.new_context(browser, stack, width=width, theme=theme,
                                authed=spec.authed, height=HEIGHTS.get(width, 900))
    try:
        page = ctx.new_page()
        watch = e2e_stack.PageWatch(page, stack.base_url)
        resp = page.goto(path, wait_until="networkidle")
        page.evaluate("() => document.fonts.ready.then(() => true)")
        if spec.name == "graph":
            _settle_graph(page)
        png = out / "png" / f"{shot_id}.png"
        data = page.screenshot(path=str(png), full_page=True, animations="disabled",
                               caret="hide")
        record = {"id": shot_id, "page": spec.name, "path": path if spec.name != "share"
                  else "/share/<token>", "width": width, "theme": theme,
                  "status": resp.status if resp else None,
                  "png": f"png/{shot_id}.png", "sha256": hashlib.sha256(data).hexdigest(),
                  "size": _png_size(data),
                  "problems": e2e_stack.page_problems(page, watch, stack.summary, width=width)}
        if styles:
            dump = page.evaluate(_STYLES_JS, list(STYLE_PROPS))
            (out / "styles" / f"{shot_id}.json").write_text(
                json.dumps(dump, ensure_ascii=False, sort_keys=True))
            record["styles"] = f"styles/{shot_id}.json"
        return record
    finally:
        ctx.close()


@contextmanager
def _demo_stack(log_dir: Path, *, port: int) -> Iterator:
    """Own throwaway container + seeded stack. Its host is allowed for the
    seed's host guard, as the pytest fixture does (tests/e2e/conftest.py):
    outside Docker Desktop the container host is not localhost."""
    import e2e_stack

    with e2e_stack.postgres() as admin_dsn:
        host = urlsplit(admin_dsn).hostname
        with e2e_stack.demo_stack(admin_dsn, log_dir, port=port,
                                  extra_hosts={host} if host else None) as stack:
            yield stack


def capture(out: Path, pages: list[PageSpec], widths: list[int], themes: list[str], *,
            styles: bool, port: int) -> int:
    sys.path.insert(0, str(REPO / "tests" / "e2e"))
    import e2e_stack
    from playwright.sync_api import sync_playwright

    from ocellio.web.templates import ASSET_V

    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            raise SystemExit(f"port {port} is in use — pass --port (same value for runs "
                             "you want to compare)")
    (out / "png").mkdir(parents=True, exist_ok=True)
    if styles:
        (out / "styles").mkdir(exist_ok=True)
    shots: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="shots-server-") as logs, \
            _demo_stack(Path(logs), port=port) as stack:
        # One-time share tokens up front: the sync Playwright API owns the
        # event loop once it runs, asyncio.run() is not possible inside it.
        n_share = sum("{share}" in p.path for p in pages) * len(widths) * len(themes)
        share_tokens = [asyncio.run(e2e_stack.mint_share(
            stack.dsn, stack.summary, stack.summary.showcase_entity_id, index=i))
            for i in range(n_share)]
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=list(e2e_stack.DETERMINISTIC_ARGS))
            try:
                for spec in pages:
                    for width in widths:
                        for theme in themes:
                            record = _shoot(browser, stack, spec, width, theme, out,
                                            styles=styles, share_tokens=share_tokens)
                            flag = f"  !! {len(record['problems'])} problem(s)" \
                                if record["problems"] else ""
                            print(f"{record['id']:<32} {record['status']} "
                                  f"{record['sha256'][:12]}{flag}")
                            shots.append(record)
            finally:
                version = browser.version
                browser.close()
    manifest = {"tool": "scripts/screenshots.py", "format": 1,
                "seed_now": stack.summary.now.isoformat(), "asset_v": ASSET_V,
                "base_url": stack.base_url,
                "git": _git_state(), "browser": f"chromium {version}",
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "shots": shots}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    problems = sum(len(s["problems"]) for s in shots)
    print(f"{len(shots)} shots → {out}" + (f" ({problems} page problems, see manifest)"
                                          if problems else ""))
    return 0


# ------------------------------------------------------------------ compare

# Every static release bumps ASSET_V, so each url() moves to a new
# /assets/<v>/ path while the file behind it stays the same: compare the file,
# not the cache-buster.
_ASSET_PATH = re.compile(r"/assets/[^/\"')\s]+/")


def _load_styles(root: Path, rel: str) -> dict[str, dict]:
    dump = json.loads((root / rel).read_text())
    out: dict[str, dict] = {}
    for el in dump["elements"]:
        style = {prop: _ASSET_PATH.sub("/assets/<v>/", value)
                 for prop, value in dump["styles"][el["style"]].items()}
        out[el["path"]] = {"class": el["cls"], "box": el["box"], **style}
    return out


def _style_diff(a: dict[str, dict], b: dict[str, dict]) -> list[str]:
    lines = [f"- {p}" for p in sorted(a.keys() - b.keys())]
    lines += [f"+ {p}" for p in sorted(b.keys() - a.keys())]
    for path in sorted(a.keys() & b.keys()):
        for prop in sorted(a[path].keys() | b[path].keys()):
            va, vb = a[path].get(prop), b[path].get(prop)
            if va != vb:
                lines.append(f"~ {path} {prop}: {va} → {vb}")
    return lines


def compare(dir_a: Path, dir_b: Path, *, report: Path | None, limit: int) -> int:
    man_a = json.loads((dir_a / "manifest.json").read_text())
    man_b = json.loads((dir_b / "manifest.json").read_text())
    shots_a = {s["id"]: s for s in man_a["shots"]}
    shots_b = {s["id"]: s for s in man_b["shots"]}
    result: dict[str, dict] = {}
    for shot_id in sorted(shots_a.keys() | shots_b.keys()):
        sa, sb = shots_a.get(shot_id), shots_b.get(shot_id)
        if sa is None or sb is None:
            result[shot_id] = {"missing_in": "A" if sa is None else "B"}
            continue
        entry: dict = {}
        png_a = (dir_a / sa["png"]).read_bytes()
        png_b = (dir_b / sb["png"]).read_bytes()
        if png_a != png_b:
            entry["png"] = {"a": {"size": _png_size(png_a), "sha256": sa["sha256"]},
                            "b": {"size": _png_size(png_b), "sha256": sb["sha256"]}}
        if sa.get("styles") and sb.get("styles"):
            diff = _style_diff(_load_styles(dir_a, sa["styles"]),
                               _load_styles(dir_b, sb["styles"]))
            if diff:
                entry["styles"] = diff
        elif sa.get("styles") or sb.get("styles"):
            entry["styles"] = ["style dump only on one side"]
        if entry:
            result[shot_id] = entry
    for shot_id, entry in result.items():
        print(f"DIFF {shot_id}")
        if "missing_in" in entry:
            print(f"  missing in {entry['missing_in']}")
        if "png" in entry:
            print(f"  png: {entry['png']['a']['size']} → {entry['png']['b']['size']} "
                  f"(bytes differ)")
        for line in entry.get("styles", [])[:limit]:
            print(f"  {line}")
        if len(entry.get("styles", [])) > limit:
            print(f"  … {len(entry['styles']) - limit} more style differences")
    if report:
        report.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    total = len(shots_a.keys() | shots_b.keys())
    print(f"{total - len(result)}/{total} shots identical" +
          (f", {len(result)} with differences" if result else ""))
    return 1 if result else 0


# --------------------------------------------------------------------- CLI

def _csv(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts/screenshots.py",
        description="Screenshots + style dumps of the seeded demo stack, or --compare two runs.")
    parser.add_argument("--out", type=Path, help="output directory (capture mode)")
    parser.add_argument("--pages", default=DEFAULT_PAGES,
                        help=f"comma list of page names (default: all: {DEFAULT_PAGES})")
    parser.add_argument("--widths", default=",".join(map(str, WIDTHS)))
    parser.add_argument("--themes", default=",".join(THEMES))
    parser.add_argument("--port", type=int, default=PORT,
                        help=f"server port (default {PORT}; keep it equal between compared runs)")
    parser.add_argument("--styles", action="store_true",
                        help="also dump computed styles of all visible elements")
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("DIR_A", "DIR_B"),
                        help="diff two capture directories; exit 1 on any difference")
    parser.add_argument("--report", type=Path, help="with --compare: write the diff as JSON")
    parser.add_argument("--limit", type=int, default=40,
                        help="with --compare: style lines printed per shot")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.compare:
        return compare(*args.compare, report=args.report, limit=args.limit)
    if args.out is None:
        parser.error("--out is required unless --compare is given")
    by_name = {p.name: p for p in PAGES}
    unknown = [n for n in _csv(args.pages) if n not in by_name]
    if unknown:
        parser.error(f"unknown page(s): {', '.join(unknown)} (known: {DEFAULT_PAGES})")
    wanted = set(_csv(args.pages))
    pages = [p for p in PAGES if p.name in wanted]        # keep the safe order
    themes = _csv(args.themes)
    if not set(themes) <= set(THEMES):
        parser.error(f"themes must be among {THEMES}")
    return capture(args.out, pages, [int(w) for w in _csv(args.widths)], themes,
                   styles=args.styles, port=args.port)


if __name__ == "__main__":
    sys.exit(main())
