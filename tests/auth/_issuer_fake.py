"""A programmable identity issuer for the koseki S1-07 tests: discovery and
introspection as koseki's contract describes them, failure modes on demand,
and a clock the tests move by hand. Synthetic data only."""
from __future__ import annotations

import base64
from urllib.parse import parse_qs, unquote_plus

import httpx

from ocellio.auth.issuer import IssuerRuntime
from ocellio.auth.issuer_config import IssuerConfig
from ocellio.auth.scope import Scope

ISSUER = "https://issuer.test"
CLIENT_ID = "ocellio test"           # a space: Basic must form-urlencode it
CLIENT_SECRET = "ksk_test:key+1"     # ':' and '+' too
SUB = "agt_01JDQ7M4X2ABCDEFGHJKMNPQRS"
SETUP = "stp_01JDQ9AAAAAAAAAAAAAAAAAAAA"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeIssuer:
    def __init__(self) -> None:
        self.answers: dict[str, dict] = {}
        self.mode = "ok"            # ok | down | 500 | 401 | 429 | garbage
        self.discovery_mode = "ok"  # ok | down | wrong_issuer | foreign_endpoint
        self.introspections: list[httpx.Request] = []
        self.retry_after: str | None = None
        self.discoveries = 0

    def active(self, token: str, *, sub: str = SUB, name: str = "misty",
               setup_id: str = SETUP, owner: str = "somebody-else") -> None:
        self.answers[token] = {"active": True, "iss": ISSUER, "sub": sub, "name": name,
                               "owner": owner, "setup_id": setup_id,
                               "setup": "Laptop, Claude Code"}

    def inactive(self, token: str) -> None:
        self.answers[token] = {"active": False}

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/oauth-authorization-server":
            return self._discovery()
        if request.url.path == "/oauth/introspect":
            return self._introspect(request)
        return httpx.Response(404)

    def _discovery(self) -> httpx.Response:
        self.discoveries += 1
        if self.discovery_mode == "down":
            raise httpx.ConnectError("issuer down")
        issuer = "https://other.test" if self.discovery_mode == "wrong_issuer" else ISSUER
        endpoint = ("https://evil.test/oauth/introspect"
                    if self.discovery_mode == "foreign_endpoint"
                    else f"{ISSUER}/oauth/introspect")
        return httpx.Response(200, json={
            "issuer": issuer, "introspection_endpoint": endpoint,
            "introspection_endpoint_auth_methods_supported": ["client_secret_basic"],
            "response_types_supported": ["code"]})

    def _introspect(self, request: httpx.Request) -> httpx.Response:
        self.introspections.append(request)
        if self.mode == "down":
            raise httpx.ConnectTimeout("issuer timeout")
        if self.mode in ("500", "429"):
            headers = {"Retry-After": self.retry_after} if self.retry_after else {}
            return httpx.Response(int(self.mode), json={"error": "x"}, headers=headers)
        if self.mode == "401":
            return httpx.Response(401, json={"error": "invalid_client"})
        if self.mode == "garbage":
            return httpx.Response(200, text="<html>")
        token = parse_qs(request.content.decode())["token"][0]
        return httpx.Response(200, json=self.answers.get(token, {"active": False}))

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def basic_parts(request: httpx.Request) -> tuple[str, str]:
    raw = base64.b64decode(request.headers["authorization"].split(" ", 1)[1]).decode()
    cid, secret = raw.split(":", 1)
    return unquote_plus(cid), unquote_plus(secret)


def config(**ceiling) -> IssuerConfig:
    scope = Scope(permission=ceiling.get("permission", "write"),
                  contexts=ceiling.get("contexts", ["dev"]), kinds=ceiling.get("kinds"))
    return IssuerConfig(issuer=ISSUER, client_id=CLIENT_ID, client_secret=CLIENT_SECRET,
                        owner_email="owner@x.test", ceiling=scope, timeout_s=1.0)


def runtime(fake: FakeIssuer, *, owner_id: str = "00000000-0000-0000-0000-000000000000",
            clock: Clock | None = None, discovered: bool = True, **ceiling) -> IssuerRuntime:
    rt = IssuerRuntime(config(**ceiling), owner_id=owner_id, transport=fake.transport(),
                       clock=clock or Clock())
    if discovered:
        rt.introspection_endpoint = f"{ISSUER}/oauth/introspect"
    return rt
