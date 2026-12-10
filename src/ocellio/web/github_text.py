"""UI text for the GitHub connection status (task 06b09311).

``github_app.STATUS_LABEL`` and ``REPO_UNASSIGNED_LABEL`` are the English
status vocabulary (MCP answers use them as they are). The web lists them here
for extraction and translates them on display; ``tests/web/test_github_i18n.py``
checks that the list covers every label.
"""
from __future__ import annotations

from ocellio.integrations import github_app
from ocellio.web.i18n import N_, gettext

LABELS: tuple[str, ...] = (
    N_("GitHub app missing"),
    N_("Install the GitHub app"),
    N_("Allow the repo on GitHub"),
    N_("GitHub ✓ · waiting for the first push"),
    N_("GitHub ⚠ quiet"),
    N_("No project assigned"),
)


def status_text(status: str) -> str:
    """Status label of a project or repo in the UI language ('' for no_repo)."""
    if status == "unassigned":
        return gettext(github_app.REPO_UNASSIGNED_LABEL)
    label = github_app.STATUS_LABEL.get(status, status)
    return gettext(label) if label else label
