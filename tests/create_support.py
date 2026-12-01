"""Builders shared by the ``create`` plan-round tests (issue #35)."""

from __future__ import annotations

import hashlib
from typing import Any

from ticket_create import drafts
from ticket_create.drafts import Attempt, Draft

D0 = "0123456789abcdef0123456789abcdef"
NOW = "2026-01-02T03:04:05.123456Z"
BODY = "Stored body"
SHA = "a" * 64


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def attempt(n: int = 1, outcome: str = "unknown", generation: int = 0, **kw: Any) -> Attempt:
    suffix = "" if generation == 0 else f":{generation}"
    base: dict[str, Any] = {
        "n": n,
        "generation": generation,
        "key": f"ticket-create:{D0}{suffix}",
        "site": "main",
        "project": "PROJ",
        "plan_sha256": SHA,
        "body_sha256": sha(BODY),
        "started_at": NOW,
        "outcome": outcome,
        "attempt_id": f"att{n:019d}ab"[:22],
        "ticketctl_attempt_id": None,
        "ticket_key": None,
    }
    return Attempt(**{**base, **kw})


def draft(attempts: tuple[Attempt, ...] = (), generation: int = 0, **kw: Any) -> Draft:
    base: dict[str, Any] = {
        "draft_id": D0,
        "status": "ready",
        "origin": "interactive",
        "created_at": NOW,
        "updated_at": NOW,
        "site": "main",
        "project": "PROJ",
        "repo": None,
        "type": "Task",
        "title": "Stored title",
        "body_md": BODY,
        "parent": None,
        "assignee": None,
        "ticket_labels": (),
        "fields": {},
        "notes": None,
        "overrides": (),
        "seed": drafts.Seed(),
        "warnings": (),
        "agent_id": None,
        "run_token": None,
        "artifact": None,
        "failure": None,
        "generation": generation,
        "created_key": None,
        "created_url": None,
        "sprint": drafts.Sprint(),
        "attempts": attempts,
    }
    return Draft(**{**base, **kw})
