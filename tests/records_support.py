"""Shared fixtures of the audit and log tests: a fixed clock and sample entries."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from ticket_create.audit import AuditEntry

DRAFT_ID = "0123456789abcdef0123456789abcdef"
SHA_A = "a" * 64
SHA_B = "b" * 64
FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)

AUDIT_ENTRY = AuditEntry(
    phase="outcome",
    attempt_id="A" * 22,
    actor="human:tester",
    decision_ids=(),
    action="create",
    target="site-a/PROJ",
    inputs={"draft_id": DRAFT_ID},
    result={"outcome": "created", "key": "PROJ-12"},
)


def fixed_clock() -> Callable[[], datetime]:
    return lambda: FIXED_NOW
