"""The golden files of this repository (issue #7).

How to add a golden case (see also the docstring of ``tests/golden.py``):

1. A test builds the document the command or hook really produces and calls
   ``golden.assert_golden("cli", "<command>", "<case>", doc)`` (kinds: ``cli``, ``hooks``,
   ``records``; names and cases are lower case letters, digits and hyphens).
2. Run ``make golden-update`` once, read the new ``tests/golden/<kind>/<name>/<case>.json`` and
   ``tests/golden/MANIFEST.json`` in the diff, and commit both.
3. If the command was listed in ``golden.PENDING``, delete its entry in the same commit.

Cases here are rendered by the real code: the error envelope, the audit and log writers and the
export command. The hook payloads have no writer yet, so their cases are specimens written out by
hand: they pin the shape the writer must produce, and the issue that owns it (hooks #28) must
replace them with output rendered by that code.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from tests.create_support import Env, plan_doc
from tests.manage_support import GOLDEN_CASES
from tests.records_support import FIXED_NOW
from tests.test_draft import DRAFT_CASES
from tests.test_siblings import install_fakes, versions
from tests.test_validate import FULL_DENY, GOOD, Setup, profile
from ticket_create import audit, hooks, log
from ticket_create.audit import AuditEntry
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


# Cases rendered through ``main``: case name -> argv.
ARGV_CASES: dict[str, list[str]] = {
    "usage-from-argv": ["--json", "list", "--limit", "0"],
    "usage-from-argv-unicode": ["--json", "--caf\u00e9-\u2603"],
}


@pytest.mark.parametrize("case", sorted(ARGV_CASES))
def test_the_error_envelope_is_the_text_the_cli_prints(
    case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_create.cli import main

    assert main(ARGV_CASES[case]) == 2
    out = capsys.readouterr().out
    assert out.isascii(), "--json output is ASCII-only JSON (interface: Global flags)"
    doc: dict[str, Any] = json.loads(out)
    assert set(doc) == {"error"}
    golden.assert_golden("cli", "error", case, doc)


def test_a_non_ascii_message_reaches_the_golden_unescaped() -> None:
    doc = json.loads(
        (golden.GOLDEN / "cli" / "error" / "usage-from-argv-unicode.json").read_text("utf-8")
    )
    assert "caf\u00e9-\u2603" in doc["error"]["message"]


# --- cli/validate: rendered by the real command against fake siblings -------------------------


def _tools(s: Setup, ticketctl: str | None = GOOD[0], agent_spawn: str | None = GOOD[1]) -> None:
    s.tools(ticketctl, agent_spawn)


def _one_sibling(s: Setup) -> None:
    versions(s.sc, *GOOD)
    s.bin = install_fakes(s.tmp, s.sc, tools=("ticketctl",))


# case -> (exit code, setup, argv, config text or a function of tmp dir)
VALIDATE: dict[str, tuple[int, Any, tuple[str, ...], str | Callable[[Path], str] | None]] = {
    "ok-offline": (0, _tools, (), None),
    "ok-probe": (0, _tools, ("--probe",), None),
    "profile-denies": (
        0,
        _tools,
        (),
        lambda tmp: profile(tmp, FULL_DENY),
    ),
    "profile-missing-deny": (
        0,
        _tools,
        (),
        lambda tmp: profile(tmp, ["Bash(ticketctl:*)"]),
    ),
    "probe-version-unreadable": (
        0,
        lambda s: _tools(s, GOOD[0], "agent-spawn 0.0.0\n"),
        ("--probe",),
        None,
    ),
    "tool-missing": (12, _one_sibling, (), None),
    "tool-too-old": (
        12,
        lambda s: _tools(s, "ticketctl 0.1.0\n", GOOD[1]),
        ("--probe",),
        None,
    ),
    "invalid-config": (2, _tools, (), "mode: sideways\n"),
}


@pytest.mark.parametrize("case", sorted(VALIDATE))
def test_validate_goldens(case: str, tmp_path: Path) -> None:
    code, setup, argv, config = VALIDATE[case]
    s = Setup(tmp_path)
    setup(s)
    text: str | None = config(tmp_path) if callable(config) else config
    got, doc, out, _ = s.run(*argv, config=text)
    assert got == code
    assert out.isascii()
    golden.assert_golden("cli", "validate", case, doc)


# --- cli/create: the dry-run document, rendered by the real command against a fake ticketctl --

CREATE_ID = "0123456789abcdef0123456789abcdef"


def _ready(env: Env) -> tuple[int, tuple[str, ...]]:
    env.plan()
    return 0, ()


def _overridden(env: Env) -> tuple[int, tuple[str, ...]]:
    env.plan()
    return 0, ("--type", "Bug", "--parent", "PROJ-9", "--ticket-label", "a", "--set", "Points=3")


def _blocked(env: Env) -> tuple[int, tuple[str, ...]]:
    env.fail(
        22,
        "invalid_request",
        reason="missing_required_fields",
        details={
            "required_fields": [{"name": "Severity", "kind": "option", "allowed_values": ["low"]}]
        },
    )
    return 22, ()


def _already_created(env: Env) -> tuple[int, tuple[str, ...]]:
    env.plan(plan_doc(steps=False, match="PROJ-7", description="Stored body"))
    return 0, ()


def _again(env: Env) -> tuple[int, tuple[str, ...]]:
    env.plan(plan_doc(key=f"ticket-create:{CREATE_ID}:1"))
    return 0, ("--again",)


# case -> (draft status, setup of the scripted ticketctl, returns (exit code, extra argv))
CREATE: dict[str, tuple[str, Callable[[Env], tuple[int, tuple[str, ...]]]]] = {
    "dry-run-ready": ("ready", _ready),
    "dry-run-overridden": ("ready", _overridden),
    "dry-run-blocked": ("ready", _blocked),
    "dry-run-already-created": ("ready", _already_created),
    "dry-run-again": ("created", _again),
}


@pytest.mark.parametrize("case", sorted(CREATE))
def test_create_goldens(case: str, tmp_path: Path) -> None:
    status, setup = CREATE[case]
    env = Env(tmp_path)
    env.seed(status=status, **({"created_key": "PROJ-1"} if status == "created" else {}))
    code, extra = setup(env)
    got, out, _ = env.run("--dry-run", "--json", *extra)
    assert got == code
    assert out.isascii()
    golden.assert_golden("cli", "create", case, json.loads(out))


# --- hooks: the field values of each case; the payload is rendered by ``hooks.build_payload`` ---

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
    ("pre-draft", "headless-continue"): {
        "tool": "ticket-create",
        "hook": "pre-draft",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "origin": "headless",
        "site": "site-a",
        "project": "PROJ",
        "type": "Task",
        "mode": "headless",
        "skill": "draft-ticket",
        "has_seed": False,
        "seed_bytes": 0,
        "continue": True,
        "reads_third_party": False,
        "tainted": False,
    },
    ("pre-create", "headless-again"): {
        "tool": "ticket-create",
        "hook": "pre-create",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "origin": "headless",
        "site": "site-a",
        "project": "PROJ",
        "type": "Bug",
        "generation": 1,
        "again": True,
        "attempt_count": 2,
        "prior_outcomes": ["failed", "unknown"],
        "plan_sha256": SHA_A,
        "dedupe_key": f"ticket-create:{DRAFT_ID}:1",
        "overrides": ["assignee", "type"],
        "warnings": ["duplicate_candidates", "previous_attempt_unknown"],
        "sprint_requested": True,
        "actor": "human:alex",
        "event_id": "ev-abcdefghijklmnop",
        "reads_third_party": False,
        "tainted": False,
    },
    ("pre-create", "interactive"): {
        "tool": "ticket-create",
        "hook": "pre-create",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "origin": "interactive",
        "site": "site-a",
        "project": "PROJ",
        "type": None,
        "generation": 0,
        "again": False,
        "attempt_count": 0,
        "prior_outcomes": [],
        "plan_sha256": SHA_A,
        "dedupe_key": f"ticket-create:{DRAFT_ID}",
        "overrides": [],
        "warnings": [],
        "sprint_requested": False,
        "actor": "human:alex",
        "event_id": "ev-abcdefghijklmnop",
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
        "type": "Bug",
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
        "link_step": "none",
        "link_counts": {"total": 0, "done": 0},
        "attempt": {"n": 1, "plan_sha256": SHA_B},
        "event_id": "ev-abcdefghijklmnop",
        "dedupe_key": "ticket-create:" + DRAFT_ID,
        "reads_third_party": False,
        "tainted": False,
    },
    ("post-create", "reused"): {
        "tool": "ticket-create",
        "hook": "post-create",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "result": "reused",
        "site": "site-a",
        "project": "PROJ",
        "key": "PROJ-12",
        "sprint_step": "done",
        "link_step": "none",
        "link_counts": {"total": 0, "done": 0},
        "attempt": {"n": 2, "plan_sha256": SHA_B},
        "event_id": "ev-abcdefghijklmnop",
        "dedupe_key": "ticket-create:" + DRAFT_ID,
        "reads_third_party": False,
        "tainted": False,
    },
    ("post-create", "failed"): {
        "tool": "ticket-create",
        "hook": "post-create",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "result": "failed",
        "site": "site-a",
        "project": "PROJ",
        "key": None,
        "sprint_step": "none",
        "link_step": "none",
        "link_counts": {"total": 0, "done": 0},
        "attempt": {"n": 2, "plan_sha256": SHA_B},
        "event_id": "ev-abcdefghijklmnop",
        "dedupe_key": "ticket-create:" + DRAFT_ID,
        "reads_third_party": False,
        "tainted": False,
    },
    ("post-create", "unknown"): {
        "tool": "ticket-create",
        "hook": "post-create",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "result": "unknown",
        "site": "site-a",
        "project": "PROJ",
        "key": None,
        "sprint_step": "none",
        "link_step": "none",
        "link_counts": {"total": 0, "done": 0},
        "attempt": {"n": 2, "plan_sha256": SHA_B},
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
        "link_step": "none",
        "link_counts": {"total": 0, "done": 0},
        "attempt": None,
        "event_id": "ev-abcdefghijklmnop",
        "dedupe_key": None,
        "reads_third_party": False,
        "tainted": False,
    },
    ("post-create", "links-done"): {
        "tool": "ticket-create",
        "hook": "post-create",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "result": "created",
        "site": "site-a",
        "project": "DEMO",
        "key": "DEMO-4",
        "sprint_step": "none",
        "link_step": "done",
        "link_counts": {"total": 2, "done": 2},
        "attempt": {"n": 1, "plan_sha256": SHA_B},
        "event_id": "ev-abcdefghijklmnop",
        "dedupe_key": "ticket-create:" + DRAFT_ID,
        "reads_third_party": False,
        "tainted": False,
    },
    ("post-create", "links-partial"): {
        "tool": "ticket-create",
        "hook": "post-create",
        "object_type": "draft",
        "object_id": DRAFT_ID,
        "result": "partial",
        "site": "site-a",
        "project": "DEMO",
        "key": "DEMO-4",
        "sprint_step": "none",
        "link_step": "failed",
        "link_counts": {"total": 3, "done": 1},
        "attempt": {"n": 1, "plan_sha256": SHA_B},
        "event_id": "ev-abcdefghijklmnop",
        "dedupe_key": "ticket-create:" + DRAFT_ID,
        "reads_third_party": False,
        "tainted": False,
    },
}


@pytest.mark.parametrize(("hook", "case"), sorted(HOOKS))
def test_hook_payload_goldens(hook: str, case: str) -> None:
    common = {
        "tool",
        "hook",
        "object_type",
        "object_id",
        "event_id",
        "reads_third_party",
        "tainted",
    }
    fields = {k: v for k, v in HOOKS[(hook, case)].items() if k not in common}
    payload = hooks.build_payload(hook, DRAFT_ID, fields, event_id="ev-abcdefghijklmnop")
    golden.assert_golden("hooks", hook, case, payload)


# --- records: rendered by the real writers (issue #13) -----------------------------------------
# The cases are written in this order to one file each, so ``seq`` runs 1, 2, 3, ... as in the
# goldens; the golden is the record the writer put on disk, read back.

LINK_INPUTS = {
    "draft_id": "0123456789abcdef0123456789abcdef",
    "plan_sha256": "2" * 64,
    "override_escalation": None,
    "link": {"n": 1, "direction": "outward", "other": "DEMO-1", "type_sha256": "c" * 64},
}

AUDIT: dict[str, AuditEntry] = {
    "attempted-create": AuditEntry(
        phase="attempted",
        attempt_id="AAAAAAAAAAAAAAAAAAAAAA",
        actor="human:tester",
        decision_ids=(),
        action="create",
        target="site-a/PROJ",
        inputs={
            "draft_id": "0123456789abcdef0123456789abcdef",
            "dedupe_key": "ticket-create:0123456789abcdef0123456789abcdef",
            "plan_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "body_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "origin": "interactive",
            "overrides": ["title"],
            "override_count": 1,
            "override_escalation": None,
        },
        result={"outcome": "attempted"},
    ),
    "outcome-created": AuditEntry(
        phase="outcome",
        attempt_id="AAAAAAAAAAAAAAAAAAAAAA",
        actor="human:tester",
        decision_ids=("decision-1",),
        action="create",
        target="site-a/PROJ",
        inputs={"draft_id": "0123456789abcdef0123456789abcdef"},
        result={
            "key": "PROJ-12",
            "reused": False,
            "ticketctl_attempt_id": "tc-1",
            "outcome": "created",
            "code": None,
        },
    ),
    "outcome-draft": AuditEntry(
        phase="outcome",
        attempt_id=None,
        actor="auto:tester",
        decision_ids=(),
        action="draft",
        target="0123456789abcdef0123456789abcdef",
        inputs={
            "draft_id": "0123456789abcdef0123456789abcdef",
            "origin": "headless",
            "agent_id": "ag-abcdefgh",
        },
        result={"outcome": "ready"},
    ),
    "outcome-reused": AuditEntry(
        phase="outcome",
        attempt_id="BBBBBBBBBBBBBBBBBBBBBB",
        actor="human:tester",
        decision_ids=(),
        action="create",
        target="site-a/PROJ",
        inputs={"draft_id": "0123456789abcdef0123456789abcdef"},
        result={
            "key": "PROJ-12",
            "reused": True,
            "ticketctl_attempt_id": None,
            "outcome": "reused",
            "code": None,
        },
    ),
    "outcome-failed": AuditEntry(
        phase="outcome",
        attempt_id="CCCCCCCCCCCCCCCCCCCCCC",
        actor="human:tester",
        decision_ids=(),
        action="create",
        target="site-a/PROJ",
        inputs={"draft_id": "0123456789abcdef0123456789abcdef"},
        result={
            "key": None,
            "reused": False,
            "ticketctl_attempt_id": None,
            "outcome": "failed",
            "code": "not_sent",
        },
    ),
    "outcome-unknown": AuditEntry(
        phase="outcome",
        attempt_id="DDDDDDDDDDDDDDDDDDDDDD",
        actor="human:tester",
        decision_ids=(),
        action="create",
        target="site-a/PROJ",
        inputs={"draft_id": "0123456789abcdef0123456789abcdef"},
        result={
            "key": None,
            "reused": False,
            "ticketctl_attempt_id": "tc-2",
            "outcome": "unknown",
            "code": None,
        },
    ),
    "attempted-sprint-add": AuditEntry(
        phase="attempted",
        attempt_id="EEEEEEEEEEEEEEEEEEEEEE",
        actor="human:tester",
        decision_ids=("decision-1",),
        action="sprint_add",
        target="site-a/PROJ",
        inputs={"draft_id": "0123456789abcdef0123456789abcdef"},
        result={"outcome": "attempted"},
    ),
    "outcome-sprint-add": AuditEntry(
        phase="outcome",
        attempt_id="EEEEEEEEEEEEEEEEEEEEEE",
        actor="human:tester",
        decision_ids=("decision-1",),
        action="sprint_add",
        target="site-a/PROJ",
        inputs={"draft_id": "0123456789abcdef0123456789abcdef"},
        result={
            "key": "PROJ-12",
            "reused": False,
            "ticketctl_attempt_id": "tc-3",
            "outcome": "done",
            "code": None,
        },
    ),
    "outcome-accepted": AuditEntry(
        phase="outcome",
        attempt_id=None,
        actor="human:tester",
        decision_ids=(),
        action="draft",
        target="0123456789abcdef0123456789abcdef",
        inputs={"draft_id": "0123456789abcdef0123456789abcdef", "origin": "interactive"},
        result={"outcome": "accepted"},
    ),
    "outcome-abandoned": AuditEntry(
        phase="outcome",
        attempt_id=None,
        actor="auto:tester",
        decision_ids=(),
        action="draft",
        target="0123456789abcdef0123456789abcdef",
        inputs={"draft_id": "0123456789abcdef0123456789abcdef", "origin": "headless"},
        result={"outcome": "abandoned"},
    ),
    "attempted-link-add": AuditEntry(
        phase="attempted",
        attempt_id="FFFFFFFFFFFFFFFFFFFFFF",
        actor="human:tester",
        decision_ids=("decision-1",),
        action="link_add",
        target="site-a/DEMO",
        inputs=LINK_INPUTS,
        result={"outcome": "attempted"},
    ),
    "outcome-link-add-done": AuditEntry(
        phase="outcome",
        attempt_id="FFFFFFFFFFFFFFFFFFFFFF",
        actor="human:tester",
        decision_ids=("decision-1",),
        action="link_add",
        target="site-a/DEMO",
        inputs=LINK_INPUTS,
        result={
            "key": "DEMO-4",
            "reused": False,
            "ticketctl_attempt_id": "tc-4",
            "outcome": "done",
            "code": None,
        },
    ),
    "outcome-link-add-failed": AuditEntry(
        phase="outcome",
        attempt_id="FFFFFFFFFFFFFFFFFFFFFF",
        actor="human:tester",
        decision_ids=("decision-1",),
        action="link_add",
        target="site-a/DEMO",
        inputs=LINK_INPUTS,
        result={
            "key": "DEMO-4",
            "reused": False,
            "ticketctl_attempt_id": "tc-4",
            "outcome": "failed",
            "code": "link_invalid",
        },
    ),
    "outcome-link-add-unknown": AuditEntry(
        phase="outcome",
        attempt_id="FFFFFFFFFFFFFFFFFFFFFF",
        actor="human:tester",
        decision_ids=("decision-1",),
        action="link_add",
        target="site-a/DEMO",
        inputs=LINK_INPUTS,
        result={
            "key": "DEMO-4",
            "reused": False,
            "ticketctl_attempt_id": None,
            "outcome": "unknown",
            "code": None,
        },
    ),
}

LOG: dict[str, tuple[str, str, dict[str, Any]]] = {
    "command": (
        "command",
        "info",
        {
            "command": "draft",
            "exit_code": 0,
            "duration_ms": 1520,
            "draft_id": "0123456789abcdef0123456789abcdef",
            "artifact_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "counts": {"warnings": 1},
        },
    ),
    "hook-result": (
        "hook_result",
        "warn",
        {
            "hook": "pre-draft",
            "object_id": "0123456789abcdef0123456789abcdef",
            "exit_code": 11,
            "duration_ms": 30,
            "timed_out": False,
            "async": False,
            "vetoed": True,
            "decision_ids": ["decision-1"],
        },
    ),
    "session": (
        "session",
        "info",
        {
            "draft_id": "0123456789abcdef0123456789abcdef",
            "agent_id": "ag-abcdefgh",
            "phase": "session",
            "outcome": "done",
            "end_reason": "report_done",
        },
    ),
    "lower-call": (
        "lower_call",
        "debug",
        {
            "tool": "ticketctl",
            "call": "create",
            "exit_code": None,
            "duration_ms": 800,
            "draft_id": "0123456789abcdef0123456789abcdef",
        },
    ),
    "draft-state": (
        "draft_state",
        "info",
        {
            "draft_id": "0123456789abcdef0123456789abcdef",
            "from": None,
            "to": "drafting",
            "reason": "draft_started",
        },
    ),
    "lease": (
        "lease",
        "info",
        {"draft_id": "0123456789abcdef0123456789abcdef", "action": "taken_over"},
    ),
    "warning": (
        "warning",
        "warn",
        {
            "code": "sprint_add_failed",
            "draft_id": "0123456789abcdef0123456789abcdef",
            "key": "PROJ-12",
        },
    ),
}


def rendered_audit(state: Path) -> dict[str, dict[str, Any]]:
    writer = audit.open_audit(state, clock=lambda: FIXED_NOW)
    return {case: writer.append(entry) for case, entry in AUDIT.items()}


def rendered_log(state: Path) -> dict[str, dict[str, Any]]:
    writer = log.open_log(state, clock=lambda: FIXED_NOW)
    return {
        case: writer.append(event, level=level, **fields)
        for case, (event, level, fields) in LOG.items()
    }


@pytest.mark.parametrize("case", sorted(AUDIT))
def test_audit_record_goldens(case: str, tmp_path: Path) -> None:
    golden.assert_golden("records", "audit", case, rendered_audit(tmp_path)[case])


@pytest.mark.parametrize("case", sorted(LOG))
def test_log_record_goldens(case: str, tmp_path: Path) -> None:
    golden.assert_golden("records", "log", case, rendered_log(tmp_path)[case])


def test_the_goldens_are_what_the_file_holds(tmp_path: Path) -> None:
    """The record a writer returns is exactly the line on disk."""
    rendered_audit(tmp_path)
    on_disk = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    (tmp_path / "again").mkdir()
    assert on_disk == list(rendered_audit(tmp_path / "again").values())


# --- the contract the goldens carry -----------------------------------------------------------


# rendered by tests/test_create_sprint.py (the sprint step and the sprint-only run)
SPRINT_GOLDENS = ("write-created-sprint", "write-sprint-partial", "sprint-only-done")
# rendered by tests/test_create_links.py (the link step and the link-only run)
LINK_GOLDENS = ("dry-run-links", "write-created-links", "write-links-partial", "links-only-done")


def expected_goldens() -> set[str]:
    """The golden files the case tables above render, relative to ``tests/golden``."""
    return (
        {f"cli/error/{case}.json" for case in (*ERRORS, *ARGV_CASES)}
        | {f"cli/validate/{case}.json" for case in VALIDATE}
        | {f"cli/draft/{case}.json" for case in DRAFT_CASES}
        | {f"cli/create/{case}.json" for case in CREATE}
        | {f"cli/create/{case}.json" for case in ("write-created", "write-outcome-unknown")}
        | {"cli/create/accept-recorded.json"}
        | {f"hooks/{hook}/{case}.json" for hook, case in HOOKS}
        | {"cli/export/audit.json", "cli/export/log.json"}
        | {f"cli/create/{case}.json" for case in SPRINT_GOLDENS}
        | {f"cli/create/{case}.json" for case in LINK_GOLDENS}
        | {f"cli/{c}/{case}.json" for c, cases in GOLDEN_CASES.items() for case in cases}
        | {f"records/audit/{case}.json" for case in AUDIT}
        | {f"records/log/{case}.json" for case in LOG}
    )


def test_every_golden_file_is_rendered_by_a_case_and_every_case_has_a_file() -> None:
    """Static, so it holds under ``-k``: a renamed or removed case leaves no orphan golden."""
    assert golden.case_drift(expected_goldens()) == []


def test_the_repository_tree_is_consistent() -> None:
    assert golden.check_tree() == []


def test_every_golden_file_validates_against_its_schema() -> None:
    for path in golden.golden_files():
        rel = golden.schema_for(path)
        golden.validator(rel).validate(json.loads(path.read_text(encoding="utf-8")))


def test_every_hook_golden_is_public_and_carries_no_model_text() -> None:
    files = [p for p in golden.golden_files() if p.relative_to(golden.GOLDEN).parts[0] == "hooks"]
    assert {p.parent.name for p in files} == {
        "pre-draft",
        "pre-create",
        "post-draft",
        "post-create",
    }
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
