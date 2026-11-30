"""The golden files of this repository (issue #7).

How to add a golden case (see also the docstring of ``tests/golden.py``):

1. A test builds the document the command or hook really produces and calls
   ``golden.assert_golden("cli", "<command>", "<case>", doc)`` (kinds: ``cli``, ``hooks``,
   ``records``; names and cases are lower case letters, digits and hyphens).
2. Run ``make golden-update`` once, read the new ``tests/golden/<kind>/<name>/<case>.json`` and
   ``tests/golden/MANIFEST.json`` in the diff, and commit both.
3. If the command was listed in ``golden.PENDING``, delete its entry in the same commit.

Cases here are rendered by the real code where it exists (the error envelope). The hook payloads
and the audit and log records have no writer yet, so their cases are specimens written out by
hand: they pin the shape the writers must produce.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests import golden
from ticket_create.errors import CliError, envelope
from ticket_create.sanitize import sanitize

DRAFT_ID = "0123456789abcdef0123456789abcdef"
SHA_A = "a" * 64
SHA_B = "b" * 64
TS = "2026-01-02T03:04:05.123456Z"

# --- cli/error: rendered by the real envelope ---------------------------------------------------

ERRORS: dict[str, CliError] = {
    "usage": CliError(
        "usage", "--idea and --idea-file cannot be combined", reason="invalid_combination"
    ),
    "draft-not-found": CliError("draft_not_found", "no such draft", draft_id=DRAFT_ID),
    "ambiguous-draft": CliError(
        "ambiguous_draft",
        "the draft id prefix matches several drafts",
        details={"candidates": [DRAFT_ID, "0123456789abcdef" + "f" * 16]},
    ),
    "invalid-config": CliError(
        "invalid_config",
        "timeout: not a duration",
        reason="invalid_config",
        details={"config_key": "timeout"},
    ),
    "tool-missing": CliError(
        "tool_missing",
        "ticketctl is not installed",
        details={"tool": "ticketctl", "install": "see the ticketctl README"},
    ),
    "tool-too-old": CliError(
        "tool_too_old",
        "ticketctl is too old",
        details={"tool": "ticketctl", "minimum": "0.1.0", "found": "0.0.9"},
    ),
    "needs-human": CliError("needs_human", "create needs a human at a terminal"),
    "refused-already-created": CliError(
        "refused",
        "the draft is already created",
        reason="already_created",
        draft_id=DRAFT_ID,
        details={"existing_key": "PROJ-12"},
    ),
    "missing-required-fields": CliError(
        "missing_required_fields",
        "ticketctl needs more fields",
        reason="missing_required_fields",
        draft_id=DRAFT_ID,
        details={
            "required_fields": [
                {"name": "Severity", "kind": "option", "allowed_values": ["low", "high"]},
                {"name": "Notes", "kind": "text"},
            ]
        },
    ),
    "outcome-unknown": CliError(
        "outcome_unknown",
        "the connection dropped after the request was sent",
        draft_id=DRAFT_ID,
        details={"key": "PROJ-13", "step": "create"},
    ),
    "unicode-message": CliError("internal", "café ☃ 日本語"),
}


@pytest.mark.parametrize("case", sorted(ERRORS))
def test_error_envelope_goldens(case: str) -> None:
    golden.assert_golden("cli", "error", case, envelope(ERRORS[case], sanitize))


def test_the_error_envelope_is_the_text_the_cli_prints(capsys: pytest.CaptureFixture[str]) -> None:
    from ticket_create.cli import main

    assert main(["--json", "list", "--limit", "0"]) == 2
    doc: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert set(doc) == {"error"}
    golden.assert_golden("cli", "error", "usage-from-argv", doc)


# --- hooks: specimens, to be rendered by the hook runner (TODO(#28)) --------------------------

HOOKS: dict[tuple[str, str], dict[str, Any]] = {
    ("pre-draft", "interactive"): {
        "tool": "ticket-create",
        "hook": "pre-draft",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "origin": "interactive",
        "site": "site-a",
        "project": "PROJ",
        "type": None,
        "mode": "interactive",
        "skill": "draft-ticket",
        "has_seed": True,
        "seed_bytes": 42,
        "continue": False,
        "reads_third_party": False,
        "tainted": False,
    },
    ("post-draft", "ready"): {
        "tool": "ticket-create",
        "hook": "post-draft",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "origin": "headless",
        "status": "ready",
        "failure": None,
        "outcome": "done",
        "site": "site-a",
        "project": "PROJ",
        "type": None,
        "sizes": {"title": 31, "body": 1204},
        "artifact_sha256": SHA_A,
        "event_id": "ev-abcdefghijklmnop",
        "reads_third_party": False,
        "tainted": False,
    },
    ("post-draft", "failed"): {
        "tool": "ticket-create",
        "hook": "post-draft",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "origin": "headless",
        "status": "failed",
        "failure": {"code": "artifact_invalid", "outcome": "done", "detail": "schema"},
        "outcome": "done",
        "site": "site-a",
        "project": "PROJ",
        "type": None,
        "sizes": None,
        "artifact_sha256": None,
        "event_id": "ev-abcdefghijklmnop",
        "reads_third_party": False,
        "tainted": False,
    },
    ("post-create", "created"): {
        "tool": "ticket-create",
        "hook": "post-create",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "result": "created",
        "site": "site-a",
        "project": "PROJ",
        "key": "PROJ-12",
        "sprint_step": "none",
        "attempt": {"n": 1, "plan_sha256": SHA_B},
        "event_id": "ev-abcdefghijklmnop",
        "dedupe_key": "ticket-create:" + DRAFT_ID,
        "reads_third_party": False,
        "tainted": False,
    },
    ("post-create", "sprint-only"): {
        "tool": "ticket-create",
        "hook": "post-create",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "result": "partial",
        "site": "site-a",
        "project": "PROJ",
        "key": "PROJ-12",
        "sprint_step": "failed",
        "attempt": None,
        "event_id": "ev-abcdefghijklmnop",
        "dedupe_key": None,
        "reads_third_party": False,
        "tainted": False,
    },
}


@pytest.mark.parametrize(("hook", "case"), sorted(HOOKS))
def test_hook_payload_goldens(hook: str, case: str) -> None:
    golden.assert_golden("hooks", hook, case, HOOKS[(hook, case)])


# --- records: specimens, to be rendered by the writers (TODO(#13)) ----------------------------

AUDIT: dict[str, dict[str, Any]] = {
    "attempted-create": {
        "ts": TS,
        "seq": 1,
        "phase": "attempted",
        "attempt_id": "A" * 22,
        "actor": "human:tester",
        "decision_id": None,
        "action": "create",
        "target": "site-a/PROJ",
        "inputs": {
            "draft_id": DRAFT_ID,
            "dedupe_key": "ticket-create:" + DRAFT_ID,
            "plan_sha256": SHA_A,
            "body_sha256": SHA_B,
            "origin": "interactive",
            "overrides": ["title"],
            "override_count": 1,
            "override_escalation": None,
        },
        "result": {"outcome": "attempted"},
    },
    "outcome-created": {
        "ts": TS,
        "seq": 2,
        "phase": "outcome",
        "attempt_id": "A" * 22,
        "actor": "human:tester",
        "decision_id": ["decision-1"],
        "action": "create",
        "target": "site-a/PROJ",
        "inputs": {"draft_id": DRAFT_ID},
        "result": {
            "key": "PROJ-12",
            "reused": False,
            "ticketctl_attempt_id": "tc-1",
            "outcome": "created",
            "code": None,
        },
    },
    "outcome-draft": {
        "ts": TS,
        "seq": 3,
        "phase": "outcome",
        "attempt_id": None,
        "actor": "auto:tester",
        "decision_id": None,
        "action": "draft",
        "target": DRAFT_ID,
        "inputs": {"draft_id": DRAFT_ID, "origin": "headless", "agent_id": "ag-abcdefgh"},
        "result": {"outcome": "ready"},
    },
}

LOG: dict[str, dict[str, Any]] = {
    "command": {
        "ts": TS,
        "seq": 1,
        "level": "info",
        "event": "command",
        "command": "draft",
        "exit_code": 0,
        "duration_ms": 1520,
        "draft_id": DRAFT_ID,
        "artifact_sha256": SHA_A,
        "counts": {"warnings": 1},
    },
    "hook-result": {
        "ts": TS,
        "seq": 2,
        "level": "warn",
        "event": "hook_result",
        "hook": "pre-draft",
        "object_id": DRAFT_ID,
        "exit_code": 11,
        "duration_ms": 30,
        "timed_out": False,
        "async": False,
        "vetoed": True,
        "decision_ids": ["decision-1"],
    },
    "session": {
        "ts": TS,
        "seq": 3,
        "level": "info",
        "event": "session",
        "draft_id": DRAFT_ID,
        "agent_id": "ag-abcdefgh",
        "phase": "session",
        "outcome": "done",
        "end_reason": "report_done",
    },
}


@pytest.mark.parametrize("case", sorted(AUDIT))
def test_audit_record_goldens(case: str) -> None:
    golden.assert_golden("records", "audit", f"{case}", AUDIT[case])


@pytest.mark.parametrize("case", sorted(LOG))
def test_log_record_goldens(case: str) -> None:
    golden.assert_golden("records", "log", f"{case}", LOG[case])


# --- the contract the goldens carry -----------------------------------------------------------


def test_the_repository_tree_is_consistent() -> None:
    assert golden.check_tree() == []


def test_every_golden_file_validates_against_its_schema() -> None:
    for path in golden.golden_files():
        rel = golden.schema_for(path)
        golden.validator(rel).validate(json.loads(path.read_text(encoding="utf-8")))


def test_every_hook_golden_is_public_and_carries_no_model_text() -> None:
    files = [p for p in golden.golden_files() if p.relative_to(golden.GOLDEN).parts[0] == "hooks"]
    assert {p.parent.name for p in files} == {"pre-draft", "post-draft", "post-create"}
    for path in files:
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc["reads_third_party"] is False
        assert doc["tainted"] is False
        assert not {"title", "body", "body_md", "notes", "labels", "repo", "run_token"} & set(doc)


def test_a_hook_payload_with_model_text_or_taint_is_rejected() -> None:
    check = golden.validator("hooks/post-draft.json")
    good = HOOKS[("post-draft", "ready")]
    check.validate(good)
    for bad in (
        {**good, "title": "text"},
        {**good, "tainted": True},
        {**good, "reads_third_party": True},
        {k: v for k, v in good.items() if k != "tainted"},
    ):
        assert not check.is_valid(bad)
