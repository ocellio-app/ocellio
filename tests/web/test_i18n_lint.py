"""No German left outside the catalog (task 06b09311, acceptance "lint").

English is the source language, so a German word in templates, scripts or web
code means a text that bypasses the catalog. The check looks for German
letters (ä ö ü ß) outside comments, docstrings and translation calls; English
text without a marker is not caught here, the parity test and review cover it.
Help is a document with one template per language: _help_de.html is German
on purpose.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web"
GERMAN = re.compile(r"[äöüÄÖÜß]")
MARKERS = {"_", "N_", "gettext", "ngettext"}


def _python_hits(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    skip: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)):
            skip.add(id(body[0].value))
        if isinstance(node, ast.Call):
            fn = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            if fn in MARKERS:
                skip.update(id(sub) for arg in node.args for sub in ast.walk(arg))
    return [f"{path.name}:{n.lineno}: {n.value[:60]!r}" for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and id(n) not in skip and GERMAN.search(n.value)]


def test_web_python_has_no_german_outside_the_catalog():
    hits = [h for p in sorted(WEB.glob("*.py")) for h in _python_hits(p)]
    assert hits == []


def _template_text(src: str) -> str:
    src = re.sub(r"\{#.*?#\}", "", src, flags=re.S)
    src = re.sub(r"\{%-?\s*trans\b.*?endtrans\s*-?%\}", "", src, flags=re.S)
    src = re.sub(r"_\(\s*(\"[^\"]*\"|'[^']*')", "_(", src)
    src = re.sub(r"<!--.*?-->", "", src, flags=re.S)
    return src


def test_templates_have_no_german_outside_the_catalog():
    hits = []
    for path in sorted((WEB / "templates").glob("*.html")):
        if path.name == "_help_de.html":
            continue
        for i, line in enumerate(_template_text(path.read_text()).splitlines(), 1):
            if GERMAN.search(line):
                hits.append(f"{path.name}: {line.strip()[:80]}")
    assert hits == []



def test_scripts_have_no_german_outside_the_catalog():
    hits = []
    for path in sorted((WEB / "static").glob("*.js")):
        if path.name.endswith(".min.js"):
            continue
        src = re.sub(r"/\*.*?\*/", "", path.read_text(), flags=re.S)
        for i, line in enumerate(src.splitlines(), 1):
            code = re.sub(r"(^|\s)//.*$", "", line)
            code = re.sub(r"ocellio\.tn?\(\s*(\"[^\"]*\"|'[^']*')", "ocellio.t(", code)
            if GERMAN.search(code):
                hits.append(f"{path.name}:{i}: {line.strip()[:80]}")
    assert hits == []
