"""The instructions text the MCP server sends in its initialize handshake.

Every client shows it to its agent before the first tool call, so an agent in a
new client starts with the right entry point and writing rules instead of a raw
context_load dump (agent review 2026-11-28, owner decision "+ok" on option A).
Keep it short: it costs context in every session. tests/mcp/test_instructions.py
checks that every tool it names exists.
"""

INSTRUCTIONS = """\
ocellio is a knowledge graph for people and agents: nodes with a kind, a title, \
a markdown body and properties, joined by typed edges and separated by context \
namespaces. Content stays in the language it was written in.

Start of a session
- context_load(mode="briefing", context=...) returns focus projects, open tasks \
waiting for someone, the latest handoff per focus project and proposed decisions. \
Plain context_load returns the most recent nodes (often commits): narrow it with \
kinds, limit and property_keys.
- list_skills / load_skill return workflows stored in the graph (for example \
coding or project management). Load the one that fits your role before writing.
- list_kinds describes each kind and its write contract; list_relations lists \
the edge labels in use.

Reading
- search_entities (2-4 words, optional kinds/context) before answering a domain \
question or creating anything.
- get_related(id, labels=[...]) for a node's neighbourhood instead of many \
get_entity calls; filter labels to skip commit edges. get_entity returns the \
full body. Tools take full UUIDs.

Writing
- Search for duplicates first. save_entity with a fitting kind; properties is \
an object. Pass part_of / related links when creating.
- The body of an active node is the current truth. When something changes, \
rewrite the body and keep history in a closing "## Changelog" section, never in \
override properties such as addendum_* or changed_<date>.
- update_entity needs expected_version. properties replaces all properties; \
properties_patch merges top-level keys. Check the returned properties.
- A new version of a node: save it, link it to the old one with supersedes, \
then archive_entity the old one. Nothing is deleted; unlink_entity only ends \
an edge.
- link_entities with a precise relation (part_of, depends_on, supersedes, \
documents, derived_from, triggered_by, implements); relates_to is no catch-all. \
Every decision gets at least one of derived_from, triggered_by, supersedes or \
part_of.
- Reuse property names that already exist (status, priority, document_type) \
instead of inventing synonyms. Secret values are never readable over MCP.

Commits
- A commit links to a node with a trailer line "Refs: <id>" or "Closes: <id>". \
<id> is the full UUID or its short id, the last 8 hex characters of the UUID. \
Compute it, never retype it. connect_repo links a repository to a project.

End of a session
- Save a handoff: kind fact, properties.session_type "handoff", part_of the \
project, title "<project> Handoff <date> - <topic>".
- lint_graph reports orphans, stale nodes and duplicate titles.
"""
