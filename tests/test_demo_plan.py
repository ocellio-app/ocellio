"""Demo plan (Release T review): every update op must be built from the state
the real write paths leave behind — in particular after a revert of an
update, which restores the full pre-image (core/revert.py, node_updated).

Pure planning, no database: the ops are replayed against a small model of
the node projection (body, properties, pre-image of the latest update).
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ocellio.ops import demo_vocab as V
from ocellio.ops.demo_plan import build_plan

NOW = datetime(2026, 9, 29, 14, 30, tzinfo=timezone.utc)
SEEDS = (20260929, 1, 7, 42, 2024)


def _replay(ops):
    """Yield (op, state-before-op) for every update; the state follows the
    real semantics: update stores the pre-image, revert restores it."""
    state: dict[str, dict] = {}
    for op in ops:
        d = op.data
        if op.action in ("entity", "project"):
            state[d["key"]] = {"body": d["body"], "props": dict(d["properties"]), "pre": None}
        elif op.action == "update":
            cur = state[d["key"]]
            yield op, {"body": cur["body"], "props": dict(cur["props"])}
            pre = {"body": cur["body"], "props": dict(cur["props"])}
            if d.get("body") is not None:
                cur["body"] = d["body"]
            if d.get("properties_patch"):
                cur["props"] = {**cur["props"], **d["properties_patch"]}
            cur["pre"] = pre
        elif op.action == "revert_update":
            cur = state[d["key"]]
            assert cur["pre"] is not None, f"revert of {d['key']} without an update"
            cur["body"], cur["props"], cur["pre"] = cur["pre"]["body"], cur["pre"]["props"], None


def _reverted_updates(ops) -> int:
    return sum(1 for op in ops if op.action == "revert_update")


@pytest.mark.parametrize("seed", SEEDS)
def test_updates_build_on_the_state_after_a_revert(seed):
    ops = build_plan(NOW, seed)
    assert _reverted_updates(ops) >= 1
    for op, before in _replay(ops):
        body = op.data.get("body")
        if body is not None:
            assert body.rsplit("\n\n", 1)[0] == before["body"], (
                f"{op.data['key']} at {op.at}: update does not extend the current body")
        patch = op.data.get("properties_patch") or {}
        if "status" in patch and before["props"].get("status") in V.TASK_FLOW:
            assert patch["status"] == V.TASK_FLOW[before["props"]["status"]], (
                f"{op.data['key']} at {op.at}: status jumps from "
                f"{before['props']['status']} to {patch['status']}")


def test_a_reverted_addendum_does_not_come_back():
    """The review case (seed 20260929): station.15 got an addendum on 21.09.,
    it was reverted on 24.09.; the next update must not carry it again."""
    ops = build_plan(NOW, 20260929)
    reverted: dict[str, str] = {}
    latest: dict[str, str | None] = {}         # addendum of the latest update, if any
    for op in ops:
        key, body = op.data.get("key"), op.data.get("body")
        if op.action == "update":
            if body is not None and key in reverted:
                assert reverted[key] not in body, (key, op.at)
            latest[key] = body.rsplit("\n\n", 1)[-1] if body is not None else None
        elif op.action == "revert_update" and latest.get(key):
            reverted[key] = latest.pop(key)
    assert reverted
