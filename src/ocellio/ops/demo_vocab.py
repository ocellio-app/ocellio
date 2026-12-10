"""
ocellio.ops.demo_vocab — the fixed vocabulary of the demo seed (data only).

Everything here is synthetic: invented projects, people and repositories. No
real organisation, person or credential. Titles and bodies are English like the
default UI (open-source release, owner decision 2026-11-28).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProjectSpec:
    key: str
    title: str
    context: str
    profile: str            # hot | warm | quiet | dormant (activity in the 14-day window)
    repo: str | None        # properties.github_repo → GitHub-App pushes
    parent: str | None      # sub-project: part_of → parent project
    topics: tuple[str, ...]


# 20 projects: 3 hot, 6 warm (incl. two sub-projects), 5 quiet (incl. one
# sub-project), 6 dormant. Contexts: dev / lab / clients / music.
PROJECTS: tuple[ProjectSpec, ...] = (
    ProjectSpec("pulse", "Pulse dashboard", "dev", "hot", "demo-labs/pulse-dashboard", None,
                ("Activity band", "New-since counter", "Tile grid", "Feed condensing",
                 "Visit marker", "Project colours", "Time format", "Event window")),
    ProjectSpec("gateway", "Edge gateway", "dev", "hot", "demo-labs/edge-gateway", None,
                ("Rate limit", "Health check", "Header hardening", "Routing table",
                 "Retry strategy", "Request log", "Circuit breaker", "Canary rollout")),
    ProjectSpec("station", "Lab test station", "lab", "hot", "demo-labs/test-station", None,
                ("Sample flow", "Measurement series", "Instrument link", "Limit check",
                 "Raw data store", "Plausibility check", "Shift handover", "Label printing")),
    ProjectSpec("pulse-spark", "Pulse · Sparklines", "dev", "warm", None, "pulse",
                ("Sparkline scale", "Bar colour", "Empty state", "Tooltip text",
                 "Day boundary", "Mobile width")),
    ProjectSpec("calibration", "Test station · Calibration", "lab", "warm", None, "station",
                ("Calibration interval", "Reference standard", "Drift analysis",
                 "Test equipment list", "Calibration certificate", "Tolerance band")),
    ProjectSpec("lims", "LIMS integration", "lab", "warm", "demo-labs/lims-bridge", None,
                ("Order import", "Result export", "Master data sync", "Mapping table",
                 "Error queue", "Interface test")),
    ProjectSpec("portal", "Client portal", "clients", "warm", "demo-labs/client-portal",
                None, ("Login page", "Invoice list", "Document store", "Role model",
                       "Notifications", "Accessibility")),
    ProjectSpec("search", "Hybrid search", "dev", "warm", None, None,
                ("Ranking", "Synonym list", "Trigram index", "Relevance bar",
                 "Facets", "Search log")),
    ProjectSpec("backup", "Backup strategy", "dev", "warm", None, None,
                ("Snapshot plan", "Restore test", "Offsite copy", "Retention",
                 "Encryption", "Monitoring")),
    ProjectSpec("gateway-tls", "Edge gateway · TLS rotation", "dev", "quiet", None, "gateway",
                ("Certificate lifetime", "ACME client", "Rotation window", "OCSP stapling")),
    ProjectSpec("audit", "Audit preparation", "lab", "quiet", None, None,
                ("Evidence list", "Sample check", "Deviation report", "Training record")),
    ProjectSpec("shop", "Shop relaunch", "clients", "quiet", None, None,
                ("Product page", "Shopping cart", "Shipping rules", "Search form")),
    ProjectSpec("mail", "Mail delivery", "dev", "quiet", None, None,
                ("SPF record", "Bounce handling", "Templates", "Sending limit")),
    ProjectSpec("curator", "Curator rules", "dev", "quiet", None, None,
                ("Merge threshold", "Link suggestions", "Expiry period", "Promotion")),
    ProjectSpec("onboarding", "Onboarding flow", "dev", "dormant", None, None,
                ("Welcome page", "Passkey setup", "First steps")),
    ProjectSpec("sso", "SSO evaluation", "lab", "dormant", None, None,
                ("Vendor comparison", "Claim mapping", "Test tenant")),
    ProjectSpec("inventory", "Equipment inventory", "lab", "dormant", None, None,
                ("Inventory list", "Location codes", "Maintenance plan")),
    ProjectSpec("newsletter", "Newsletter automation", "clients", "dormant", None, None,
                ("Unsubscribe link", "Send time", "Segmentation")),
    ProjectSpec("handbook", "Handbook 2.0", "dev", "dormant", None, None,
                ("Chapter structure", "Glossary", "Screenshots")),
    ProjectSpec("samples", "Sample library", "music", "dormant", None, None,
                ("Drum kits", "Tagging", "Loudness")),
)

# profile → (entities per project, share created inside the window,
#            updates inside the window, intra links inside the window,
#            cross links inside the window)
PROFILES: dict[str, tuple[int, float, int, int, int]] = {
    "hot": (27, 0.6, 20, 6, 3),
    "warm": (15, 0.35, 6, 2, 2),
    "quiet": (10, 0.0, 2, 0, 0),
    "dormant": (7, 0.0, 0, 0, 0),
}

ORPHAN_TOPICS: tuple[str, ...] = (
    "Reading list", "Keyboard shortcuts", "Meeting notes", "Toolbox", "Learning path",
    "Architecture sketch", "Weekly review", "Idea store", "Link collection",
    "Term clarification", "Key figures", "Question catalogue",
)

# kind → weight when a project entity is drawn
KIND_WEIGHTS: dict[str, int] = {
    "concept": 18, "task": 22, "decision": 12, "fact": 11, "document": 10,
    "note": 12, "config": 8, "inbox_item": 4, "template": 3,
}

KIND_TITLES: dict[str, tuple[str, ...]] = {
    "concept": ("{t}: core idea", "{t} as a pattern", "Term {t}", "{t} — guideline"),
    "decision": ("ADR: define {t}", "Decision on {t}", "ADR: simplify {t}"),
    "task": ("Implement {t}", "Check {t}", "Test {t}", "Document {t}",
             "Migrate {t}"),
    "fact": ("{t} runs stable", "Finding on {t}", "{t}: measurement noted"),
    "document": ("Runbook {t}", "Design note {t}", "Minutes {t}"),
    "note": ("Note on {t}", "Source: {t}", "Links on {t}"),
    "config": ("Config {t}", "Parameter {t}", "Switch {t}"),
    "inbox_item": ("Idea: {t}", "Open question on {t}"),
    "template": ("Template {t}", "Checklist {t}"),
}

BODY_OPENERS: dict[str, str] = {
    "concept": "How we understand {t} and why it is built this way.",
    "decision": "Context, options and decision on {t}.",
    "task": "Work package around {t}.",
    "fact": "Observation from operations on {t}.",
    "document": "Procedure and responsibilities for {t}.",
    "note": "Collected hints on {t}.",
    "config": "Setting for {t}; the values are not stored in the graph.",
    "inbox_item": "Unsorted thought on {t}.",
    "template": "Reusable template for {t}.",
    "project": "Project container for {t}.",
}

BODY_POINTS: tuple[str, ...] = (
    "Measurable before and after", "Way back clearly described", "No new write path",
    "Checked on mobile first", "Edge cases covered by tests", "Fail loudly, not silently",
    "Key figure visible in the pulse", "Dependencies noted", "Reviewed by a second person",
    "Docs linked in the project", "Time zone Europe/Berlin respected", "Least privilege",
)

UPDATE_NOTES: tuple[str, ...] = (
    "Addendum: edge case added", "Addendum: measurement repeated",
    "Addendum: review comment worked in", "Addendum: link to the docs added",
    "Addendum: threshold adjusted", "Addendum: example added",
)

# (src kind, dst kind) → relation. Missing pairs fall back to "mentions".
RELATIONS: dict[tuple[str, str], str] = {
    ("task", "decision"): "implements", ("task", "task"): "depends_on",
    ("task", "concept"): "implements", ("decision", "concept"): "derived_from",
    ("decision", "decision"): "supersedes", ("document", "concept"): "documents",
    ("document", "decision"): "documents", ("document", "task"): "documents",
    ("fact", "task"): "triggered_by", ("fact", "decision"): "triggered_by",
    ("concept", "concept"): "depends_on", ("config", "task"): "depends_on",
    ("template", "document"): "derived_from", ("config", "secret"): "depends_on",
}

TASK_FLOW: dict[str, str] = {"open": "in_progress", "in_progress": "done",
                             "blocked": "in_progress", "done": "closed"}

# Near-duplicates for merge proposals: (project, older title, newer title).
DUPLICATES: tuple[tuple[str, str, str], ...] = (
    ("gateway", "Retry strategy for upstream errors", "Retry strategy upstream errors"),
    ("pulse", "Feed condensing by actor", "Feed condensing per actor"),
    ("station", "Limit check per measurement series", "Limit-check per measurement series"),
    ("lims", "Mapping table test parameters", "Mapping-table test parameters"),
)

COMMIT_SUBJECTS: tuple[str, ...] = (
    "feat: add {t}", "fix: correct {t}", "refactor: tidy up {t}",
    "test: cover {t}", "docs: describe {t}", "chore: follow up {t}",
)

AUTHORS: tuple[tuple[str, str], ...] = (
    ("Alex Example", "alex@demo-labs.example"),
    ("Kim Sample", "kim@demo-labs.example"),
    ("Demo Bot", "bot@demo-labs.example"),
)

ADMIN = ("Alex Example", "alex@demo.ocellio.test")
MEMBER = ("Kim Sample", "kim@demo.ocellio.test")

GITHUB_ACCOUNT = "demo-labs"
GITHUB_INSTALLATION_ID = 90417
GITHUB_APP_ID = 1904170
GITHUB_APP_SLUG = "ocellio-demo-labs"
GITHUB_APP_NAME = "ocellio (Demo)"

SECRET_PROJECT = "gateway"
SECRET_TITLE = "Signing key staging (demo secret)"
SECRET_BODY = "Synthetic placeholder for the guardrail check — not a real key."
HUB_PROJECT = "pulse"
HUB_TITLE = "ADR: Pulse data window 14 days"
# Long, structured body of the hub decision (a44 readability): headings, table,
# lists (also nested), quote, inline and block code, link — screenshots and
# tests/e2e/test_entity_readability.py check the Markdown rendering of the
# entity page with it. It is appended to the random body so that the random
# sequence of the seed stays unchanged.
HUB_BODY = """## Context

The pulse shows what moved since the last visit. Without a limit it read \
the whole event history; at about 300 entities the first call took over \
**two seconds**. Measured with `EXPLAIN ANALYZE` against the demo graph, \
details in the [measurement log](https://docs.example.test/pulse-window).

## Options

| Window | Load time | Coverage | Remark |
|---|---|---|---|
| 7 days | 120 ms | tight | a holiday breaks the window |
| 14 days | 240 ms | good | an older marker counts as "Last 14 days" |
| 30 days | 610 ms | full | above the 300 ms budget |

## Decision

The window is **14 days** long. It covers two working weeks and stays \
within the budget.

1. Read the events of the window once.
2. Derive tiles, feed and counters from them.
3. Filter secret kinds out before every count.

### Consequences

- The pulse loads in about 240 ms.
- A visit marker older than 14 days counts as "Last 14 days".
  - Graph and knowledge read the same marker.
- A longer window stays noted as an option.

> Way back: the limit sits in one place (`window_start`); another \
window needs no migration.

```sql
SELECT event_type, count(*)
  FROM events
 WHERE created_at > now() - interval '14 days'
 GROUP BY event_type;
```"""
