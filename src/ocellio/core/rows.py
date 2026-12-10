"""Row helpers shared across layers (audit F073: one definition, imported)."""
from __future__ import annotations

import json
from typing import Any


def as_dict(val: dict[str, Any] | str) -> dict[str, Any]:
    """jsonb column value -> dict. The pool registers no JSON codec, so jsonb
    arrives as text; an already decoded dict passes through unchanged."""
    return val if isinstance(val, dict) else json.loads(val)
