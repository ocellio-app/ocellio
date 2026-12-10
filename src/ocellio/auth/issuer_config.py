"""
ocellio.auth.issuer_config — the settings of an identity issuer (koseki S1-07).

Off without OCELLIO_IDENTITY_ISSUER_URL. With it, every value is required and
checked here: the issuer is an origin, the service id and key are set, the
local owner is named, and the rights ceiling is explicit. A ceiling is never
"all" by accident: an empty list is an error, "*" is the deliberate "all".
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from ocellio.auth.scope import Scope

ALL = "*"
# ocellio's own secrets: none of them may ever be sent to an issuer.
_OWN_PREFIXES = ("pt_", "ot_", "or_", "st_", "sh_", "whk_", "pa_", "code_")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class IssuerConfigError(ValueError):
    """The issuer settings are incomplete or invalid; the mode stays off."""


@dataclass(frozen=True)
class IssuerConfig:
    issuer: str            # origin without trailing slash; equals iss of every answer
    client_id: str
    client_secret: str
    owner_email: str
    ceiling: Scope         # permission read|write; None lists = all (explicit "*")
    timeout_s: float
    token_prefix: str = "kst_"   # only tokens with it are ever sent to the issuer

    def __repr__(self) -> str:  # never print the service key
        return f"IssuerConfig(issuer={self.issuer!r}, client_id={self.client_id!r})"


def _origin(raw: str) -> str:
    parts = urlsplit(raw.strip())
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise IssuerConfigError("OCELLIO_IDENTITY_ISSUER_URL must be an http(s) origin.")
    if parts.scheme == "http" and parts.hostname not in _LOCAL_HOSTS:
        raise IssuerConfigError("OCELLIO_IDENTITY_ISSUER_URL must use https.")
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
        raise IssuerConfigError(
            "OCELLIO_IDENTITY_ISSUER_URL must be an origin without path, query or user.")
    return f"{parts.scheme}://{parts.netloc}"


def _limit(raw: str, name: str) -> list[str] | None:
    values = [v.strip() for v in raw.split(",")]
    if values == [ALL]:
        return None
    if not any(values) or not all(values) or ALL in values:
        raise IssuerConfigError(
            f"{name} must be a comma list of values or '*' for all; it is never empty.")
    return sorted(set(values))


def _prefix(raw: str) -> str:
    prefix = raw.strip()
    if len(prefix) < 3 or not prefix.replace("_", "").isalnum():
        raise IssuerConfigError(
            "OCELLIO_IDENTITY_TOKEN_PREFIX must be at least 3 letters, digits or '_'.")
    if any(prefix.startswith(own) or own.startswith(prefix) for own in _OWN_PREFIXES):
        raise IssuerConfigError(
            f"OCELLIO_IDENTITY_TOKEN_PREFIX {prefix!r} overlaps ocellio's own tokens.")
    return prefix


def load_issuer_config(s) -> IssuerConfig | None:
    """The issuer settings of *s* (a Settings), None when the mode is off.
    Raises IssuerConfigError for a half or invalid configuration."""
    if not s.identity_issuer_url.strip():
        return None
    missing = [n for n, v in (("OCELLIO_IDENTITY_CLIENT_ID", s.identity_client_id),
                              ("OCELLIO_IDENTITY_CLIENT_SECRET", s.identity_client_secret),
                              ("OCELLIO_IDENTITY_OWNER_EMAIL", s.identity_owner_email),
                              ("OCELLIO_IDENTITY_CEILING_PERMISSION",
                               s.identity_ceiling_permission),
                              ("OCELLIO_IDENTITY_CEILING_CONTEXTS", s.identity_ceiling_contexts),
                              ("OCELLIO_IDENTITY_CEILING_KINDS", s.identity_ceiling_kinds))
               if not v.strip()]
    if missing:
        raise IssuerConfigError("Identity issuer needs " + ", ".join(missing) + ".")
    permission = s.identity_ceiling_permission.strip()
    if permission not in ("read", "write"):
        raise IssuerConfigError("OCELLIO_IDENTITY_CEILING_PERMISSION must be read or write.")
    if s.identity_timeout_s <= 0:
        raise IssuerConfigError("OCELLIO_IDENTITY_TIMEOUT_S must be positive.")
    ceiling = Scope(permission=permission,  # type: ignore[arg-type]
                    contexts=_limit(s.identity_ceiling_contexts,
                                    "OCELLIO_IDENTITY_CEILING_CONTEXTS"),
                    kinds=_limit(s.identity_ceiling_kinds, "OCELLIO_IDENTITY_CEILING_KINDS"))
    return IssuerConfig(issuer=_origin(s.identity_issuer_url),
                        client_id=s.identity_client_id.strip(),
                        client_secret=s.identity_client_secret.strip(),
                        owner_email=s.identity_owner_email.strip(),
                        ceiling=ceiling, timeout_s=s.identity_timeout_s,
                        token_prefix=_prefix(s.identity_token_prefix))
