"""
ocellio.auth.issuer — check credentials of an identity issuer (koseki S1-07).

The contract is the issuer's: discovery (RFC 8414) and introspection
(RFC 7662) as koseki's docs/integration-guide.md describes them.

- Discovery runs in the background with retries and never blocks the start.
  Until it succeeded, issuer credentials are refused with 503.
- Introspection: POST, HTTP Basic with the form-urlencoded service id and key,
  the token once in a form body, a short timeout.
- Cache per token hash (never the token): active at most 60 s, inactive at
  most 10 s.
- Outage (no answer, late answer, 5xx, 429): a credential seen active may be
  used up to 5 minutes after its last successful check; otherwise 503, never
  401. {"active": false} counts at once and is never bridged. A 401 of the
  issuer means this service's key is wrong: no grace, 503 and an error log.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote_plus, urlsplit

import httpx

from ocellio.auth.effective import EffectiveDenied
from ocellio.auth.issuer_config import IssuerConfig

log = logging.getLogger("ocellio.auth.issuer")

ACTIVE_TTL = 60.0
INACTIVE_TTL = 10.0
GRACE = 300.0
OUTAGE_PAUSE = 5.0          # after an outage, skip calls this long (grace still applies)
REDISCOVER_EVERY = 6 * 3600.0
MAX_ENTRIES = 10_000
MAX_PAUSE = 60.0            # cap for a Retry-After of the issuer
MAX_TOKEN = 2048
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]+$")
_SUB_RE = re.compile(r"^agt_[0-9A-Za-z]{1,60}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,39}$")
_TEXT_MAX = 200


@dataclass(frozen=True)
class Identity:
    """An active answer: who the agent is (issuer, subject) and its name."""
    issuer: str
    subject: str
    name: str
    setup_id: str | None
    setup: str | None


@dataclass(frozen=True)
class Verdict:
    identity: Identity
    via: str                  # "issuer" (checked now), "cache" or "grace"


class IssuerDenied(EffectiveDenied):
    """An issuer credential is refused. status: 401 inactive, 403 name
    conflict, 503 issuer unavailable or misconfigured. domain_code is the MCP
    error code; message is what the agent reads."""

    def __init__(self, code: str, status: int, message: str, *,
                 domain_code: str = "auth_invalid", setup_id: str | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.message = message
        self.domain_code = domain_code
        self.setup_id = setup_id


class _Outage(Exception):
    """No usable answer this time: grace may apply."""

    def __init__(self, reason: str, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.retry_after = retry_after


class _Broken(Exception):
    """A configuration or contract error: never bridged."""


@dataclass
class _Entry:
    identity: Identity | None   # None = inactive
    fresh_until: float
    active_at: float | None     # last successful active check (for the grace period)


def unavailable(issuer: str, why: str) -> IssuerDenied:
    return IssuerDenied("issuer_unavailable", 503,
                        f"identity issuer unavailable ({why}): {issuer}. Try again shortly.",
                        domain_code="issuer_unavailable")


class IssuerRuntime:
    """One issuer: discovered metadata, the verdict cache and the HTTP client."""

    def __init__(self, config: IssuerConfig, *, owner_id: str,
                 transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.config = config
        self.owner_id = owner_id
        self.introspection_endpoint: str | None = None
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._pause_until = 0.0
        self._key_rejected = False   # set by an issuer 401, cleared by the next 200
        self._clock = clock
        self._client = httpx.AsyncClient(timeout=config.timeout_s, transport=transport,
                                         follow_redirects=False)
        secret = f"{quote_plus(config.client_id)}:{quote_plus(config.client_secret)}"
        self._basic = "Basic " + base64.b64encode(secret.encode()).decode()

    async def aclose(self) -> None:
        await self._client.aclose()

    def handles(self, token: str) -> bool:
        """Whether *token* can be this issuer's: its prefix, a sane length and
        charset. Nothing else is ever sent to the issuer — ocellio's own
        secrets (refresh, session, share tokens …) stay here (review a116)."""
        return (token.startswith(self.config.token_prefix) and len(token) <= MAX_TOKEN
                and _TOKEN_RE.match(token) is not None)

    # -- discovery ---------------------------------------------------------

    async def discover(self) -> bool:
        """Read the metadata once. False (and the old endpoint kept) on failure."""
        try:
            return await self._discover()
        except Exception as exc:  # noqa: BLE001 — the background loop must survive anything
            log.warning("identity issuer discovery failed: %s", type(exc).__name__)
            return False

    async def _discover(self) -> bool:
        url = f"{self.config.issuer}/.well-known/oauth-authorization-server"
        try:
            resp = await self._client.get(url, headers={"Accept": "application/json"})
            doc = resp.json() if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("identity issuer discovery failed: %s", type(exc).__name__)
            return False
        endpoint = doc.get("introspection_endpoint") if isinstance(doc, dict) else None
        if not isinstance(doc, dict) or doc.get("issuer") != self.config.issuer:
            log.warning("identity issuer discovery: HTTP %s, issuer mismatch or no document",
                        resp.status_code)
            return False
        if not isinstance(endpoint, str) or not self._same_origin(endpoint):
            log.error("identity issuer discovery: introspection_endpoint missing or on "
                      "another origin; the service key is never sent elsewhere")
            return False
        self.introspection_endpoint = endpoint
        return True

    def _same_origin(self, url: str) -> bool:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}" == self.config.issuer

    async def discover_forever(self, *, first_delay: float = 1.0,
                               max_delay: float = 60.0) -> None:
        """Retry with backoff until the first success, then refresh now and then."""
        delay = first_delay
        while True:
            ok = await self.discover()
            if ok:
                log.info("identity issuer discovered: %s", self.config.issuer)
                delay = first_delay
                await asyncio.sleep(REDISCOVER_EVERY)
                continue
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay)

    # -- checking a credential ----------------------------------------------

    async def check(self, token: str) -> Verdict:
        """The verdict for *token*; raises IssuerDenied."""
        key = hashlib.sha256(token.encode()).hexdigest()
        now = self._clock()
        entry = self._entries.get(key)
        if entry is not None and now < entry.fresh_until:
            self._entries.move_to_end(key)
            if entry.identity is None:
                raise self._inactive()
            return Verdict(entry.identity, "cache")
        if self.introspection_endpoint is None:
            raise unavailable(self.config.issuer, "not discovered yet")
        paused = now < self._pause_until
        try:
            if paused:
                raise _Outage("paused after an outage")
            identity = await self._introspect(token)
        except _Outage as exc:
            if not paused:   # only a real failed call starts a pause, never a paused one
                self._pause_until = now + min(exc.retry_after or OUTAGE_PAUSE, MAX_PAUSE)
            if (not self._key_rejected and entry is not None and entry.identity is not None
                    and entry.active_at is not None and now - entry.active_at <= GRACE):
                return Verdict(entry.identity, "grace")
            raise unavailable(self.config.issuer, str(exc)) from exc
        except _Broken as exc:
            log.error("identity issuer: %s", exc)
            raise IssuerDenied("issuer_misconfigured", 503,
                               f"identity issuer unavailable (configuration): "
                               f"{self.config.issuer}. The admin of this service has to "
                               f"fix it.", domain_code="issuer_unavailable") from exc
        checked = self._clock()
        if identity is None:
            self._put(key, _Entry(None, checked + INACTIVE_TTL, None))
            raise self._inactive()
        self._put(key, _Entry(identity, checked + ACTIVE_TTL, checked))
        return Verdict(identity, "issuer")

    def _inactive(self) -> IssuerDenied:
        return IssuerDenied("credential_inactive", 401,
                            f"This credential is not active at {self.config.issuer}. "
                            f"Ask the owner of the agent.")

    def _put(self, key: str, entry: _Entry) -> None:
        self._entries[key] = entry
        self._entries.move_to_end(key)
        while len(self._entries) > MAX_ENTRIES:
            self._entries.popitem(last=False)

    async def _introspect(self, token: str) -> Identity | None:
        """POST the token; Identity when active, None when inactive."""
        assert self.introspection_endpoint is not None
        try:
            resp = await self._client.post(
                self.introspection_endpoint, data={"token": token},
                headers={"Authorization": self._basic, "Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise _Outage(type(exc).__name__) from exc
        if resp.status_code == 429:
            raise _Outage("HTTP 429", retry_after=_seconds(resp.headers.get("retry-after")))
        if resp.status_code >= 500:
            raise _Outage(f"HTTP {resp.status_code}")
        if resp.status_code == 401:
            self._key_rejected = True   # no grace until the issuer accepts the key again
            raise _Broken("the issuer refused this service's key (HTTP 401)")
        if resp.status_code != 200:
            raise _Broken(f"introspection answered HTTP {resp.status_code}")
        self._key_rejected = False
        try:
            body = resp.json()
        except ValueError as exc:
            raise _Broken("introspection answer is not JSON") from exc
        if not isinstance(body, dict) or not isinstance(body.get("active"), bool):
            raise _Broken("introspection answer without a boolean 'active'")
        if body["active"] is False:
            return None
        return self._identity(body)

    def _identity(self, body: dict) -> Identity:
        if body.get("iss") != self.config.issuer:
            raise _Broken("active answer names another issuer")
        sub, name = body.get("sub"), body.get("name")
        if not isinstance(sub, str) or not _SUB_RE.match(sub):
            raise _Broken("active answer without a valid sub")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise _Broken("active answer without a valid name")
        return Identity(issuer=self.config.issuer, subject=sub, name=name,
                        setup_id=_text(body.get("setup_id")), setup=_text(body.get("setup")))


def _seconds(value: str | None) -> float | None:
    try:
        return max(float(value), 0.0) if value else None
    except ValueError:
        return None


def _text(value: object) -> str | None:
    return value[:_TEXT_MAX] if isinstance(value, str) and value else None


# The runtime of this process: set at startup when the issuer is configured.
_RUNTIME: IssuerRuntime | None = None


def get_runtime() -> IssuerRuntime | None:
    return _RUNTIME


def set_runtime(runtime: IssuerRuntime | None) -> None:
    global _RUNTIME
    _RUNTIME = runtime
