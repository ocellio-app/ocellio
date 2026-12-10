"""What each built-in kind is for, and the write contract it carries.

list_kinds falls back to these descriptions while schema_registry.description
is empty, so an agent in a new client learns the vocabulary from the server
instead of guessing it (agent review 2026-11-28, owner decision "+ok" on
option A). The contract comes from ingest/contracts.py, the one place the
write gate reads it from.
"""
from __future__ import annotations

from ocellio.ingest.contracts import KIND_CONTRACTS

KIND_DESCRIPTIONS: dict[str, str] = {
    "concept": "Reusable knowledge: a pattern, a definition, how something works.",
    "decision": ("An architecture or product decision (ADR). The state lives in "
                 "properties.status (for example proposed, accepted). Link it with "
                 "derived_from, triggered_by, supersedes or part_of."),
    "fact": ("A dated statement: a session handoff (properties.session_type = "
             "handoff), an incident, a milestone or a domain fact."),
    "project": "A container that tasks, decisions and documents are part_of.",
    "task": ("A unit of work, part_of a project. properties.status: open, "
             "in_progress, blocked, done or closed."),
    "document": ("A longer text such as a spec, design, runbook, post-mortem or "
                 "meeting notes; properties.document_type names which."),
    "note": "A source: an article, a quote or a link with a summary.",
    "config": "A URL, variable or setting. Never a secret value.",
    "skill": "An agent workflow stored in the graph; read it with load_skill.",
    "inbox_item": "An unsorted idea or thought, to be triaged later.",
    "commit": ("A git commit, written by the repository webhook from Refs:/Closes: "
               "trailers; it implements the node it references."),
}


def kind_description(name: str, stored: str | None) -> str | None:
    """The stored description wins; a built-in kind falls back to its guide."""
    return stored or KIND_DESCRIPTIONS.get(name)


def kind_contract(name: str) -> dict | None:
    """The properties and edges the write gate checks for *name*, or None."""
    c = KIND_CONTRACTS.get(name)
    if c is None:
        return None
    return {
        "required_props": list(c.required_props),
        "enum_props": {k: list(v) for k, v in c.enum_props.items()},
        "required_edges": list(c.required_edge_relations),
    }
