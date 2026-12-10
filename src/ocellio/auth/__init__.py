# ocellio.auth — authentication and authorization layer (S2-C)
from ocellio.auth.bootstrap import ensure_admin, sync_admin_login_token
from ocellio.auth.oauth_routes import router as oauth_router
from ocellio.auth.routes import router as auth_router
from ocellio.auth.webauthn_routes import router as webauthn_router
from ocellio.auth.sessions import (
    create_session,
    find_active_session,
    revoke_session,
    set_session_cookie,
    clear_session_cookie,
    resolve_session,
)

__all__ = [
    "ensure_admin",
    "sync_admin_login_token",
    "auth_router",
    "oauth_router",
    "webauthn_router",
    # session helpers
    "create_session",
    "find_active_session",
    "revoke_session",
    "set_session_cookie",
    "clear_session_cookie",
    "resolve_session",
]
