"""Actor display names of the web shell: one source for the pulse, edges and the
history of the entity page. Events and edges carry the raw user UUID (as text) or a
system actor (fixed strings such as ``github``) in ``actor`` / ``created_by``;
the UUID is never displayed.

A separate module without web dependencies so that ``pages`` (entity page) can
import it — ``pulse_data`` imports ``pages`` and would form a cycle.
"""
from __future__ import annotations

import asyncpg

from ocellio.web.i18n import N_, gettext

# Non-human actors → display name (before the user resolution), in the
# UI language via system_actor() (task 06b09311).
ACTOR_LABEL: dict[str, str] = {"github": "GitHub", "curator": N_("Curator")}


def system_actor(actor: str) -> str | None:
    """Display name of a system actor in the UI language, None for others."""
    label = ACTOR_LABEL.get(actor)
    return gettext(label) if label else None


def short_subject(subject: str) -> str:
    """An issuer's agent id in short form (agt_ + the last six characters),
    enough to tell agents apart after a rename (koseki S1-07)."""
    return f"agt_…{subject[-6:]}" if len(subject) > 14 else subject


def _display(name: str, owner: str | None, subject: str | None) -> str:
    label = f"{name} ({owner})" if owner else name
    return f"{label} · {short_subject(subject)}" if subject else label


async def user_names(conn: asyncpg.Connection) -> dict[str, str]:
    """actor (user UUID as text) → display name. An agent principal is called
    "<Agent> (<Owner>)" (AO3, ADR-AO §3.5), so it is always clear which human it
    belongs to; an agent from an identity issuer adds its short agent id
    (koseki S1-07: name and agent_id wherever the author shows). System actors
    are not UUIDs and stay unresolved (no match → fallback at the caller)."""
    return {r["id"]: _display(r["name"], r["owner"], r["subject"])
            for r in await conn.fetch(
                "SELECT u.id::text AS id, u.name, u.subject, o.name AS owner "
                "FROM users u LEFT JOIN users o ON o.id = u.owner_id")}


def actor_label(actor: str, names: dict[str, str]) -> str:
    """Display name: system actor, else user name, else the raw value
    (agent names such as "laptop-agent" are already readable)."""
    return system_actor(actor) or names.get(actor, actor)
