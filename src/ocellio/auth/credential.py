"""
ocellio.auth.credential — which credential is writing (plan 06afdc46 G10).

The resolvers (resolve_scope_from_token, web load_auth_context) record the
credential behind the current request here; append_event stamps it onto
events.credential_kind / credential_id.

Only stamped when the event's actor is the principal the credential belongs
to: a write under another actor in the same task (curator, webhook, system)
must never be attributed to the caller's token.
"""
from __future__ import annotations

import uuid
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class Credential:
    actor_id: str
    kind: str              # "pt" | "ot" | "session"
    id: uuid.UUID | None   # personal_tokens / oauth_access_tokens row; None for sessions


_CURRENT: ContextVar[Credential | None] = ContextVar("ocellio_credential", default=None)


def set_current(actor_id: str, kind: str, credential_id: str | None) -> None:
    """Record the credential of the current request (task-local)."""
    cid = None
    if credential_id is not None:
        try:
            cid = uuid.UUID(str(credential_id))
        except ValueError:
            cid = None
    _CURRENT.set(Credential(actor_id=str(actor_id), kind=kind, id=cid))


def for_actor(actor: str | None) -> Credential | None:
    """The current credential if it belongs to *actor*, else None."""
    cur = _CURRENT.get()
    if cur is None or actor is None or cur.actor_id != str(actor):
        return None
    return cur


def clear() -> None:
    _CURRENT.set(None)
