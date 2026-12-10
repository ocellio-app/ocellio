#!/usr/bin/env python3
"""Leak guard for the public tree (task 06b09312-01e1).

Fails when a tracked file that goes public names internal infrastructure:
internal domains and hosts, private IPv4 addresses, or e-mail addresses
outside the documentation domains.

    python scripts/leak_guard.py            # exit 1 and a list on findings
    python scripts/leak_guard.py --count    # findings per category only

The internal domains and hosts are not in this file: they come from the
environment variable LEAK_GUARD_PRIVATE_DOMAINS (comma-separated), in CI from
the repository secret of the same name, so the list itself never becomes
public. Without it the guard fails in CI (exit 2, fail closed) and warns
locally, where it still checks private IPs and e-mail addresses.

Files that stay in the private ops repository (PRIVATE_PATHS) are skipped.
Findings print path, line and category, never the matched text.
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Stay private (decision 2026-11-28, document 06b0a910).
PRIVATE_PATHS = (
    "nas/*", "scripts/verify_deploy.py",
    "scripts/send_test_mail.py", "docs/HANDOVER-*", "docs/ROADMAP-*",
    "docs/plans/*", "docs/specs/*", "docs/superpowers/*", "docs/decisions/*",
    "docs/userflow-map.html", "tests/backup/test_nas_pull.py",
    "tests/test_verify_deploy.py", "tests/backup/test_image_pins.py",
)
# This guard and its test spell out sample addresses and IPs.
SELF = ("scripts/leak_guard.py", "tests/test_leak_guard.py")
BINARY = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2", ".pdf", ".mo")

ENV_DOMAINS = "LEAK_GUARD_PRIVATE_DOMAINS"
# A domain, a host or a single name: labels of letters, digits and hyphens.
_NAME = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*$")
ALLOWED_MAIL_DOMAINS = ("example.com", "example.org", "example.net", "localhost", "test.dev",
                        "github.com")
ALLOWED_MAIL_TLDS = (".test", ".invalid", ".example", ".internal", ".ocellio")
# Generic private addresses (docs, Docker defaults, CIDR bases) are fine; a
# real LAN address outside these is what leaks.
GENERIC_PRIVATE = ("10.0.0.", "172.16.0.", "172.17.0.", "172.18.0.", "192.168.0.")

PATTERNS = {
    "private-ip": re.compile(
        r"(?<![\d.])(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
        r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![\d.])"),
    # The last label must be letters: user@10.0.0.7 in a DSN is no address.
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})\b"),
}


class ConfigError(ValueError):
    """LEAK_GUARD_PRIVATE_DOMAINS is set but malformed."""


def private_domains(environ=os.environ) -> tuple[str, ...] | None:
    """The internal domains and hosts from LEAK_GUARD_PRIVATE_DOMAINS, or None
    when it is unset or empty. Error messages never repeat the values."""
    names = [n.strip().lower() for n in environ.get(ENV_DOMAINS, "").split(",") if n.strip()]
    if not names:
        return None
    for i, name in enumerate(names, 1):
        if not _NAME.match(name):
            raise ConfigError(f"{ENV_DOMAINS}: entry {i} is not a domain or host name")
    return tuple(names)


def _domain_pattern(domains: tuple[str, ...]) -> re.Pattern[str] | None:
    if not domains:
        return None
    return re.compile(
        r"\b(?:[a-z0-9-]+\.)*(?:" + "|".join(map(re.escape, domains)) + r")\b", re.I)


def _in_ci(environ=os.environ) -> bool:
    return environ.get("CI", "").lower() == "true" or environ.get("GITHUB_ACTIONS") == "true"


def _public_files() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout.split()
    return [f for f in out
            if f not in SELF and not f.endswith(BINARY)
            and not any(fnmatch.fnmatch(f, p) for p in PRIVATE_PATHS)]


def _mail_allowed(domain: str) -> bool:
    d = domain.lower()
    return (d in ALLOWED_MAIL_DOMAINS or d.endswith(ALLOWED_MAIL_TLDS)
            or any(d.endswith("." + a) for a in ALLOWED_MAIL_DOMAINS))


def scan_text(text: str, domains: tuple[str, ...] = ()) -> list[tuple[int, str]]:
    """(line number, category) for every finding in `text`; `domains` are the
    internal domains and hosts (see private_domains)."""
    patterns = dict(PATTERNS)
    if (internal := _domain_pattern(domains)) is not None:
        patterns = {"internal-domain": internal, **patterns}
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        for cat, pat in patterns.items():
            for m in pat.finditer(line):
                if cat == "email" and _mail_allowed(m.group(1)):
                    continue
                if cat == "private-ip" and m.group(0).startswith(GENERIC_PRIVATE):
                    continue
                found.append((n, cat))
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--count", action="store_true", help="only counts per category")
    args = ap.parse_args()
    try:
        domains = private_domains()
    except ConfigError as exc:
        print(f"leak guard: {exc}", file=sys.stderr)
        return 2
    if domains is None:
        if _in_ci():
            print(f"leak guard: {ENV_DOMAINS} is not set. In CI it comes from the repository "
                  "secret of the same name; without it internal domains cannot be checked, "
                  "so the job fails (fail closed).", file=sys.stderr)
            return 2
        print(f"leak guard: warning: {ENV_DOMAINS} is not set, internal domains are NOT "
              "checked (private IPs and e-mail addresses are).", file=sys.stderr)
        domains = ()
    findings: list[tuple[str, int, str]] = []
    for f in _public_files():
        try:
            text = (ROOT / f).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        findings += [(f, n, cat) for n, cat in scan_text(text, domains)]
    if args.count:
        by_cat = Counter(cat for _, _, cat in findings)
        files = len({f for f, _, _ in findings})
        print(f"{len(findings)} finding(s) in {files} file(s): {dict(by_cat)}")
    else:
        for f, n, cat in findings:
            print(f"{f}:{n}: {cat}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
