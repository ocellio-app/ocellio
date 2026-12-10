from datetime import datetime
from typing import Any, Literal, Self
from uuid import UUID
from pydantic import BaseModel, Field, model_validator

# v1 parity (wave 1 #6): link_entities accepts manual/computed/imported in
# addition to the ocellio-native sources. "github" marks writes of the GitHub-App
# webhook — push → commit nodes + edges (Spec 2026-09-09 §4/§7); the actor on
# those writes is "github" as well.
Source = Literal["human", "agent", "curator", "import", "llm-inferred",
                 "manual", "computed", "imported", "github"]

EventType = Literal[
    "node_created", "node_updated", "node_archived",
    "edge_created", "edge_invalidated", "node_merged", "revert",
]


class Event(BaseModel):
    """An immutable record as stored in `events`. `payload` carries the delta;
    for mutations it also carries the pre-image needed to invert the event."""
    seq: int | None = None          # assigned by the DB on insert
    id: UUID
    event_type: EventType
    target: Literal["node", "edge"]
    target_id: UUID
    payload: dict[str, Any]
    context: str
    actor: str
    source: Source
    confidence: float | None = None
    caused_by: UUID | None = None
    idempotency_key: str | None = None
    created_at: datetime | None = None


class CreateNode(BaseModel):
    title: str
    kind: str | None = None
    body: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)
    context: str
    idempotency_key: str | None = None


class UpdateNode(BaseModel):
    id: UUID
    expected_version: int
    title: str | None = None
    body: str | None = None
    # Replaces the whole properties object; {} clears it.
    properties: dict[str, Any] | None = None
    # F006(b): merged into the stored object by core.update_node — top-level
    # keys overwrite, a None value deletes its key, no deep merge; {} leaves
    # properties untouched, but the update still counts (version + 1, a
    # node_updated event). Agents lost keys by sending only the changed one
    # in `properties`.
    properties_patch: dict[str, Any] | None = None
    idempotency_key: str | None = None

    @model_validator(mode="after")
    def _replace_or_patch(self) -> Self:
        # Both at once has no single meaning (does the patch apply to the old
        # or the new object?), so refuse it rather than let one silently win.
        if self.properties is not None and self.properties_patch is not None:
            raise ValueError(
                "properties and properties_patch are mutually exclusive: "
                "properties replaces the whole object, properties_patch "
                "merges keys into the stored one")
        return self


class CreateEdge(BaseModel):
    src_id: UUID
    dst_id: UUID
    label: str
    properties: dict[str, Any] = Field(default_factory=dict)
    context: str
    confidence: float | None = None
    idempotency_key: str | None = None
