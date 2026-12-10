"""Shared write-boundary gate. Pool-free, framework-free — callable from both the
webhook router and MCP save_entity. Enforces KIND_CONTRACTS for kinds that have a
contract; no-op otherwise. The CALLER decides what to do with the violations
(webhook → 422; MCP → warn hints)."""
from __future__ import annotations

from dataclasses import dataclass

from ocellio.canon.canonical_key import canonical_key
from ocellio.ingest.contracts import KIND_CONTRACTS


@dataclass(frozen=True)
class Violation:
    field: str
    code: str
    message: str


def validate_node_write(kind: str | None, properties: dict,
                        edge_specs: list[dict]) -> list[Violation]:
    # Look up via the canonical key so case/punctuation aliases ("Commit",
    # "co-mmit") cannot dodge the gate — KIND_CONTRACTS keys are canonical-key
    # form, and this is registration-independent (does not rely on resolve_label
    # having seen the kind before).
    contract = KIND_CONTRACTS.get(canonical_key(kind)) if kind else None
    if contract is None:
        return []

    props = properties or {}
    specs = edge_specs or []
    out: list[Violation] = []

    for key in contract.required_props:
        val = props.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            out.append(Violation(key, "required_prop_missing",
                                  f'kind "{kind}" requires a non-empty "{key}"'))

    for key, allowed in contract.enum_props.items():
        if key in props and props[key] not in allowed:
            out.append(Violation(
                key, "enum_violation",
                f'"{key}"={props[key]!r} is not one of {list(allowed)}'))

    if contract.required_edge_relations:
        present = {s.get("relation") for s in specs}
        if not (present & set(contract.required_edge_relations)):
            rels = list(contract.required_edge_relations)
            out.append(Violation(
                "edges", "required_edge_missing",
                f'kind "{kind}" requires an edge with relation in {rels}'))

    return out
