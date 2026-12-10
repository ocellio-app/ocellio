"""No plaintext credential in ocellio's own token formats in tracked files.

Incident 06ace4e0: the admin token stood in two handover docs on main from
2026-05-31 to 2026-10-13. GitHub's secret scanning does not know the formats
pt_/ot_/or_/st_/whk_ (prefix + 32 base62 chars), so this test is the guard.
Test fixtures under tests/ are exempt (they hold made-up values).
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOKEN_RE = re.compile(r"(?<![0-9A-Za-z])(pt|ot|or|st|whk)_[0-9A-Za-z]{32}(?![0-9A-Za-z])")


def _tracked_files() -> list[str]:
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True,
                             check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [p for p in out.decode().split("\0") if p and not p.startswith("tests/")]


def test_no_plaintext_tokens_in_tracked_files():
    hits = []
    for rel in _tracked_files():
        path = ROOT / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for no, line in enumerate(text.splitlines(), 1):
            for m in TOKEN_RE.finditer(line):
                hits.append(f"{rel}:{no} ({m.group(1)}_…)")  # never the value
    assert not hits, "plaintext token in tracked files: " + ", ".join(hits)


def test_pattern_catches_each_format():
    for prefix in ("pt", "ot", "or", "st", "whk"):
        assert TOKEN_RE.search(f"x {prefix}_{'Ab1' * 10}cd y")
    assert not TOKEN_RE.search("pt_" + "a" * 31)          # too short
    assert not TOKEN_RE.search("xpt_" + "a" * 32)         # part of a longer word
