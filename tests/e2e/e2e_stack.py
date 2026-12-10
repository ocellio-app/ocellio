"""Seeded live stack for the browser net and the screenshot tool (Release T).

One implementation, two callers: tests/e2e/conftest.py wraps it as session
fixtures, scripts/screenshots.py uses it directly — no second copy.

Stack = own database in a pgvector Postgres (testcontainers) → migrate →
demo seed (ops/demo_seed.py) → frozen database clock → admin session →
`uvicorn ocellio.api:app` as a subprocess on a free port (stub embedder).

Frozen clock: the pages compute "vor 3 Std", day buckets and the 14-day
window from SQL now(). The stack installs demo_clock.now() returning DEMO_NOW
and puts that schema before pg_catalog in the database's search_path, so
every unqualified now() of the app — and nothing else — answers DEMO_NOW.
Column defaults stay bound to pg_catalog.now(); rows the app writes during a
run (sessions, share audit events) therefore carry wall-clock times, which is
why the session row is re-stamped below and share pages are visited last.
Together with the fixed `now` of the seed and a fixed browser clock this makes
screenshots and style dumps reproducible on any day.
"""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
from cryptography.fernet import Fernet

from ocellio.auth.sessions import COOKIE_NAME, create_session
from ocellio.auth.tokens import hash_token
from ocellio.db.migrate import migrate
from ocellio.db.pool import make_pool
from ocellio.ops.demo_seed import SeedSummary, assert_local_target, seed_demo

REPO = Path(__file__).resolve().parents[2]
DEMO_NOW = datetime(2026, 9, 29, 14, 30, tzinfo=timezone.utc)
# Same image and credentials as the pg_dsn fixture in tests/conftest.py (the
# pytest path uses that fixture; this copy serves scripts/screenshots.py).
PG_IMAGE = "pgvector/pgvector:pg16"
# Random ids the app would show (session list on /einstellungen, share list
# on /shares) are pinned so repeated runs render identical pages.
SESSION_ID = uuid.UUID("5e551011-0000-4000-8000-000000000001")
# Chromium rasterises antialiased edges (rounded corners) with several threads
# in parallel; measured on 2026-09-29: the same page gave up to three different
# PNGs across fresh contexts, one raster thread without GPU compositing gave
# one. Screenshots launch with these, the smoke tests do not need them.
DETERMINISTIC_ARGS = ("--num-raster-threads=1", "--disable-gpu", "--disable-gpu-compositing",
                      "--disable-partial-raster", "--disable-skia-runtime-opts",
                      "--force-color-profile=srgb", "--font-render-hinting=none",
                      "--disable-lcd-text")
_DOCKER_DESKTOP_SOCK = os.path.expanduser("~/.docker/run/docker.sock")


@dataclass(frozen=True)
class Stack:
    base_url: str
    dsn: str
    summary: SeedSummary
    session_token: str
    log_path: Path


# ------------------------------------------------------------------ database

@contextmanager
def postgres() -> Iterator[str]:
    """Throwaway pgvector container for callers outside pytest."""
    from testcontainers.postgres import PostgresContainer

    if "DOCKER_HOST" not in os.environ and os.path.exists(_DOCKER_DESKTOP_SOCK):
        os.environ["DOCKER_HOST"] = f"unix://{_DOCKER_DESKTOP_SOCK}"
    with PostgresContainer(image=PG_IMAGE, username="ocellio", password="ocellio",
                           dbname="ocellio", driver=None) as pg:
        yield pg.get_connection_url()


async def _create_database(admin_dsn: str) -> str:
    """A database of its own: the `pool` fixture of the unit tests drops the
    public schema of the shared one before every test."""
    name = f"demo_e2e_{uuid.uuid4().hex[:10]}"
    conn = await asyncpg.connect(admin_dsn)
    try:
        await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()
    return urlunsplit(urlsplit(admin_dsn)._replace(path=f"/{name}"))


async def _freeze_clock(dsn: str, now: datetime) -> None:
    dbname = urlsplit(dsn).path.lstrip("/")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("CREATE SCHEMA IF NOT EXISTS demo_clock")
        await conn.execute(
            "CREATE OR REPLACE FUNCTION demo_clock.now() RETURNS timestamptz "
            f"LANGUAGE sql STABLE AS $$ SELECT '{now.isoformat()}'::timestamptz $$")
        await conn.execute(f'ALTER DATABASE "{dbname}" SET search_path = '
                           '"$user", public, demo_clock, pg_catalog')
    finally:
        await conn.close()


async def _admin_session(dsn: str, summary: SeedSummary) -> str:
    """Like mint_session in tests/web/conftest.py. A new connection, so the
    frozen now() also stamps expires_at; the default-stamped columns are set
    to DEMO_NOW by hand (they show on /einstellungen)."""
    conn = await asyncpg.connect(dsn)
    try:
        token = await create_session(conn, summary.admin_id)
        await conn.execute("UPDATE user_sessions SET id = $2, created_at = now(), "
                           "last_active = now() WHERE token_hash = $1",
                           hash_token(token), SESSION_ID)
    finally:
        await conn.close()
    return token


async def prepare_database(admin_dsn: str, *, now: datetime = DEMO_NOW,
                           extra_hosts: set[str] | None = None,
                           webhook_enc_key: str | None = None,
                           ) -> tuple[str, SeedSummary, str]:
    dsn = await _create_database(admin_dsn)
    assert_local_target(dsn, extra_hosts=extra_hosts or ())
    pool = await make_pool(dsn)
    try:
        await migrate(pool)
        summary = await seed_demo(pool, now=now, webhook_enc_key=webhook_enc_key)
    finally:
        await pool.close()
    await _freeze_clock(dsn, now)
    return dsn, summary, await _admin_session(dsn, summary)


async def mint_share(dsn: str, summary: SeedSummary, node_id: str, *, index: int = 0) -> str:
    """One-time share token for the public /share page, inserted like the
    step-up flow would (shares.py) — a real share needs a passkey ceremony.
    Permanent (expires_at NULL): /shares renders the countdown from the
    wall clock, a permanent share reads 'permanent' on every day."""
    token = "sh_" + uuid.uuid4().hex + uuid.uuid4().hex[:11]
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO share_tokens (id, token_hash, user_id, node_id, context, "
            "allowed_kinds, expires_at, created_at) SELECT $4, $1, $2::uuid, n.id, n.context, "
            "ARRAY[n.kind], NULL, now() FROM nodes n WHERE n.id = $3::uuid",
            hash_token(token), summary.admin_id, node_id,
            uuid.UUID(f"5a4e0000-0000-4000-8000-{index:012d}"))
    finally:
        await conn.close()
    return token


# -------------------------------------------------------------------- server

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_healthy(url: str, proc: subprocess.Popen, log_path: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited ({proc.returncode}):\n{log_path.read_text()[-3000:]}")
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"server not healthy after {timeout}s:\n{log_path.read_text()[-3000:]}")


@contextmanager
def live_server(dsn: str, log_dir: Path, *, port: int | None = None,
                timeout: float = 60.0,
                webhook_enc_key: str | None = None) -> Iterator[tuple[str, Path]]:
    """uvicorn on 127.0.0.1. A fixed port keeps the host in rendered URLs
    (MCP endpoint on /help) stable between runs; default: any free port.
    webhook_enc_key: the key the seed sealed the GitHub App secret with."""
    port = port or _free_port()
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ,
           "OCELLIO_DATABASE_URL": dsn,
           **({"OCELLIO_WEBHOOK_ENC_KEY": webhook_enc_key} if webhook_enc_key else {}),
           "OCELLIO_STUB_SIDECAR": "true",           # in-process StubEmbedder, no sidecar
           "OCELLIO_CURATOR_TRIGGER_ENABLED": "false",   # no curator worker in this stack
           "PYTHONPATH": os.pathsep.join(filter(None, [str(REPO / "src"),
                                                       os.environ.get("PYTHONPATH")]))}
    log_path = log_dir / f"uvicorn-{port}.log"
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "ocellio.api:app", "--host", "127.0.0.1",
             "--port", str(port)], env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            _wait_healthy(url, proc, log_path, timeout)
            yield url, log_path
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


@contextmanager
def demo_stack(admin_dsn: str, log_dir: Path, *, now: datetime = DEMO_NOW,
               extra_hosts: set[str] | None = None, port: int | None = None) -> Iterator[Stack]:
    # A fresh Fernet key per stack, only in this process and the server's env:
    # the demo GitHub App's secret is readable there ("Secret entschlüsselbar").
    key = Fernet.generate_key().decode()
    dsn, summary, token = asyncio.run(
        prepare_database(admin_dsn, now=now, extra_hosts=extra_hosts, webhook_enc_key=key))
    with live_server(dsn, log_dir, port=port, webhook_enc_key=key) as (url, log_path):
        yield Stack(base_url=url, dsn=dsn, summary=summary, session_token=token,
                    log_path=log_path)


# ------------------------------------------------------------------- browser

_WATCH_JS = """
window.__csp = [];
document.addEventListener('securitypolicyviolation', function (e) {
  window.__csp.push(e.violatedDirective + ' ' + (e.blockedURI || '') + ' ' + (e.sample || ''));
});
"""


def new_context(browser, stack: Stack, *, width: int, theme: str, authed: bool = True,
                height: int = 900, reduced_motion: str = "reduce"):
    """Browser context with a deterministic look: viewport, theme (theme.js
    reads localStorage 'ocellio-theme' before paint), reduced motion (tests of
    motion itself pass "no-preference"), German locale, Berlin time zone, the
    browser clock fixed at DEMO_NOW and — for authed contexts — the admin
    session cookie."""
    ctx = browser.new_context(
        base_url=stack.base_url, viewport={"width": width, "height": height},
        device_scale_factor=1, color_scheme=theme, reduced_motion=reduced_motion,
        locale="de-DE", timezone_id="Europe/Berlin")
    ctx.clock.set_fixed_time(stack.summary.now)
    ctx.add_init_script(
        f"try {{ localStorage.setItem('ocellio-theme', '{theme}'); }} catch (e) {{}}\n"
        + _WATCH_JS)
    if authed:
        ctx.add_cookies([{"name": COOKIE_NAME, "value": stack.session_token,
                          "url": stack.base_url, "httpOnly": True, "secure": True,
                          "sameSite": "Lax"}])
    return ctx


class PageWatch:
    """Collects what a page must not produce: console errors, uncaught page
    errors, CSP violations (console + securitypolicyviolation) and the bodies
    of same-origin responses (secret-title check)."""

    def __init__(self, page, base_url: str) -> None:
        self.page, self.base_url = page, base_url
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []
        self.responses: list = []
        page.on("console", self._on_console)
        page.on("pageerror", lambda exc: self.page_errors.append(str(exc)))
        page.on("response", self._on_response)

    def _on_console(self, msg) -> None:
        if msg.type == "error":
            self.console_errors.append(msg.text)

    def _on_response(self, resp) -> None:
        if resp.url.startswith(self.base_url):
            self.responses.append(resp)

    def csp_violations(self) -> list[str]:
        from_console = [t for t in self.console_errors if "Content Security Policy" in t]
        return from_console + list(self.page.evaluate("() => window.__csp || []"))

    def bodies(self) -> Iterator[tuple[str, str]]:
        for resp in self.responses:
            ctype = resp.headers.get("content-type", "")
            if resp.request.resource_type in ("document", "fetch", "xhr") \
                    or "json" in ctype or "html" in ctype:
                try:
                    yield resp.url, resp.text()
                except Exception:   # noqa: BLE001 — redirects carry no body
                    continue

    def horizontal_overflow(self) -> int:
        return int(self.page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"))


def secret_needles(summary: SeedSummary) -> dict[str, str]:
    """What of the one secret must never show: the full title, its first two
    words (a truncated title) and its id (a link or a data attribute)."""
    return {"title": summary.secret_title,
            "title-prefix": " ".join(summary.secret_title.split()[:2]),
            "id": summary.secret_id}


def page_problems(page, watch: PageWatch, summary: SeedSummary, *, width: int,
                  overflow: bool = True) -> list[str]:
    """Everything a clean page must not show: uncaught errors, console errors,
    CSP violations, horizontal scrolling at phone width (unless overflow=False),
    any secret needle in the DOM or in any same-origin response. Empty = clean."""
    problems = [f"page error: {e}" for e in watch.page_errors]
    problems += [f"csp: {v}" for v in watch.csp_violations()]
    problems += [f"console: {e}" for e in watch.console_errors
                 if "Content Security Policy" not in e]
    if overflow and width <= 390 and (extra := watch.horizontal_overflow()) > 0:
        problems.append(f"horizontal scroll at {width}px: {extra}px")
    needles = secret_needles(summary)
    dom = page.content()
    problems += [f"secret {label} in the rendered DOM"
                 for label, needle in needles.items() if needle in dom]
    for url, body in watch.bodies():
        problems += [f"secret {label} in {url}"
                     for label, needle in needles.items() if needle in body]
    return problems
