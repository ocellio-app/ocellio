"""ocellio.auth.oauth_consent — consent helpers for AUTH-04 (task 06ad32b9-2069).

Where does the code go?

Anyone can register an OAuth client with a name and an https redirect of
their choice, and send a signed-in admin a link to the consent page. The
consent therefore says plainly whether the redirect host is a known AI app,
an app on this computer (localhost), or foreign. A foreign host needs a
second confirmation: a checkbox naming the host, checked again on POST.

Known hosts come from settings.oauth_known_redirect_hosts (comma-separated,
a host or any subdomain of it), so a self-hosted instance can add its own.

Skills (part 2, owner 2026-11-28: "tick box when connecting"): an OAuth grant
writes skills and agent bindings only if an admin ticked "Allow changing
skills" at consent. Code, access and refresh token carry the tick
(skill_writes); mcp/tools/write_gate.py checks it.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Literal
from urllib.parse import urlparse

from ocellio.settings import settings

HostClass = Literal["known", "local", "foreign"]
_LOCAL = ("localhost", "127.0.0.1")


def redirect_host(redirect_uri: str) -> str:
    """The lower-case host of a redirect URI, without port ("" if none)."""
    try:
        return (urlparse(redirect_uri).hostname or "").lower()
    except ValueError:
        return ""


def known_hosts() -> tuple[str, ...]:
    raw = settings.oauth_known_redirect_hosts or ""
    return tuple(h.strip().lower().strip(".") for h in raw.split(",") if h.strip())


def host_class(host: str) -> HostClass:
    if host in _LOCAL:
        return "local"
    if host and any(host == k or host.endswith("." + k) for k in known_hosts()):
        return "known"
    return "foreign"


def host_confirmed(cls: HostClass, host: str, posted: str) -> bool:
    """A foreign host needs the checkbox that names exactly this host."""
    return cls != "foreign" or posted.strip().lower() == host


def host_badge(cls: HostClass, _: Callable[[str], str]) -> str:
    """One line under the redirect origin: known app or app on this computer."""
    if cls == "known":
        return f'<p class="consent-host consent-host-known">{_("Known AI app")}</p>'
    if cls == "local":
        return f'<p class="consent-host">{_("App on this computer")}</p>'
    return ""


def trust_html(cls: HostClass, host: str, esc: Callable[[str | None], str],
               _: Callable[[str], str]) -> str:
    """For a foreign host: the warning card and the required checkbox, which
    sits inside the consent form (its value is checked on POST)."""
    if cls != "foreign":
        return ""
    h = f'<strong class="mono">{esc(host or "?")}</strong>'
    warn = _("%(host)s is not a known AI app. Anyone can send you a link to this page — "
             "only allow if you started this connection yourself.") % {"host": h}
    confirm = _("I started this connection myself and trust %(host)s.") % {"host": h}
    return f"""<div class="consent-card consent-warn" role="alert">
        <p class="consent-eyebrow">{_("Unknown destination")}</p>
        <p>{warn}</p>
      </div>
      <label class="consent-choice consent-trust">
        <input type="checkbox" name="trust_host" value="{esc(host)}" required>
        <span>{confirm}</span>
      </label>"""


def skills_html(is_admin: bool, _: Callable[[str], str]) -> str:
    """AUTH-04 part 2: the opt-in for skill and agent-binding writes. Only an
    admin user can write those at all, so only an admin sees the tick."""
    if not is_admin:
        return ""
    label = _("Also allow changing skills and agent bindings — instructions every "
              "agent loads. Leave this off unless this app maintains your skills.")
    return f"""<label class="consent-choice consent-trust">
        <input type="checkbox" name="allow_skills" value="1">
        <span>{label}</span>
      </label>"""
