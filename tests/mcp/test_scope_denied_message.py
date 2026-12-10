"""F040 review — a scope denial names the caller's RAW value, not the canonical one.

save_entity and link_entities check the RESOLVED context/kind (ADR
2026-07-02). If the permission_denied message named the resolved value, a
restricted token could probe surface variants and learn whether a foreign
context/kind exists and what it is called canonically ('ACME LABS' ->
"acme-labs", but 'NOPE LABS' -> "NOPE LABS"). For an existing and a missing
foreign value the denial must be the same message apart from the raw value.
The token's own allowed values may still be listed.
"""
from __future__ import annotations

import pytest

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.tokens import generate_personal_token, hash_token
from test_scope_canonical import _call, _mint

EXISTING, MISSING = "ACME LABS", "NOPE LABS"


@pytest.fixture
async def admin_token(pool) -> str:
    plaintext = generate_personal_token()
    await ensure_admin(pool, hash_token(plaintext))
    return plaintext


async def _denial(pool, token: str, tool: str, args: dict) -> str:
    payload = await _call(pool, token, tool, args)
    assert payload.get("error", {}).get("domain_code") == "permission_denied", payload
    return payload["error"]["message"]


def _assert_no_oracle(messages: dict[str, str], canonical: str) -> None:
    """Both denials name only their raw value and are otherwise identical."""
    shapes = set()
    for raw, message in messages.items():
        assert f'"{raw}"' in message, message
        assert f'"{canonical}"' not in message, message
        shapes.add(message.replace(f'"{raw}"', '"<raw>"'))
    assert len(shapes) == 1, messages


async def test_save_entity_context_denial_names_the_raw_value(pool, admin_token):
    await _call(pool, admin_token, "save_entity", {"title": "foreign", "context": "acme-labs"})
    token = await _mint(pool, contexts=["dev"])

    messages = {raw: await _denial(pool, token, "save_entity",
                                   {"title": "probe", "context": raw})
                for raw in (EXISTING, MISSING)}

    _assert_no_oracle(messages, "acme-labs")


async def test_link_entities_context_denial_names_the_raw_value(pool, admin_token):
    await _call(pool, admin_token, "save_entity", {"title": "foreign", "context": "acme-labs"})
    a = await _call(pool, admin_token, "save_entity", {"title": "A", "context": "dev"})
    b = await _call(pool, admin_token, "save_entity", {"title": "B", "context": "dev"})
    token = await _mint(pool, contexts=["dev"])

    messages = {raw: await _denial(pool, token, "link_entities", {
        "src_id": a["node"]["id"], "dst_id": b["node"]["id"],
        "label": "relates_to", "context": raw}) for raw in (EXISTING, MISSING)}

    _assert_no_oracle(messages, "acme-labs")


async def test_save_entity_kind_denial_names_the_raw_value(pool, admin_token):
    await _call(pool, admin_token, "save_entity",
                {"title": "seed", "context": "dev", "kind": "decision"})
    token = await _mint(pool, kinds=["note"])

    messages = {raw: await _denial(pool, token, "save_entity",
                                   {"title": "probe", "context": "dev", "kind": raw})
                for raw in ("Decision", "Nope Kind")}

    _assert_no_oracle(messages, "decision")
