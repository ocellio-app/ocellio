import pytest


@pytest.fixture(autouse=True)
def _reset_login_rate_limit():
    """The login rate limiter is a module-level singleton (correct for prod). Clear
    it between tests so the shared client IP doesn't accumulate across the session
    and start 429-ing later login tests."""
    from ocellio.auth.webauthn_routes import (
        _BEGIN_LIMIT, _BEGIN_REPORT, _LOGIN_LIMIT, _LOGIN_REPORT)
    for lim in (_LOGIN_LIMIT, _BEGIN_LIMIT):
        lim._hits.clear()
    _BEGIN_REPORT._until.clear()
    _LOGIN_REPORT._until.clear()
    yield
    for lim in (_LOGIN_LIMIT, _BEGIN_LIMIT):
        lim._hits.clear()
    _BEGIN_REPORT._until.clear()
    _LOGIN_REPORT._until.clear()
