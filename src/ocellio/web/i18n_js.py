"""Catalog for the browser scripts (task 06b09311).

Scripts mark UI text with ``ocellio.t("…")`` and ``ocellio.tn("…", "…", n)``
(static/i18n.js). At first use the server extracts exactly those messages from
static/*.js and serves their translations as a small script per language:
``/i18n/<version>/<lang>.js`` sets ``window.ocellioI18n``. English needs no
catalog, every message is its own English text.

The version is a hash of the served catalog, so it lives in the PATH: the CDN
in front of ocellio ignores query strings in its cache key (see ASSET_V).
"""
from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path

from babel.messages.extract import extract_from_dir

from ocellio.web import i18n

STATIC = Path(__file__).parent / "static"
JS_KEYWORDS = {"ocellio.t": None, "ocellio.tn": (1, 2)}
JS_METHOD_MAP = [("d3.v7.min.js", "ignore"), ("*.js", "javascript")]


@lru_cache(maxsize=1)
def js_messages() -> tuple[str | tuple[str, str], ...]:
    """Every message the scripts ask for, in source order, without repeats."""
    seen: dict[str | tuple[str, str], None] = {}
    for _fn, _ln, message, _comments, _ctx in extract_from_dir(
            str(STATIC), method_map=JS_METHOD_MAP, keywords=JS_KEYWORDS):
        seen.setdefault(message, None)
    return tuple(seen)


@lru_cache(maxsize=None)
def catalog_script(lang: str) -> bytes:
    """``window.ocellioI18n = {...};`` for a supported language (empty for en).
    Plural entries carry both forms: ``"msg": ["one", "many"]``."""
    entries: dict[str, str | list[str]] = {}
    if lang != i18n.DEFAULT_LOCALE:
        tr = i18n._TRANSLATIONS[lang]
        for msg in js_messages():
            if isinstance(msg, tuple):
                entries[msg[0]] = [tr.ngettext(msg[0], msg[1], 1),
                                   tr.ngettext(msg[0], msg[1], 2)]
            else:
                entries[msg] = tr.gettext(msg)
    body = json.dumps(entries, ensure_ascii=False, sort_keys=True)
    return f"window.ocellioI18n={body};\n".encode()


@lru_cache(maxsize=1)
def catalog_version() -> str:
    h = hashlib.sha256()
    for lang in i18n.SUPPORTED_LOCALES:
        h.update(catalog_script(lang))
    return h.hexdigest()[:12]
