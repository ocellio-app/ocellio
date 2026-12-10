"""Browser test net (Release T): session-scoped seeded live stack + Playwright.

Runs only when named explicitly (pyproject norecursedirs):

    PYTHONPATH=src <e2e-venv>/bin/python -m pytest -p no:cacheprovider tests/e2e

The e2e venv carries the `e2e` extra (pytest-playwright) and Chromium
(README, Develop). Postgres comes from the pg_dsn fixture of
tests/conftest.py (testcontainers), the stack itself from e2e_stack.py — the
same code scripts/screenshots.py runs.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import pytest

import e2e_stack


_HERE = Path(__file__).resolve().parent


def pytest_collection_modifyitems(items):
    # The hook sees every item of the session, not just this directory's.
    for item in items:
        if _HERE in item.path.resolve().parents:
            item.add_marker(pytest.mark.e2e)


@pytest.fixture(scope="session")
def demo_stack(pg_dsn, tmp_path_factory):
    host = urlsplit(pg_dsn).hostname
    with e2e_stack.demo_stack(pg_dsn, tmp_path_factory.mktemp("e2e-server"),
                              extra_hosts={host} if host else None) as stack:
        yield stack


@pytest.fixture(scope="session")
def base_url(demo_stack):
    """Overrides pytest-base-url: every Playwright page targets the live stack."""
    return demo_stack.base_url


@pytest.fixture
def open_page(browser, demo_stack):
    """open_page(width=…, theme=…, authed=…, reduced_motion=…) → (page,
    PageWatch). Contexts are closed after the test."""
    contexts = []

    def _open(*, width: int = 1440, theme: str = "light", authed: bool = True,
              reduced_motion: str = "reduce"):
        ctx = e2e_stack.new_context(browser, demo_stack, width=width, theme=theme,
                                    authed=authed, reduced_motion=reduced_motion)
        contexts.append(ctx)
        page = ctx.new_page()
        return page, e2e_stack.PageWatch(page, demo_stack.base_url)

    yield _open
    for ctx in contexts:
        ctx.close()
