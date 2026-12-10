"""Unit tests for the S4 markdown renderer — behaviour + the XSS-safety contract."""
from ocellio.web.markdown_render import render_markdown


def test_renders_headers_bold_code():
    h = render_markdown("# Title\n\n**bold** and `code`")
    assert "<h1>Title</h1>" in h and "<strong>bold</strong>" in h and "<code>code</code>" in h


def test_renders_table_and_list_and_fence():
    assert "<table>" in render_markdown("| a | b |\n|---|---|\n| 1 | 2 |")
    assert "<li>x</li>" in render_markdown("- x")
    fence = render_markdown("```toml\nk = 1\n```")
    assert '<pre class="highlight">' in fence and 'class="language-toml"' in fence


def test_fenced_code_is_syntax_highlighted():
    """A fence with a known language is tokenised server-side (Pygments) into
    class-based spans (no inline styles → CSP-clean) inside a highlight <pre>."""
    out = render_markdown("```sql\nSELECT 1;\n```")
    assert '<pre class="highlight">' in out
    assert 'class="language-sql"' in out
    assert 'class="k"' in out          # Pygments keyword span (SELECT)
    assert "style=" not in out         # class-based only — never inline styles


def test_unknown_fence_language_is_safe_and_escaped():
    """An unknown language must not raise; content is escaped, still a highlight <pre>."""
    out = render_markdown("```nosuchlang\nx & y < z\n```")
    assert '<pre class="highlight">' in out
    assert "&amp;" in out and "&lt;" in out


def test_fenced_code_content_is_escaped_not_live():
    """Code inside a fence is escaped — a <script> in a code block is inert text."""
    out = render_markdown("```\n<script>alert(1)</script>\n```")
    assert "<script>alert(1)</script>" not in out
    assert "&lt;script&gt;" in out


def test_raw_html_is_escaped_not_live():
    out = render_markdown("<script>alert(1)</script>\n\n<img src=x onerror=alert(2)>")
    assert "<script>" not in out          # no live script element
    assert "<img" not in out              # no live img element
    assert "&lt;script&gt;" in out        # rendered as escaped text instead


def test_javascript_url_is_neutralized():
    out = render_markdown("[click](javascript:alert(1))")
    # markdown-it refuses the unsafe scheme: NO link element is produced at all
    # (the text remains inert literal text — never a clickable javascript: href).
    assert "<a " not in out
    assert 'href="javascript:' not in out


def test_external_links_hardened():
    out = render_markdown("[x](https://example.com)")
    assert 'href="https://example.com"' in out
    assert 'rel="noopener noreferrer nofollow"' in out


def test_empty_and_none_render_empty():
    assert render_markdown("") == ""
    assert render_markdown(None) == ""


def test_image_src_policy_csp_is_the_backstop():
    # markdown-it allows data:image/* (intentional); CSP `img-src 'self' data:` is the backstop.
    assert 'src="data:image/png;base64,iVBORw0KGgo="' in \
        render_markdown("![d](data:image/png;base64,iVBORw0KGgo=)")
    # external image src is emitted verbatim but blocked at runtime by CSP img-src 'self'
    ext = render_markdown("![t](https://tracker.example.com/p.png)")
    assert "<img" in ext and 'src="https://tracker.example.com/p.png"' in ext
    # a NON-image data: URL (e.g. text/html) is rejected → NO <img> element produced
    assert "<img" not in render_markdown("![x](data:text/html;base64,PHN2Zz4=)")
