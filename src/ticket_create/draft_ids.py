"""Draft id resolution: a full id or a unique prefix (interface: Commands).

The store (a later issue) supplies the ids it knows. ``grammars.draft_ref`` has already
rejected a value that is not 6 to 32 lowercase hex characters (exit 2).
"""

from __future__ import annotations

from collections.abc import Iterable

from .errors import ambiguous_draft, not_found
from .grammars import DRAFT_ID_LEN


def resolve_draft_id(ref: str, known: Iterable[str]) -> str:
    """The one draft id ``ref`` names: exit 10 for none, exit 21 ``ambiguous_draft`` for several."""
    ids = set(known)
    if len(ref) == DRAFT_ID_LEN:
        if ref in ids:
            return ref
        raise not_found(ref)
    hits = sorted(i for i in ids if i.startswith(ref))
    if not hits:
        raise not_found()
    if len(hits) > 1:
        raise ambiguous_draft(hits)
    return hits[0]


def resolve_all(refs: Iterable[str], known: Iterable[str]) -> list[str]:
    """Resolve several refs (``discard``); the first failure wins and nothing is partial."""
    ids = list(known)
    out: list[str] = []
    for ref in refs:
        full = resolve_draft_id(ref, ids)
        if full not in out:
            out.append(full)
    return out
