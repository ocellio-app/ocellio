"""Sign-in method per account (task 06b18320, owner 2026-12-08).

The login page cannot know who is coming, so the account's method travels in a
cookie without any secret (decision 1A): the server sets it after each passkey
sign-in and on every change in Sign-in & security. The cookie only shapes the
login page. "Passkey only" is enforced by the server on the token path
(``web/onboarding.py``), whatever the browser sends.
"""
from __future__ import annotations

import asyncpg
from fastapi import Request, Response

from ocellio.auth.passkeys import count_passkeys_for_user

PASSKEY_FIRST = "passkey_first"
PASSKEY_OR_TOKEN = "passkey_or_token"
PASSKEY_ONLY = "passkey_only"
METHODS = (PASSKEY_FIRST, PASSKEY_OR_TOKEN, PASSKEY_ONLY)

COOKIE_NAME = "ocellio_signin"
_COOKIE_MAX_AGE = 365 * 24 * 3600   # a device preference, renewed on every sign-in


async def stored_method(conn: asyncpg.Connection, user_id: str) -> str | None:
    """What the account chose; None = the default."""
    return await conn.fetchval(
        "SELECT signin_method FROM users WHERE id = $1::uuid", str(user_id))


async def effective_method(conn: asyncpg.Connection, user_id: str) -> str:
    """The method in force: the account's choice, else passkey first once a
    passkey exists. "Passkey only" without any passkey cannot sign in, so it
    reads as "passkey or token" (the settings refuse that state anyway)."""
    stored = await stored_method(conn, user_id)
    has_passkey = await count_passkeys_for_user(conn, user_id) > 0
    if not has_passkey:
        return PASSKEY_OR_TOKEN
    return stored or PASSKEY_FIRST


async def set_method(conn: asyncpg.Connection, user_id: str, method: str | None) -> None:
    if method is not None and method not in METHODS:
        raise ValueError(f"unknown sign-in method: {method}")
    await conn.execute("UPDATE users SET signin_method = $2 WHERE id = $1::uuid",
                       str(user_id), method)


def set_signin_cookie(response: Response, method: str) -> None:
    response.set_cookie(key=COOKIE_NAME, value=method, max_age=_COOKIE_MAX_AGE, path="/",
                        httponly=True, secure=True, samesite="lax")


def read_signin_cookie(request: Request) -> str | None:
    value = request.cookies.get(COOKIE_NAME)
    return value if value in METHODS else None
