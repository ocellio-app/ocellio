"""UI text for the refusals of the auth layer (task 06b09311).

``AgentRefused``, ``PrincipalChangeRefused`` and ``RoleChangeRefused`` carry an
English message. The auth layer stays free of web imports, so the messages are
listed here once for extraction and translated when they become a flash.
``tests/web/test_flash_i18n.py`` checks that every message raised in auth/ is
listed.
"""
from __future__ import annotations

from ocellio.web.i18n import N_, gettext

MESSAGES: tuple[str, ...] = (
    # auth/agents.py
    N_("Invalid token lifetime."),
    N_("Token lifetime must be 1–3650 days or blank."),
    N_("Agent not found."),
    N_("An agent gets read or write."),
    N_("Write is above your own ceiling."),
    N_("Choose contexts within your own ceiling."),
    N_("Choose kinds within your own ceiling."),
    N_("Invalid scope: empty value."),
    N_("Name: 1–64 letters, digits, space, dot, dash or underscore."),
    N_("Only an active person can own agents."),
    N_("Agent is deactivated."),
    N_("Rights can only be narrowed here."),
    N_("Choose contexts within the agent's current rights."),
    N_("Choose kinds within the agent's current rights."),
    N_("This agent signs in with its issuer's credential, not an ocellio token."),
    # auth/principals_admin.py
    N_("User not found."),
    N_("Invalid email address."),
    N_("That email is already in use."),
    N_("Invalid permission."),
    N_("An agent's rights are set by its owner."),
    N_("User is deactivated."),
    N_("Admins carry no ceiling. Make them a user first."),
    N_("Only agents have an owner."),
    N_("The new owner must be an active person."),
    # auth/roles.py
    N_("Agents never get a role."),
    N_("Remove the ceiling before making this person admin."),
    N_("At least one active admin must remain."),
    N_("The bootstrap admin keeps the admin role (emergency login)."),
)


def refusal_text(exc: Exception) -> str:
    """The refusal message in the UI language."""
    return gettext(str(exc))
