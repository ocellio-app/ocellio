"""Server-side Markdown → safe HTML for the read-only web shell (S4).

Entity/document bodies are Markdown; the browser shell renders them with this.
Safety (the whole point — output goes into a template with `|safe`):
- raw inline HTML is DISABLED (`html=False`) → any literal `<script>`/`<img onerror>`
  in a body is escaped, never passed through.
- markdown-it's default link validator rejects `javascript:`/`vbscript:`/`data:`
  (non-image) URLs, so a `[x](javascript:...)` link carries no dangerous href.
- external links get rel="noopener noreferrer nofollow" + target=_blank.
The emitted tag set is a known-safe subset (headings, p, lists, code/pre, a, em,
strong, blockquote, table, hr) — no inline scripts/styles, so it is also clean
under the strict CSP (no 'unsafe-inline').
"""
from __future__ import annotations

import re

from markdown_it import MarkdownIt
from markupsafe import escape as _escape
from pygments import highlight as _pyg_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

# Class-based spans (no inline styles) → token colours live in static/code.css,
# clean under `style-src 'self'`. nowrap=True drops Pygments' own <pre> wrapper so
# we control the markup (and the copy-button selector `.markdown-body pre`).
_FORMATTER = HtmlFormatter(nowrap=True)


def _highlight(code: str, lang: str, _attrs: str) -> str:
    """markdown-it fence highlight hook. Tokenises a fenced block with Pygments into
    class-based spans wrapped in `<pre class="highlight">`. Returning HTML that starts
    with `<pre` makes markdown-it emit it verbatim. The code text is ALWAYS escaped
    (Pygments escapes token text; the no-/unknown-language fallback escapes via
    markupsafe) so a fenced `<script>` stays inert under the |safe template insert."""
    cls = f' class="language-{_escape(lang)}"' if lang else ""
    if lang:
        try:
            lexer = get_lexer_by_name(lang, stripnl=False)
            inner = _pyg_highlight(code, lexer, _FORMATTER)
            return f'<pre class="highlight"><code{cls}>{inner}</code></pre>'
        except ClassNotFound:
            pass  # unknown language → escaped plain block (still copy-able)
    return f'<pre class="highlight"><code{cls}>{_escape(code)}</code></pre>'


_md = MarkdownIt("commonmark", {"html": False, "linkify": False,
                                "typographer": True, "highlight": _highlight})
for _rule in ("table", "strikethrough"):
    try:
        _md.enable(_rule)
    except (ValueError, KeyError):  # rule name not present in this markdown-it-py build
        pass
# Load-time guard: raw-HTML-off IS the XSS boundary (output is templated with |safe).
# Fail fast if anything ever flips it; do NOT mutate `_md` at runtime.
assert _md.options["html"] is False, "markdown renderer must keep raw HTML disabled (XSS)"


def _link_open(self, tokens, idx, options, env):  # noqa: ANN001
    """Harden rendered links: no referrer leak, no tab-nabbing, no SEO juice."""
    tokens[idx].attrSet("rel", "noopener noreferrer nofollow")
    tokens[idx].attrSet("target", "_blank")
    return self.renderToken(tokens, idx, options, env)


_md.add_render_rule("link_open", _link_open)


def render_markdown(text: str | None) -> str:
    """Render Markdown to sanitized HTML. Empty/None → ''. Never raises on content
    (falls back to an escaped block) so a bad body can't 500 a page."""
    if not text:
        return ""
    try:
        return _md.render(text)
    except Exception:  # noqa: BLE001 — never let rendering break the page
        from markupsafe import escape
        return f"<pre>{escape(text)}</pre>"


def strip_markdown(md: str) -> str:
    """Strip markdown syntax markers for plain-text excerpts (project cards,
    tooltips). 1:1 port of v1 stripMarkdown (plexus src/ui/layout.ts): removes
    headings, bold, italic, code, links, lists, blockquotes, tables, code
    blocks — leaving clean text that reads well in a single line."""
    text = re.sub(r"```[\s\S]*?```", " ", md)               # fenced code blocks
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)      # heading markers
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)          # bold
    text = re.sub(r"(^|[^*])\*([^*]+)\*", r"\1\2", text)    # italic
    text = re.sub(r"`([^`]+)`", r"\1", text)                # inline code
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)    # links
    text = re.sub(r"^[-*]\s+", "• ", text, flags=re.M)      # unordered list items
    text = re.sub(r"^\d+\.\s+", "", text, flags=re.M)       # ordered list items
    text = re.sub(r"^>\s+", "", text, flags=re.M)           # blockquotes
    text = text.replace("|", " ")                           # table pipes
    text = re.sub(r"^---+$", "", text, flags=re.M)          # horizontal rules
    text = re.sub(r"\n{2,}", " ", text)                     # collapse blank lines
    text = text.replace("\n", " ")                          # single newlines → spaces
    text = re.sub(r"\s{2,}", " ", text)                     # collapse whitespace
    return text.strip()
