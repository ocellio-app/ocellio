"""Settings navigation: two groups, "You" and "Workspace" (owner 2026-12-08,
decision 06b17bf7, task 06ad32b9).

"You" holds what belongs to the signed-in account, "Workspace" what admins set
for everyone; About (version and state of the instance) closes the list without
a heading. The same sidebar frames every settings and admin page
(_settings_layout.html), so the existing admin routes (/users, /audit,
/webhooks, /integrations/github) keep their paths and gain the frame.

Each item lists the path prefixes that mark it active: the integration and log
pages behind a Workspace overview highlight that overview's entry.
"""
from __future__ import annotations

from dataclasses import dataclass

from ocellio.web.i18n import N_
from ocellio.web.i18n import gettext as _


@dataclass(frozen=True)
class NavItem:
    href: str
    label: str
    active: bool


@dataclass(frozen=True)
class NavGroup:
    label: str | None
    items: tuple[NavItem, ...]


# (href, label msgid, extra active prefixes); N_ marks the msgid for extraction,
# the label is translated per request.
_YOU: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("/settings", N_("Overview"), ()),
    ("/settings/profile", N_("Profile"), ()),
    ("/settings/sign-in", N_("Sign-in & security"), ()),
    ("/settings/agents", N_("Agents & apps"), ("/settings/connect",)),
    ("/settings/prompts", N_("Agent prompts"), ()),
    ("/shares", N_("Shared links"), ()),
)
_WORKSPACE: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("/users", N_("Members"), ()),
    ("/settings/integrations", N_("Integrations"), ("/integrations", "/webhooks")),
    ("/settings/logs", N_("Logs"), ("/audit",)),
)
# Last, without a heading, for everyone (task 06b1aa53, mockup 2026-12-10).
_INSTANCE: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("/settings/about", N_("About"), ()),
)


def _matches(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _is_active(path: str, href: str, extra: tuple[str, ...]) -> bool:
    # The overview is active only on itself, not on every /settings/... page.
    if href == "/settings":
        return path == "/settings"
    return _matches(path, href) or any(_matches(path, p) for p in extra)


def _group(label: str | None, entries: tuple[tuple[str, str, tuple[str, ...]], ...],
           path: str) -> NavGroup:
    return NavGroup(label, tuple(NavItem(href, _(msgid), _is_active(path, href, extra))
                                 for href, msgid, extra in entries))


def settings_nav(path: str, is_admin: bool) -> tuple[NavGroup, ...]:
    """The sidebar groups for *path*; the Workspace group only for admins,
    About last for everyone."""
    you = _group(_("You"), _YOU, path)
    about = _group(None, _INSTANCE, path)
    if not is_admin:
        return (you, about)
    return (you, _group(_("Workspace"), _WORKSPACE, path), about)
