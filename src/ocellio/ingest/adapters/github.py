"""GitHub push-event adapter. Framework-free: turns a push payload into PushMeta +
ParsedCommit records for ALL commits (parse_push_all).

Reference forms (spec 2026-09-09 §2/§6.3):
  Refs: <tok>[, <tok>]     Closes: <tok>[, <tok>]     (line start, case-insensitive,
                                                       optional "ocellio:" per token)
  [[<tok>]]  [[entities:<tok>]]                       (legacy)
  https?://<host>/entities/<uuid>                     (entity URL, full UUID only)
<tok> = 8–36 hex characters with hyphens (short id = last 8 hex of the UUID, or the full
UUID). Tokens are delivered lower-case and raw (with hyphens); ingest/refs.py
normalizes and resolves them. A 40-hex SHA is deliberately NOT a token.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_HEX = "[0-9a-fA-F]"
_UUID = rf"{_HEX}{{8}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{12}}"
# 8–36 characters, starts and ends with hex, not part of a longer hex/word string.
_TOKEN = rf"{_HEX}[0-9a-fA-F-]{{6,34}}{_HEX}(?![0-9a-zA-Z-])"
_ITEM = rf"(?:ocellio:)?{_TOKEN}"
_REF_RE = re.compile(
    rf"^[ \t]*(?:refs|closes):[ \t]*(?P<list>{_ITEM}(?:[ \t]*,[ \t]*{_ITEM})*)"
    rf"|\[\[(?:entities:)?(?P<bracket>{_TOKEN})\]\]"
    rf"|https?://[^/\s]+/entities/(?P<url>{_UUID})(?![0-9a-zA-Z-])",
    re.IGNORECASE | re.MULTILINE,
)
_ITEM_RE = re.compile(rf"(?:ocellio:)?({_TOKEN})", re.IGNORECASE)


def parse_entity_refs(message: str) -> list[str]:
    """All reference tokens of a commit message, lower-case, de-duplicated, in
    order of appearance."""
    seen: dict[str, None] = {}
    for m in _REF_RE.finditer(message or ""):
        if m.group("list") is not None:
            tokens = _ITEM_RE.findall(m.group("list"))
        else:
            tokens = [m.group("bracket") or m.group("url")]
        for tok in tokens:
            seen.setdefault(tok.lower(), None)
    return list(seen)


@dataclass(frozen=True)
class PushMeta:
    repo: str
    ref: str
    branch: str
    is_default_branch: bool
    before: str
    after: str
    compare: str
    forced: bool
    deleted: bool
    pusher: str
    installation_id: int | None


@dataclass(frozen=True)
class ParsedCommit:
    """A commit of the payload.

    sha/short_sha/url are deliberately duplicated: in `properties` (this is how
    hooks/github_push.py writes them unchanged to the commit node) and as fields (this
    is how the app path reads them without digging in the dict). Both ways are contract.
    """

    title: str
    body: str
    properties: dict
    refs: list[str]
    sha: str = ""
    short_sha: str = ""
    url: str = ""
    distinct: bool = True


def _branch_from_ref(ref: str) -> str:
    for prefix in ("refs/heads/", "refs/tags/"):
        if ref.startswith(prefix):
            return ref[len(prefix):]
    return ref


def _installation_id(payload: dict) -> int | None:
    raw = (payload.get("installation") or {}).get("id")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _push_meta(payload: dict) -> PushMeta:
    repository = payload.get("repository") or {}
    ref = payload.get("ref", "") or ""
    branch = _branch_from_ref(ref)
    default_branch = repository.get("default_branch") or ""
    is_default = bool(default_branch) and ref.startswith("refs/heads/") \
        and branch == default_branch
    return PushMeta(
        repo=repository.get("full_name", "") or "",
        ref=ref,
        branch=branch,
        is_default_branch=is_default,
        before=payload.get("before", "") or "",
        after=payload.get("after", "") or "",
        compare=payload.get("compare", "") or "",
        forced=bool(payload.get("forced", False)),
        deleted=bool(payload.get("deleted", False)),
        pusher=(payload.get("pusher") or {}).get("name", "") or "",
        installation_id=_installation_id(payload),
    )


def _parse_commit(c: dict, *, repo: str, branch: str) -> ParsedCommit:
    message = c.get("message", "") or ""
    sha = c.get("id", "") or ""
    author = c.get("author") or {}
    title = message.splitlines()[0][:200] if message else (sha[:12] or "commit")
    url = c.get("url", "") or ""
    return ParsedCommit(
        title=title,
        body=message,
        properties={
            "sha": sha,
            "short_sha": sha[:12],
            "url": url,
            "author": author.get("name", ""),
            "author_email": author.get("email", ""),
            "committed_at": c.get("timestamp", ""),
            "repo": repo,
            "branch": branch,
        },
        refs=parse_entity_refs(message),
        sha=sha,
        short_sha=sha[:12],
        url=url,
        distinct=bool(c.get("distinct", True)),
    )


def parse_push_all(payload: dict) -> tuple[PushMeta, list[ParsedCommit]]:
    """Push meta + ALL commits of the payload (also without reference, also distinct=false).

    The order is that of the GitHub delivery: oldest commit first, newest
    last (`head_commit` is the last element). Downstream tasks rely on
    this (the push row caps at the newest 50, the project page reads the head title
    from the last element, the pulse only reverses for display).
    """
    meta = _push_meta(payload)
    commits = [_parse_commit(c, repo=meta.repo, branch=meta.branch)
               for c in (payload.get("commits") or []) if isinstance(c, dict)]
    return meta, commits
