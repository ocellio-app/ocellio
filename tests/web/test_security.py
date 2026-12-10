import pytest
from starlette.responses import Response

from ocellio.web.security import CSP, apply_security_headers
from ocellio.web.deps import validate_next


def test_csp_constant_is_strict_and_has_no_unsafe_inline():
    assert "default-src 'none'" in CSP
    assert "script-src 'self'" in CSP
    assert "style-src 'self'" in CSP
    assert "img-src 'self' data:" in CSP
    assert "connect-src 'self'" in CSP
    assert "base-uri 'none'" in CSP
    assert "form-action 'self'" in CSP
    assert "frame-ancestors 'none'" in CSP
    assert "unsafe-inline" not in CSP
    assert "http://" not in CSP and "https://" not in CSP  # no CDN host


def test_apply_security_headers_sets_all_three():
    r = Response("ok")
    apply_security_headers(r)
    assert r.headers["Content-Security-Policy"] == CSP
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"


@pytest.mark.parametrize("raw,expected", [
    ("/dashboard", "/dashboard"),
    ("/entities?q=x", "/entities?q=x"),
    ("//evil.example", "/"),          # protocol-relative → rejected
    ("https://evil/", "/"),           # absolute URL → rejected
    ("", "/"),
    (None, "/"),
    ("/\n/evil", "/"),                # control chars → rejected
    ("dashboard", "/"),               # must start with single slash
    ("/\\evil.com", "/"),             # backslash → browser normalizes to //evil
    ("/\\\\evil.com", "/"),           # double backslash → rejected
    ("/foo\\bar", "/"),               # any backslash → rejected
    ("/\x7f/evil", "/"),              # DEL control char → rejected
    ("/dashboard?next=/x", "/dashboard?next=/x"),  # legit query preserved
])
def test_validate_next(raw, expected):
    assert validate_next(raw) == expected
