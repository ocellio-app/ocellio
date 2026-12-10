"""
ocellio.auth.oauth_act_as — OAuth "act as agent" (AO4, ADR-AO 06aef45b §3.6,
task 06aef496-3a46).

At consent the signed-in human picks "as me" or one of their own active
agents. For an agent, code and tokens carry user_id = the agent and
granted_by = the human, and the stored scope is the agent's effective scope
(clamped again on every request by auth.effective, so a later ceiling change
or deactivation applies at once).
"""
from __future__ import annotations

from collections.abc import Callable

from fastapi import HTTPException

from ocellio.auth.effective import (
    PRINCIPAL_SQL,
    EffectiveDenied,
    effective_scope,
    split_principal_row,
)
from ocellio.auth.scope import Scope

# The fixed consent grant (v1 parity): write, unrestricted, never admin.
CONSENT_SCOPE = Scope(permission="write", contexts=None, kinds=None)


async def agent_choices(conn, human_id: str) -> list[dict]:
    """The human's own active agents, by name: [{id, name}]."""
    rows = await conn.fetch(
        """SELECT id::text AS id, name FROM users
            WHERE owner_id = $1::uuid AND principal_type = 'agent' AND is_active
            ORDER BY lower(name), id""",
        str(human_id))
    return [dict(r) for r in rows]


async def resolve_act_as(conn, human_id: str,
                         act_as: str | None) -> tuple[str, str | None, Scope]:
    """→ (user_id for the code, granted_by, scope).

    Empty act_as: the human acts as themselves (granted_by None, the fixed
    consent scope). Otherwise act_as must be an active agent owned by
    *human_id* whose effective scope is not empty; else 400 invalid_agent.
    """
    if not act_as:
        return str(human_id), None, CONSENT_SCOPE
    if act_as not in {c["id"] for c in await agent_choices(conn, human_id)}:
        raise HTTPException(status_code=400, detail="invalid_agent")
    row = await conn.fetchrow(PRINCIPAL_SQL, act_as)
    principal, owner = split_principal_row(row)
    try:
        scope = effective_scope(CONSENT_SCOPE, principal, owner)
    except EffectiveDenied as exc:
        raise HTTPException(status_code=400, detail="invalid_agent") from exc
    return act_as, str(human_id), scope


def choice_html(choices: list[dict], human_name: str,
                esc: Callable[[str | None], str]) -> str:
    """Radio group for the consent form; empty when the human has no agents
    (the page then looks exactly as before AO4)."""
    if not choices:
        return ""
    from ocellio.web.i18n import gettext as _   # request time: no web import at load
    items = [
        '<label class="consent-choice"><input type="radio" name="act_as" value="" '
        f'checked> <span>{_("As me")} <span class="muted">({esc(human_name)})</span></span></label>'
    ]
    items += [
        '<label class="consent-choice"><input type="radio" name="act_as" '
        f'value="{esc(c["id"])}"> <span>'
        + _("As agent %(name)s") % {"name": f'<strong>{esc(c["name"])}</strong>'}
        + '</span></label>'
        for c in choices
    ]
    return (
        '<div class="consent-card">\n'
        f'      <p class="consent-eyebrow">{_("Act as")}</p>\n      '
        + "\n      ".join(items)
        + '\n      <p class="muted">'
        + _("An agent acts with its own rights, never more than yours. Its writes "
            "are attributed to the agent.")
        + '</p>\n    </div>'
    )
