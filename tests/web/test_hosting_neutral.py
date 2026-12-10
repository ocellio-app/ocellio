"""The product names no hosting platform (owner 2026-12-10: "es gibt auf den
Seiten immermal wieder hinweise auf coolify - diese müssen weg und produkt
neutral formuliert sein, wir wissen nicht wo der User sein ocellio betreibt.
wenn wir OSS sind, muss es neutral sein"). Every UI string lives in the
templates, the scripts and the German catalog (test_i18n.py keeps the catalog
complete), so these files cover what a person sees; self-hosting docs too."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "src" / "ocellio" / "web"
VENDORS = re.compile(r"coolify|traefik|hetzner|netcup|portainer|dokploy|caprover", re.I)
# Hosts of this deployment: the leak guard checks every public file against
# the CI secret LEAK_GUARD_PRIVATE_DOMAINS (scripts/leak_guard.py), so the
# names are not repeated here.


def _ui_files():
    yield from (WEB / "templates").rglob("*.html")
    yield from (WEB / "static").glob("*.js")
    yield WEB / "locales" / "de" / "LC_MESSAGES" / "messages.po"


def test_ui_names_no_hosting_platform():
    hits = {str(p.relative_to(ROOT)): sorted({m.group(0) for m in VENDORS.finditer(p.read_text())})
            for p in _ui_files()}
    assert {k: v for k, v in hits.items() if v} == {}


def test_self_hosting_docs_are_neutral():
    """Docs may list examples side by side (README: "Caddy, Traefik, nginx"), but
    never present the platform this deployment happens to use as the way."""
    for name in ("README.md", "docs/quickstart.md", ".env.example", "scripts/gen-env.sh",
                 "Dockerfile", "sidecar/Dockerfile"):
        assert not re.search(r"coolify", (ROOT / name).read_text(), re.I), name
