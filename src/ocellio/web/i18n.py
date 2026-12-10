"""UI language for the web shell (task 06b09311, owner 2026-11-27).

English is the source language and the default; German comes from
``locales/de/LC_MESSAGES/messages.po``. Only the software is translated:
entries, titles, kinds, contexts and other content keep the language they
were written in.

The language of a request comes from the ``ocellio_lang`` cookie (set by the
language switch); without it the UI is English. No browser auto-detection, so
English stays the default for everyone. The middleware puts the language into
a context variable, so templates (Jinja i18n extension) and Python code
(flash messages) read the same value through ``gettext``.

The .po file is compiled in memory at import: no binary .mo in the repo.
"""
from __future__ import annotations

import contextvars
from io import BytesIO
from pathlib import Path

from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po
from babel.support import NullTranslations, Translations
from starlette.types import ASGIApp, Receive, Scope, Send

SUPPORTED_LOCALES: tuple[str, ...] = ("en", "de")
DEFAULT_LOCALE = "en"
LANG_COOKIE = "ocellio_lang"
LANG_COOKIE_MAX_AGE = 400 * 24 * 3600  # browsers cap cookies at 400 days

LOCALES_DIR = Path(__file__).parent / "locales"

_current: contextvars.ContextVar[str] = contextvars.ContextVar(
    "ocellio_ui_lang", default=DEFAULT_LOCALE)


def _load(lang: str) -> NullTranslations:
    po = LOCALES_DIR / lang / "LC_MESSAGES" / "messages.po"
    if not po.is_file():
        return NullTranslations()
    with po.open("rb") as fh:
        catalog = read_po(fh, locale=lang)
    buf = BytesIO()
    write_mo(buf, catalog)
    buf.seek(0)
    return Translations(fp=buf)


_TRANSLATIONS: dict[str, NullTranslations] = {
    lang: (NullTranslations() if lang == DEFAULT_LOCALE else _load(lang))
    for lang in SUPPORTED_LOCALES
}


def normalize(value: str | None) -> str:
    """A supported language code, else the default. Accepts 'de', 'DE', 'de-AT'."""
    if not value:
        return DEFAULT_LOCALE
    code = value.strip().lower().split("-")[0].split("_")[0]
    return code if code in SUPPORTED_LOCALES else DEFAULT_LOCALE


def current_locale() -> str:
    return _current.get()


def set_locale(lang: str | None) -> contextvars.Token[str]:
    return _current.set(normalize(lang))


def gettext(message: str) -> str:
    return _TRANSLATIONS[_current.get()].gettext(message)


def ngettext(singular: str, plural: str, n: int) -> str:
    return _TRANSLATIONS[_current.get()].ngettext(singular, plural, n)


_ = gettext


def N_(message: str) -> str:
    """Mark a string for extraction without translating it now: module-level
    tables keep the English key, the code translates with ``_()`` on use."""
    return message


def _cookie_value(scope: Scope) -> str | None:
    for key, value in scope.get("headers", []):
        if key == b"cookie":
            for part in value.decode("latin-1").split(";"):
                name, _sep, val = part.strip().partition("=")
                if name == LANG_COOKIE:
                    return val
    return None


class LocaleMiddleware:
    """Sets the UI language for each HTTP request from the cookie."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = set_locale(_cookie_value(scope))
        try:
            await self.app(scope, receive, send)
        finally:
            _current.reset(token)
