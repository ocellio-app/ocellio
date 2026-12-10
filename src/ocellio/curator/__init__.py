"""Curator (S3) — the self-improvement engine.

A mechanic worker (consolidation, auto-linking, …) proposes a graph action; the
proposal is staged in `proposals` and routed by governance to either human/agent
review (`/proposals`, MCP) or auto-apply. Applying dispatches to the existing
event-sourced core commands, so every curator action is auditable and revertable.

The package holds the proposal lifecycle, the conservative governance and the
mechanics (consolidation, auto-linking, promotion and the opt-in ones).
"""
