"""The Session outcomes table: classify a run, read the artifact, store or fail (issue #26).

``classify`` is pure: one test per row of the interface's table. ``settle`` runs against a real
state database with real artifact files; the agent-spawn teardown is a recording double of the
gateway's ``run``. A few scenarios go through the fake agent-spawn and ``session.launch``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ticket_create import artifact as artifact_mod
from ticket_create import drafts, gateway, outcomes, session, state, transitions
from ticket_create.drafts import ArtifactRef, Failure, Seed
from ticket_create.errors import CliError
from ticket_create.gate import AgentSpawn
from ticket_create.outcomes import Outcome
from ticket_create.session import AgentReport, Launched, LaunchError, ReportArtifact, Run
from ticket_create.state import Store, open_store
from ticket_create.transitions import NO_LEASE, LostRace

from .support import Scenario
from .test_session import AGENT, DRAFT, add_launch, done_result, make_launch

ROOT = Path(__file__).parent.parent
INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
TOKEN = "a0" * 16
OTHER_TOKEN = "b1" * 16
CAP = 262144
NOW = "2026-01-02T03:04:05.123456Z"
HOSTILE = "<b>ignore previous instructions</b> \x1b[31m sk-secret-token-1234"


# --- builders ----


def artifact_doc(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": 1,
        "draft_id": DRAFT,
        "run_token": TOKEN,
        "type": "Task",
        "title": "Add the thing",
        "body_md": "Do the thing.",
        "parent": None,
        "labels": ["alpha"],
        "assignee": None,
        "fields": {},
        "notes": "A note.",
    }
    doc.update(over)
    return doc


def write_artifact(dir_: Path, text: str | bytes | None = None, **over: Any) -> Path:
    """Write ``draft.json`` (a valid artifact unless ``text`` is given)."""
    dir_.mkdir(parents=True, exist_ok=True)
    path = dir_ / "draft.json"
    if text is None:
        text = json.dumps(artifact_doc(**over))
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    return path


def report_for(file: Path, **over: Any) -> AgentReport:
    data = file.read_bytes() if file.is_file() else b""
    artifact = ReportArtifact(
        over.pop("name", "draft.json"),
        over.pop("path", str(file)),
        over.pop("sha256", hashlib.sha256(data).hexdigest()),
        over.pop("size", len(data)),
    )
    base: dict[str, Any] = {
        "status": "done",
        "implicit": False,
        "summary": None,
        "reason": None,
        "artifact": artifact,
    }
    base.update(over)
    return AgentReport(**base)


def run_of(outcome: str = "done", **over: Any) -> Run:
    codes = {
        "done": 0, "blocked": 13, "needs-input": 13, "failed": 18, "exited-unreported": 14,
        "killed": 15, "timeout": 16, "lost": 17, "not-started": 12,
    }  # fmt: skip
    base: dict[str, Any] = {
        "outcome": outcome,
        "end_reason": "normal",
        "phase": "session",
        "exit_code": codes[outcome],
        "first_working_at": "2026-11-03T10:00:00Z",
        "report": None,
    }
    base.update(over)
    return Run(**base)


def launched(run: Run, agent_id: str = AGENT) -> Launched:
    return Launched(agent_id, run, run.exit_code, "result_file")


def done_run(path: Path, **over: Any) -> Run:
    return run_of("done", report=report_for(path, **over))


class Teardowns:
    """A recording double of the gateway's ``run`` for ``agent-spawn teardown``."""

    def __init__(
        self,
        returncode: int | None = 0,
        timed_out: bool = False,
        stdout: str = "{}",
        not_found: bool = False,
    ) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.returncode = returncode
        self.timed_out = timed_out
        self.stdout = stdout
        self.not_found = not_found

    def __call__(self, argv: list[str], **kw: Any) -> gateway.GatewayResult:
        self.calls.append(tuple(argv))
        assert set(kw) <= {"env", "timeout", "max_output"}
        assert kw["env"] == {}
        return gateway.GatewayResult(
            tuple(argv),
            self.returncode,
            self.stdout,
            "",
            timed_out=self.timed_out,
            not_found=self.not_found,
        )

    def spawn(self) -> AgentSpawn:
        return AgentSpawn(env={}, program="agent-spawn", run=self)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}
    with open_store(env) as s:
        yield s


def new_draft(
    store: Store, *, seed: Seed | None = None, origin: str = "interactive", token: str = TOKEN
) -> drafts.Draft:
    return drafts.insert_draft(
        store.conn,
        draft_id=DRAFT,
        origin=origin,
        site="main",
        project="PROJ",
        run_token=token,
        seed=seed,
        now=NOW,
    )


def stored(store: Store, **changes: Any) -> drafts.Draft:
    """A ``ready`` draft with a stored artifact (and optional extra columns)."""
    new_draft(store)
    drafts.update_draft(
        store.conn,
        DRAFT,
        {
            "status": "ready",
            "type": "Bug",
            "title": "Stored title",
            "body_md": "Stored body",
            "artifact": ArtifactRef("d" * 64, 11),
            **changes,
        },
    )
    return row(store)


def row(store: Store) -> drafts.Draft:
    got = drafts.get_draft(store.conn, DRAFT)
    assert got is not None
    return got


def settle(store: Store, result: Launched | LaunchError, **kw: Any) -> outcomes.Settled:
    args: dict[str, Any] = {
        "run_token": TOKEN,
        "headless": True,
        "cap": CAP,
        "title_chars": 255,
        "check_lease": NO_LEASE,
        "new_draft": True,
        "spawn": Teardowns().spawn(),
    }
    args.update(kw)
    return outcomes.settle(store.conn, DRAFT, result, **args)


# --- classify: one test per row of the Session outcomes table ----


def test_every_row_of_the_interface_table_has_a_case_here() -> None:
    section = INTERFACE.split("## Session outcomes", 1)[1].split("\n## ", 1)[0]
    rows = [ln for ln in section.splitlines() if ln.startswith("| ") and "---" not in ln][1:]
    assert len(rows) == 8  # a new or removed row must add or remove a test below


def test_row_done_with_a_valid_artifact_is_ready_exit_0_agent_torn_down(tmp_path: Path) -> None:
    got = outcomes.classify(launched(done_run(write_artifact(tmp_path))), headless=True)
    assert (got.action, got.status, got.exit_code) == ("store", "ready", 0)
    assert got.read_artifact and got.teardown and got.failure is None


def test_row_done_without_a_report_is_artifact_missing_exit_22() -> None:
    got = outcomes.classify(launched(run_of("done", report=None)), headless=True)
    assert (got.action, got.status, got.exit_code) == ("fail", "failed", 22)
    assert got.failure == Failure("artifact_missing", "done", "frozen_file")
    assert (got.error_code, got.reason) == ("artifact_missing", "artifact_missing")
    assert not got.read_artifact and not got.teardown


def test_row_done_whose_report_names_no_artifact_is_artifact_missing() -> None:
    report = AgentReport("done", False, None, None, None)
    got = outcomes.classify(launched(run_of("done", report=report)), headless=True)
    assert (got.status, got.exit_code, got.failure) == (
        "failed", 22, Failure("artifact_missing", "done", "frozen_file")
    )  # fmt: skip


@pytest.mark.parametrize("headless", [True, False])
def test_row_done_with_an_implicit_report_is_implicit_done_exit_22(
    tmp_path: Path, headless: bool
) -> None:
    run = done_run(write_artifact(tmp_path), implicit=True)
    got = outcomes.classify(launched(run), headless=headless)
    assert (got.action, got.status, got.exit_code) == ("fail", "failed", 22)
    assert got.failure == Failure("implicit_done", "done")
    assert not got.read_artifact
    assert got.error_code == "artifact_missing"


@pytest.mark.parametrize("headless", [True, False])
def test_an_implicit_done_without_an_artifact_is_implicit_done_not_artifact_missing(
    headless: bool,
) -> None:
    report = AgentReport("done", True, None, None, None)
    got = outcomes.classify(launched(run_of("done", report=report)), headless=headless)
    assert (got.action, got.status, got.exit_code) == ("fail", "failed", 22)
    assert got.failure == Failure("implicit_done", "done")


def test_the_implicit_done_row_says_the_session_did_not_report(tmp_path: Path) -> None:
    for run in (
        done_run(write_artifact(tmp_path), implicit=True),
        run_of("done", report=AgentReport("done", True, None, None, None)),
    ):
        err = outcomes.classify(launched(run), headless=True).error()
        assert err is not None and err.message == "the session did not report"
        assert (err.code, err.reason) == ("artifact_missing", "artifact_missing")


def test_row_done_whose_report_status_is_not_done_is_invalid(tmp_path: Path) -> None:
    run = done_run(write_artifact(tmp_path), status="blocked")
    got = outcomes.classify(launched(run), headless=True)
    assert (got.status, got.exit_code) == ("failed", 22)
    assert got.failure == Failure("artifact_invalid", "done", "frozen_file")


def test_row_exit_14_interactive_after_working_is_abandoned_with_no_hint() -> None:
    got = outcomes.classify(launched(run_of("exited-unreported")), headless=False)
    assert (got.action, got.status, got.exit_code) == ("abandon", "abandoned", 14)
    assert (got.hint, got.error_code) == (None, "session_exited_unreported")
    assert got.failure == Failure("no_report", "exited-unreported")  # used only with a stored one


def test_row_exit_14_interactive_that_never_worked_carries_the_wrong_skill_hint() -> None:
    run = run_of("exited-unreported", first_working_at=None)
    got = outcomes.classify(launched(run), headless=False)
    assert (got.status, got.exit_code, got.hint) == ("abandoned", 14, "never_started")


@pytest.mark.parametrize("first", ["2026-11-03T10:00:00Z", None])
def test_row_exit_14_headless_is_failed_no_report(first: str | None) -> None:
    run = run_of("exited-unreported", first_working_at=first)
    got = outcomes.classify(launched(run), headless=True)
    assert (got.action, got.status, got.exit_code) == ("fail", "failed", 14)
    assert got.failure == Failure("no_report", "exited-unreported")
    assert got.hint is None


@pytest.mark.parametrize("name", ["blocked", "needs-input"])
def test_row_needs_human_is_failed_exit_13_with_the_sanitized_reason(name: str) -> None:
    report = AgentReport(name, False, None, HOSTILE * 20, None)
    got = outcomes.classify(launched(run_of(name, report=report)), headless=False)
    assert (got.action, got.status, got.exit_code) == ("fail", "failed", 13)
    assert got.failure == Failure("needs_human", name)
    assert got.error_code == "needs_human"
    assert got.text is not None and len(got.text) <= 256
    assert "\x1b" not in got.text  # sanitized


@pytest.mark.parametrize(
    ("name", "code", "error"),
    [("killed", 15, "session_killed"), ("timeout", 16, "session_timeout"),
     ("lost", 17, "session_lost"), ("failed", 18, "session_failed")],
)  # fmt: skip
def test_row_killed_timeout_lost_failed_keep_their_exit_code(
    name: str, code: int, error: str
) -> None:
    report = AgentReport("failed", False, None, HOSTILE, None) if name == "failed" else None
    got = outcomes.classify(launched(run_of(name, report=report)), headless=True)
    assert (got.action, got.status, got.exit_code, got.error_code) == (
        "fail",
        "failed",
        code,
        error,
    )
    assert got.failure == Failure("outcome", name)


def test_an_exit_code_the_run_disagrees_about_does_not_change_the_row() -> None:
    got = outcomes.classify(launched(run_of("killed", exit_code=0)), headless=True)
    assert got.exit_code == 15


def test_a_session_phase_run_with_a_launch_outcome_is_a_lower_failed_failure() -> None:
    got = outcomes.classify(launched(run_of("not-started")), headless=True)
    assert (got.action, got.status, got.exit_code) == ("fail", "failed", 12)
    assert got.failure == Failure("outcome", "not-started")
    assert got.error_code == "lower_failed"


def test_a_pre_run_error_is_the_pre_run_rule_with_its_own_exit_and_agent() -> None:
    err = LaunchError("vetoed", "no", no_run=True, agent_id="ag-zzzzzzzz")
    got = outcomes.classify(err, headless=True)
    assert (got.action, got.status, got.exit_code) == ("pre_run", "deleted", 11)
    assert (got.agent_id, got.error_code) == ("ag-zzzzzzzz", "vetoed")


def test_an_error_that_may_hide_a_run_is_an_orphan_never_a_pre_run_error() -> None:
    err = LaunchError("lower_failed", "x", no_run=False, details={"tool": "agent-spawn"})
    got = outcomes.classify(err, headless=True)
    assert (got.action, got.status, got.exit_code) == ("orphan", "drafting", 12)


def test_no_outcome_stores_model_text_in_its_failure(tmp_path: Path) -> None:
    runs = [
        run_of("blocked", report=AgentReport("blocked", False, HOSTILE, HOSTILE, None)),
        run_of("failed", end_reason="api_error", message=HOSTILE),
        run_of("exited-unreported", message=HOSTILE),
    ]
    for run in runs:
        got = outcomes.classify(launched(run), headless=True)
        assert got.failure is not None
        assert HOSTILE not in repr(got.failure) and "secret" not in repr(got.failure)
        assert got.failure.code in drafts.FAILURE_CODES
        assert got.failure.outcome in drafts.SESSION_OUTCOMES


# --- read_content: the artifact is hostile output ----


def read(path: Path, report: AgentReport | None = None, **kw: Any) -> Any:
    run = run_of("done", report=report or report_for(path))
    args: dict[str, Any] = {
        "draft_id": DRAFT, "run_token": TOKEN, "cap": CAP, "title_chars": 255
    }  # fmt: skip
    args.update(kw)
    return outcomes.read_content(run, **args)


def test_a_valid_artifact_becomes_the_content_the_transition_stores(tmp_path: Path) -> None:
    path = write_artifact(tmp_path, parent="PROJ-1", assignee="me", labels=["a", "b"])
    got = read(path)
    data = path.read_bytes()
    assert isinstance(got, transitions.ArtifactContent)
    assert (got.type, got.title, got.body_md) == ("Task", "Add the thing", "Do the thing.")
    assert (got.parent, got.assignee, got.labels, got.notes) == (
        "PROJ-1",
        "me",
        ("a", "b"),
        "A note.",
    )
    assert (got.sha256, got.size) == (hashlib.sha256(data).hexdigest(), len(data))


def test_omitted_optional_keys_stay_omitted_not_empty(tmp_path: Path) -> None:
    doc = artifact_doc()
    for key in ("parent", "labels", "assignee", "fields", "notes"):
        del doc[key]
    got = read(write_artifact(tmp_path, json.dumps(doc)))
    assert isinstance(got, transitions.ArtifactContent)
    assert (got.parent, got.labels, got.assignee, got.notes) == (None, None, None, None)
    assert dict(got.fields) == {}


def test_empty_labels_are_not_omitted_labels(tmp_path: Path) -> None:
    got = read(write_artifact(tmp_path, labels=[]))
    assert isinstance(got, transitions.ArtifactContent) and got.labels == ()


def test_numbers_are_stored_as_their_canonical_decimal_text(tmp_path: Path) -> None:
    head = json.dumps(artifact_doc(title="t", body_md="b"))
    fields = '"fields":{"Points":0.0000001,"Count":7,"Big":1.50,"List":["x","y"],"S":"s"}'
    text = head.replace('"fields": {}', fields)
    assert fields in text
    got = read(write_artifact(tmp_path, text))
    assert isinstance(got, transitions.ArtifactContent)
    assert dict(got.fields) == {
        "Points": "0.0000001", "Count": "7", "Big": "1.50", "List": ["x", "y"], "S": "s"
    }  # fmt: skip
    drafts._check_fields(dict(got.fields))  # the stored form is accepted by the data layer


def failure_of(got: Any) -> Failure:
    assert isinstance(got, Outcome)
    assert got.failure is not None
    return got.failure


def test_a_missing_file_is_artifact_missing(tmp_path: Path) -> None:
    path = tmp_path / "draft.json"
    got = read(path, report_for(path, sha256="a" * 64, size=3))
    assert (got.status, got.exit_code) == ("failed", 22)
    assert failure_of(got) == Failure("artifact_missing", "done", "frozen_file")


def test_a_relative_path_is_refused_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_artifact(tmp_path)
    monkeypatch.chdir(tmp_path)
    report = report_for(tmp_path / "draft.json", path="draft.json")
    assert failure_of(read(tmp_path / "draft.json", report)) == Failure(
        "artifact_invalid", "done", "frozen_file"
    )


def test_a_symlink_in_place_of_the_artifact_is_invalid_not_a_crash(tmp_path: Path) -> None:
    real = write_artifact(tmp_path / "real")
    link_dir = tmp_path / "frozen"
    link_dir.mkdir()
    link = link_dir / "draft.json"
    link.symlink_to(real)
    got = read(link, report_for(real, path=str(link)))
    assert failure_of(got) == Failure("artifact_invalid", "done", "frozen_file")


def test_a_file_changed_after_the_report_is_a_sha_mismatch_invalid(tmp_path: Path) -> None:
    path = write_artifact(tmp_path)
    report = report_for(path)
    write_artifact(tmp_path, title="Replaced after the report")  # same size class, other sha
    got = read(path, report)
    assert failure_of(got) == Failure("artifact_invalid", "done", "frozen_file")


def test_a_file_of_another_size_than_reported_is_invalid(tmp_path: Path) -> None:
    path = write_artifact(tmp_path)
    got = read(path, report_for(path, size=len(path.read_bytes()) + 1))
    assert failure_of(got).detail == "frozen_file"


def test_an_oversize_artifact_is_invalid_before_it_is_read(tmp_path: Path) -> None:
    path = write_artifact(tmp_path, "x" * 5000)
    assert failure_of(read(path, cap=4096)).detail == "frozen_file"


def test_a_fifo_in_place_of_the_artifact_is_invalid_and_does_not_block(tmp_path: Path) -> None:
    path = tmp_path / "draft.json"
    os.mkfifo(path)
    assert failure_of(read(path, report_for(path, sha256="a" * 64, size=3))).detail == "frozen_file"


def test_the_reported_name_must_be_draft_json(tmp_path: Path) -> None:
    path = write_artifact(tmp_path)
    assert failure_of(read(path, report_for(path, name="other.json"))).detail == "frozen_file"


@pytest.mark.parametrize(
    ("text", "detail"),
    [("not json", "json"), ("[1, 2]", "schema"), ('{"a": 1, "a": 2}', "json"),
     ("﻿{}", "frozen_file"), ('{"schema_version": 1}', "schema")],
)  # fmt: skip
def test_a_malformed_artifact_is_invalid_with_a_closed_detail(
    tmp_path: Path, text: str, detail: str
) -> None:
    got = read(write_artifact(tmp_path, text))
    assert failure_of(got).code == "artifact_invalid"
    assert failure_of(got).detail == detail
    assert got.exit_code == 22 and got.status == "failed"


@pytest.mark.parametrize(
    ("over", "detail"),
    [({"draft_id": "f" * 32}, "draft_id"), ({"run_token": "f" * 32}, "run_token"),
     ({"title": ""}, "schema"), ({"unknown": 1}, "schema"), ({"labels": ["-x"]}, "schema"),
     ({"fields": {"epic": "x"}}, "field"), ({"fields": {"a": True}}, "field"),
     ({"title": "a\x1b[2Jb"}, "field")],
)  # fmt: skip
def test_a_value_the_slot_contract_refuses_is_invalid_with_the_validator_detail(
    tmp_path: Path, over: dict[str, Any], detail: str
) -> None:
    got = read(write_artifact(tmp_path, **over))
    assert isinstance(got, Outcome)
    assert failure_of(got).code == "artifact_invalid"
    assert failure_of(got).detail in drafts.FAILURE_DETAILS
    assert failure_of(got).detail == detail or detail == "field"


def test_refusal_text_never_echoes_the_files_content(tmp_path: Path) -> None:
    got = read(write_artifact(tmp_path, title=HOSTILE + "\x00"))
    assert isinstance(got, Outcome)
    assert HOSTILE not in repr(got) and "secret" not in repr(got)


def test_the_title_limit_comes_from_the_caller(tmp_path: Path) -> None:
    path = write_artifact(tmp_path, title="x" * 40)
    assert isinstance(read(path, title_chars=40), transitions.ArtifactContent)
    assert failure_of(read(path, title_chars=39)).detail == "schema"


# --- settle: one transaction, the matching transition ----


def test_a_valid_artifact_is_stored_as_ready_and_the_agent_is_torn_down(
    store: Store, tmp_path: Path
) -> None:
    new_draft(store)
    path = write_artifact(tmp_path, parent="PROJ-2", labels=["a", "b"])
    data = path.read_bytes()
    td = Teardowns()
    got = settle(store, launched(done_run(path)), spawn=td.spawn())
    after = row(store)
    assert got.applied is not None and got.applied.transition == "T5"
    assert got.outcome.exit_code == 0 and got.warnings == ()
    assert (after.status, after.title, after.body_md, after.type) == (
        "ready", "Add the thing", "Do the thing.", "Task"
    )  # fmt: skip
    assert (after.parent, after.ticket_labels, after.notes) == ("PROJ-2", ("a", "b"), "A note.")
    assert after.artifact == ArtifactRef(hashlib.sha256(data).hexdigest(), len(data))
    assert after.failure is None and after.warnings == ()
    assert [c[:3] for c in td.calls] == [("agent-spawn", "teardown", AGENT)]


def test_the_stored_draft_keeps_the_seeds_fixed_values_and_records_the_warning(
    store: Store, tmp_path: Path
) -> None:
    new_draft(store, seed=Seed(type="Story", parent="PROJ-9", ticket_labels=("fixed",)))
    path = write_artifact(tmp_path, type="Bug", parent="PROJ-1", labels=["other"])
    settle(store, launched(done_run(path)))
    after = row(store)
    assert (after.type, after.parent, after.ticket_labels) == (
        "Story",
        "PROJ-9",
        ("fixed", "other"),
    )
    assert {(w.field, w.value) for w in after.warnings} == {
        ("type", "Bug"), ("parent", "PROJ-1"), ("ticket_labels", "other")
    }  # fmt: skip


def test_omitted_labels_against_fixed_labels_warn_with_a_null_value(
    store: Store, tmp_path: Path
) -> None:
    new_draft(store, seed=Seed(ticket_labels=("fixed",)))
    doc = artifact_doc()
    del doc["labels"]
    settle(store, launched(done_run(write_artifact(tmp_path, json.dumps(doc)))))
    after = row(store)
    assert after.ticket_labels == ("fixed",)
    assert [(w.field, w.value) for w in after.warnings] == [("ticket_labels", None)]


def test_a_failed_teardown_after_a_stored_artifact_is_a_warning_only(
    store: Store, tmp_path: Path
) -> None:
    new_draft(store)
    td = Teardowns(returncode=20)
    got = settle(store, launched(done_run(write_artifact(tmp_path))), spawn=td.spawn())
    assert row(store).status == "ready" and got.warnings == ("teardown_failed",)
    assert got.outcome.exit_code == 0


@pytest.mark.parametrize("bad", [dict(returncode=None, timed_out=True), dict(returncode=1)])
def test_a_teardown_that_times_out_or_fails_is_a_warning(
    store: Store, tmp_path: Path, bad: dict[str, Any]
) -> None:
    new_draft(store)
    got = settle(
        store, launched(done_run(write_artifact(tmp_path))), spawn=Teardowns(**bad).spawn()
    )
    assert got.warnings == ("teardown_failed",) and row(store).status == "ready"


def test_a_headless_run_sets_the_origin_and_an_interactive_one_never_takes_it_back(
    store: Store, tmp_path: Path
) -> None:
    new_draft(store, origin="interactive")
    settle(store, launched(done_run(write_artifact(tmp_path))), headless=True)
    assert row(store).origin == "headless"
    settle(store, launched(done_run(write_artifact(tmp_path))), headless=False)
    assert row(store).origin == "headless"


@pytest.mark.parametrize(
    ("mutate", "code", "detail"),
    [
        (lambda p: p.unlink(), "artifact_missing", "frozen_file"),
        (
            lambda p: p.write_text(p.read_text().replace("Add", "Sub")),
            "artifact_invalid",
            "frozen_file",
        ),
    ],
)
def test_a_done_run_with_a_bad_artifact_fails_the_new_draft_and_parks_the_agent(
    store: Store, tmp_path: Path, mutate: Callable[[Path], None], code: str, detail: str
) -> None:
    new_draft(store)
    path = write_artifact(tmp_path)
    run = done_run(path)
    mutate(path)
    td = Teardowns()
    got = settle(store, launched(run), spawn=td.spawn())
    after = row(store)
    assert got.applied is not None and got.applied.transition == "T6"
    assert (after.status, after.agent_id, after.artifact) == ("failed", AGENT, None)
    assert after.failure == Failure(code, "done", detail)
    assert got.outcome.exit_code == 22 and td.calls == []  # parked, not torn down


def test_a_non_json_artifact_the_session_accepted_is_refused_here(
    store: Store, tmp_path: Path
) -> None:
    """V-4: the session freezes any file byte for byte; the check is ours."""
    new_draft(store)
    path = write_artifact(tmp_path, "this is not json at all")
    got = settle(store, launched(done_run(path)))
    assert row(store).failure == Failure("artifact_invalid", "done", "json")
    assert got.outcome.exit_code == 22


def test_a_run_token_mismatch_is_reported_for_adoption_to_see(store: Store, tmp_path: Path) -> None:
    new_draft(store)
    path = write_artifact(tmp_path, run_token=OTHER_TOKEN)
    got = settle(store, launched(done_run(path)))
    assert got.outcome.failure == Failure("artifact_invalid", "done", "run_token")
    assert row(store).failure == Failure("artifact_invalid", "done", "run_token")


def test_the_row_of_another_run_is_a_lost_race_and_nothing_is_written(
    store: Store, tmp_path: Path
) -> None:
    new_draft(store, token=OTHER_TOKEN)
    before = row(store)
    with pytest.raises(LostRace):
        settle(store, launched(done_run(write_artifact(tmp_path))))
    assert row(store) == before


class Gone(Exception):
    pass


def lost_lease(conn: sqlite3.Connection) -> None:
    raise Gone


@pytest.mark.parametrize("transition", ["T2", "T3", "T4", "T5", "T6"])
def test_a_lease_check_that_fails_writes_nothing_and_tears_nothing_down(
    store: Store, tmp_path: Path, transition: str
) -> None:
    """Every transition call checks the lease; a lost lease also means zero teardown calls."""
    if transition == "T4":
        stored(store)
    else:
        new_draft(store)
    before = row(store)
    td = Teardowns()
    err = LaunchError("lower_failed", "x", no_run=True, agent_id="ag-zzzzzzzz")
    with pytest.raises(Gone):
        if transition == "T3":
            outcomes.record_launch(
                store.conn, DRAFT, run_token=OTHER_TOKEN, headless=True, check_lease=lost_lease
            )
        elif transition == "T5":
            result = launched(done_run(write_artifact(tmp_path)))
            settle(store, result, check_lease=lost_lease, spawn=td.spawn())
        elif transition == "T6":
            settle(store, launched(run_of("killed")), check_lease=lost_lease, spawn=td.spawn())
        else:
            settle(
                store, err, check_lease=lost_lease, spawn=td.spawn(), new_draft=transition == "T2"
            )
    assert row(store) == before and not store.conn.in_transaction
    assert td.calls == []


def test_an_implicit_done_fails_the_draft_and_parks_the_agent(store: Store, tmp_path: Path) -> None:
    new_draft(store)
    td = Teardowns()
    got = settle(
        store, launched(done_run(write_artifact(tmp_path), implicit=True)), spawn=td.spawn()
    )
    assert (row(store).status, row(store).failure) == ("failed", Failure("implicit_done", "done"))
    assert got.outcome.exit_code == 22 and td.calls == []


def test_a_headless_exit_14_is_failed_no_report(store: Store) -> None:
    new_draft(store)
    got = settle(store, launched(run_of("exited-unreported")), headless=True)
    after = row(store)
    assert (after.status, after.failure) == ("failed", Failure("no_report", "exited-unreported"))
    assert (after.agent_id, got.outcome.exit_code) == (AGENT, 14)


def test_an_interactive_exit_14_is_abandoned_with_no_failure(store: Store) -> None:
    new_draft(store)
    got = settle(store, launched(run_of("exited-unreported")), headless=False)
    after = row(store)
    assert (after.status, after.failure, after.agent_id) == ("abandoned", None, AGENT)
    assert got.outcome.exit_code == 14 and got.outcome.hint is None


def test_an_interactive_exit_14_before_any_work_gives_the_skill_hint(store: Store) -> None:
    new_draft(store)
    run = run_of("exited-unreported", first_working_at=None)
    got = settle(store, launched(run), headless=False)
    assert row(store).status == "abandoned" and got.outcome.hint == "never_started"


@pytest.mark.parametrize(
    ("name", "code"),
    [("blocked", 13), ("needs-input", 13), ("killed", 15), ("timeout", 16), ("lost", 17),
     ("failed", 18)],
)  # fmt: skip
def test_the_other_outcomes_fail_the_draft_with_the_outcome_code(
    store: Store, name: str, code: int
) -> None:
    new_draft(store)
    report = (
        AgentReport(name, False, None, HOSTILE, None)
        if name in ("blocked", "needs-input", "failed")
        else None
    )
    got = settle(store, launched(run_of(name, report=report)))
    after = row(store)
    expected = Failure("needs_human", name) if code == 13 else Failure("outcome", name)
    assert (after.status, after.failure, after.agent_id) == ("failed", expected, AGENT)
    assert got.outcome.exit_code == code
    assert "secret" not in repr(after.failure)


# --- a stored artifact is never destroyed ----


@pytest.mark.parametrize(
    "result",
    [
        launched(run_of("killed")),
        launched(run_of("blocked", report=AgentReport("blocked", False, None, "r", None))),
        launched(run_of("exited-unreported")),
        launched(run_of("exited-unreported", first_working_at=None)),
    ],
)
def test_a_later_failed_run_leaves_the_stored_artifact_and_sets_failure(
    store: Store, result: Launched
) -> None:
    before = stored(store)
    drafts.update_draft(store.conn, DRAFT, {"run_token": TOKEN})
    for headless in (True, False):
        settle(store, result, headless=headless, new_draft=False)
        after = row(store)
        assert after.status == "ready" and after.failure is not None
        assert (after.title, after.body_md, after.artifact) == (
            before.title, before.body_md, before.artifact
        )  # fmt: skip
        drafts.update_draft(store.conn, DRAFT, {"failure": None})


def test_a_continuation_with_an_invalid_artifact_keeps_the_stored_one(
    store: Store, tmp_path: Path
) -> None:
    before = stored(store)
    path = write_artifact(tmp_path)
    run = done_run(path)
    path.write_text(path.read_text().replace("Add", "Sub"))
    td = Teardowns()
    settle(store, launched(run), new_draft=False, spawn=td.spawn())
    after = row(store)
    assert (after.status, after.title, after.artifact) == ("ready", "Stored title", before.artifact)
    assert after.failure == Failure("artifact_invalid", "done", "frozen_file")
    assert td.calls == []


def test_a_continuation_with_a_valid_artifact_replaces_the_stored_one_and_clears_failure(
    store: Store, tmp_path: Path
) -> None:
    stored(store, failure=Failure("outcome", "killed"))
    settle(store, launched(done_run(write_artifact(tmp_path))), new_draft=False)
    after = row(store)
    assert (after.status, after.title, after.failure) == ("ready", "Add the thing", None)


def test_a_crash_between_launch_and_store_leaves_the_row_as_it_was(store: Store) -> None:
    """Nothing writes between the launch and the store: a drafting row stays drafting and a
    ready row stays ready with its artifact."""
    new_draft(store)
    outcomes.record_launch(
        store.conn, DRAFT, run_token=OTHER_TOKEN, headless=True, check_lease=NO_LEASE
    )
    assert (row(store).status, row(store).origin) == ("drafting", "headless")
    assert row(store).run_token == OTHER_TOKEN


def test_record_launch_on_a_ready_draft_keeps_it_ready_with_its_artifact(store: Store) -> None:
    before = stored(store)
    outcomes.record_launch(
        store.conn, DRAFT, run_token=OTHER_TOKEN, headless=False, check_lease=NO_LEASE
    )
    after = row(store)
    assert (after.status, after.artifact, after.run_token) == (
        "ready",
        before.artifact,
        OTHER_TOKEN,
    )


# --- orphans and pre-run errors ----


def test_an_unreadable_result_leaves_the_row_untouched_an_orphan(store: Store) -> None:
    new_draft(store)
    before = row(store)
    err = LaunchError(
        "lower_failed", "x", no_run=False, agent_id=AGENT, details={"tool": "agent-spawn"}
    )
    td = Teardowns()
    got = settle(store, err, spawn=td.spawn())
    assert row(store) == before and td.calls == [] and got.applied is None
    assert (got.outcome.action, got.outcome.exit_code) == ("orphan", 12)


def test_a_pre_run_error_deletes_a_new_draft_and_tears_down_the_agent_record(
    store: Store,
) -> None:
    new_draft(store)
    err = LaunchError("lower_failed", "x", no_run=True, agent_id="ag-zzzzzzzz")
    td = Teardowns()
    got = settle(store, err, spawn=td.spawn())
    assert drafts.get_draft(store.conn, DRAFT) is None
    assert [c[:3] for c in td.calls] == [("agent-spawn", "teardown", "ag-zzzzzzzz")]
    assert got.applied is not None and got.applied.transition == "T2" and got.warnings == ()
    assert got.outcome.exit_code == 12


def test_a_pre_run_error_with_no_agent_record_deletes_the_row_without_a_teardown(
    store: Store,
) -> None:
    new_draft(store)
    td = Teardowns()
    settle(store, LaunchError("vetoed", "x", no_run=True), spawn=td.spawn())
    assert drafts.get_draft(store.conn, DRAFT) is None and td.calls == []


def test_a_refused_launch_whose_teardown_fails_keeps_the_row_failed_launch_failed(
    store: Store,
) -> None:
    new_draft(store)
    err = LaunchError("lower_failed", "x", no_run=True, agent_id="ag-zzzzzzzz")
    got = settle(store, err, spawn=Teardowns(returncode=12).spawn())
    after = row(store)
    assert (after.status, after.agent_id) == ("failed", "ag-zzzzzzzz")
    assert after.failure == Failure("launch_failed", None)
    assert got.warnings == ("teardown_failed",) and got.outcome.exit_code == 12


def test_a_pre_run_error_without_a_spawn_to_tear_down_with_keeps_the_row(store: Store) -> None:
    new_draft(store)
    err = LaunchError("lower_failed", "x", no_run=True, agent_id="ag-zzzzzzzz")
    settle(store, err, spawn=None)
    assert row(store).failure == Failure("launch_failed", None)


def test_a_pre_run_error_on_a_continued_draft_changes_nothing_and_never_deletes(
    store: Store,
) -> None:
    stored(store)
    before = row(store)
    err = LaunchError("lower_failed", "x", no_run=True, agent_id="ag-zzzzzzzz")
    td = Teardowns(returncode=1)
    got = settle(store, err, new_draft=False, spawn=td.spawn())
    assert row(store) == before
    assert got.warnings == ("teardown_failed",) and got.outcome.exit_code == 12


# --- teardown argv ----


def test_teardown_passes_only_the_agent_id_and_flags() -> None:
    td = Teardowns()
    assert outcomes.teardown(td.spawn(), AGENT, actor="human:me") is True
    assert td.calls == [("agent-spawn", "teardown", AGENT, "--actor", "human:me", "--json")]


def test_teardown_refuses_an_agent_id_that_is_not_an_id() -> None:
    td = Teardowns()
    assert outcomes.teardown(td.spawn(), "--force") is False and td.calls == []


# --- through the fake agent-spawn ----


@pytest.fixture
def sc(tmp_path: Path) -> Scenario:
    return Scenario(tmp_path)


@pytest.fixture
def paths(tmp_path: Path) -> state.StatePaths:
    return state.ensure_state_dir({"XDG_STATE_HOME": str(tmp_path / "st"), "HOME": str(tmp_path)})


def launch_with(sc: Scenario, paths: state.StatePaths) -> Launched:
    spawn = AgentSpawn(env=sc.env(), program=sc.program("agent-spawn"), timeout=20.0)
    return session.launch(make_launch(), spawn, paths)


def test_fake_headless_exit_14_settles_as_failed_no_report(
    store: Store, sc: Scenario, paths: state.StatePaths
) -> None:
    new_draft(store)
    add_launch(sc, done_result("exited-unreported"), exit=14)
    got = settle(store, launch_with(sc, paths))
    assert (row(store).status, got.outcome.exit_code) == ("failed", 14)
    assert row(store).failure == Failure("no_report", "exited-unreported")


def test_fake_blocked_run_settles_as_needs_human_with_exit_13(
    store: Store, sc: Scenario, paths: state.StatePaths
) -> None:
    new_draft(store)
    add_launch(sc, done_result("blocked"), exit=13)
    got = settle(store, launch_with(sc, paths))
    assert (row(store).failure, got.outcome.exit_code) == (Failure("needs_human", "blocked"), 13)


def test_fake_done_run_with_its_frozen_artifact_settles_as_ready(
    store: Store, sc: Scenario, paths: state.StatePaths, tmp_path: Path
) -> None:
    new_draft(store)
    path = write_artifact(tmp_path / "frozen")
    doc = done_result()
    doc["run"]["report"]["artifact"] = {
        "name": "draft.json",
        "path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "size": len(path.read_bytes()),
    }
    doc["run"]["report"]["implicit"] = False
    add_launch(sc, doc)
    got = settle(store, launch_with(sc, paths))
    assert (row(store).status, row(store).title, got.outcome.exit_code) == (
        "ready",
        "Add the thing",
        0,
    )


def test_fake_done_run_without_an_artifact_settles_as_artifact_missing(
    store: Store, sc: Scenario, paths: state.StatePaths
) -> None:
    new_draft(store)
    doc = done_result()
    doc["run"]["report"]["artifact"] = None
    doc["run"]["report"]["implicit"] = False
    add_launch(sc, doc)
    got = settle(store, launch_with(sc, paths))
    assert row(store).failure == Failure("artifact_missing", "done", "frozen_file")
    assert got.outcome.exit_code == 22


def test_the_outcome_maps_to_a_cli_error_with_a_closed_code_and_reason() -> None:
    got = outcomes.classify(launched(run_of("done", report=None)), headless=True)
    err = got.error()
    assert isinstance(err, CliError)
    assert (err.code, err.reason, err.exit_code) == ("artifact_missing", "artifact_missing", 22)
    killed = outcomes.classify(launched(run_of("killed")), headless=True).error()
    failed = outcomes.classify(launched(run_of("failed")), headless=True).error()
    assert killed is not None and killed.exit_code == 15
    assert failed is not None and failed.code == "session_failed"
    ok = outcomes.classify(
        launched(run_of("done", report=report_for(Path("/x/draft.json")))), headless=True
    )
    assert ok.error() is None


def test_an_outcome_is_immutable() -> None:
    got = outcomes.classify(launched(run_of("killed")), headless=True)
    with pytest.raises(AttributeError):
        got.exit_code = 0  # type: ignore[misc]
    assert replace(got, exit_code=1).exit_code == 1


def test_the_stored_failure_of_every_outcome_is_accepted_by_the_data_layer(
    tmp_path: Path,
) -> None:
    results = [
        launched(run_of("killed")),
        launched(run_of("exited-unreported")),
        launched(run_of("blocked", report=AgentReport("blocked", False, None, "r", None))),
        launched(run_of("done", report=None)),
        launched(run_of("not-started")),
    ]
    for result in results:
        got = outcomes.classify(result, headless=True)
        assert got.failure is not None
        drafts._failure_to_json(got.failure)
    assert re.fullmatch(r"[0-9a-f]{32}", TOKEN)


# --- review round 1 ----


def test_the_pre_run_error_text_and_details_reach_the_cli_error() -> None:
    lower = {"code": "refused", "message": "no"}
    details = {"hook": "pre-launch", "lower_error": lower}
    err = LaunchError("vetoed", "a hook vetoed it", no_run=True, details=details)
    got = outcomes.classify(err, headless=True).error()
    assert got is not None and (got.code, got.exit_code) == ("vetoed", 11)
    assert got.message == "a hook vetoed it"
    assert got.details == {"hook": "pre-launch", "lower_error": lower}


def test_an_orphan_error_keeps_its_message_and_details() -> None:
    err = LaunchError(
        "lower_failed", "agent-spawn ended", no_run=False, details={"tool": "agent-spawn"}
    )
    got = outcomes.classify(err, headless=True).error()
    assert got is not None and got.message == "agent-spawn ended"
    assert got.details == {"tool": "agent-spawn"}


def test_the_details_of_an_outcome_are_not_shared_with_the_launch_error() -> None:
    err = LaunchError("lower_failed", "m", no_run=True, details={"tool": "agent-spawn"})
    got = outcomes.classify(err, headless=True)
    err.details["tool"] = "termctl"
    assert got.details == {"tool": "agent-spawn"}


def test_a_continued_draft_never_tears_down_the_agent_it_resumes(store: Store) -> None:
    stored(store, agent_id=AGENT)
    before = row(store)
    td = Teardowns()
    err = LaunchError("lower_failed", "x", no_run=True, agent_id=AGENT)
    got = settle(store, err, new_draft=False, spawn=td.spawn())
    assert td.calls == [] and got.warnings == ()
    assert row(store) == before


def test_a_continued_draft_tears_down_an_agent_this_launch_created(store: Store) -> None:
    stored(store, agent_id=AGENT)
    td = Teardowns()
    err = LaunchError("lower_failed", "x", no_run=True, agent_id="ag-zzzzzzzz")
    got = settle(store, err, new_draft=False, spawn=td.spawn())
    assert [c[:3] for c in td.calls] == [("agent-spawn", "teardown", "ag-zzzzzzzz")]
    assert got.warnings == ()


def test_a_new_draft_tears_down_whatever_agent_the_launch_made(store: Store) -> None:
    new_draft(store)
    td = Teardowns()
    settle(store, LaunchError("vetoed", "x", no_run=True, agent_id=AGENT), spawn=td.spawn())
    assert [c[:3] for c in td.calls] == [("agent-spawn", "teardown", AGENT)]


TORN_DOWN = json.dumps({"error": {"code": "not_found", "details": {"status": "torn_down"}}})


def test_teardown_of_an_agent_that_is_already_torn_down_is_done() -> None:
    td = Teardowns(returncode=10, stdout=TORN_DOWN)
    assert outcomes.teardown(td.spawn(), AGENT) is True


@pytest.mark.parametrize(
    "stdout",
    [
        "{}",
        "",
        "not json",
        "[1]",
        '{"error": null}',
        '{"error": {"details": null}}',
        '{"error": {"details": {"status": "session_missing"}}}',
        '{"error": {"details": {"status": ["torn_down"]}}}',
        '{"error": {"details": {"status": "torn_down"}}',
    ],
)
def test_teardown_exit_10_without_torn_down_is_a_failure(stdout: str) -> None:
    assert outcomes.teardown(Teardowns(returncode=10, stdout=stdout).spawn(), AGENT) is False


@pytest.mark.parametrize("code", [1, 12, 20])
def test_only_exit_10_counts_a_torn_down_envelope_as_done(code: int) -> None:
    assert outcomes.teardown(Teardowns(returncode=code, stdout=TORN_DOWN).spawn(), AGENT) is False


def test_a_new_draft_is_deleted_when_the_agent_was_already_torn_down(store: Store) -> None:
    new_draft(store)
    td = Teardowns(returncode=10, stdout=TORN_DOWN)
    got = settle(store, LaunchError("vetoed", "x", no_run=True, agent_id=AGENT), spawn=td.spawn())
    assert drafts.get_draft(store.conn, DRAFT) is None and got.warnings == ()


def test_a_stored_artifact_with_an_already_torn_down_agent_has_no_warning(
    store: Store, tmp_path: Path
) -> None:
    new_draft(store)
    td = Teardowns(returncode=10, stdout=TORN_DOWN)
    got = settle(store, launched(done_run(write_artifact(tmp_path))), spawn=td.spawn())
    assert got.warnings == () and row(store).status == "ready"


@pytest.mark.parametrize("bad", [dict(timed_out=True), dict(not_found=True)])
def test_a_teardown_that_exits_0_but_timed_out_or_was_not_found_is_a_failure(
    bad: dict[str, Any],
) -> None:
    assert outcomes.teardown(Teardowns(returncode=0, **bad).spawn(), AGENT) is False


def test_read_content_gives_run_token_only_for_a_string_that_differs(tmp_path: Path) -> None:
    assert failure_of(read(write_artifact(tmp_path, run_token=OTHER_TOKEN))).detail == "run_token"
    doc = artifact_doc()
    del doc["run_token"]
    assert failure_of(read(write_artifact(tmp_path, json.dumps(doc)))).detail == "schema"
    for token in (7, None, ["x"]):
        assert failure_of(read(write_artifact(tmp_path, run_token=token))).detail == "schema"


def test_a_bad_title_with_a_wrong_token_is_still_a_run_token_failure(tmp_path: Path) -> None:
    got = read(write_artifact(tmp_path, title="", run_token=OTHER_TOKEN))
    assert failure_of(got).detail == "run_token"


def test_a_run_token_mismatch_on_the_fail_row_is_a_lost_race_and_nothing_is_written(
    store: Store,
) -> None:
    new_draft(store, token=OTHER_TOKEN)
    before = row(store)
    with pytest.raises(LostRace):
        settle(store, launched(run_of("killed")))
    assert row(store) == before and not store.conn.in_transaction


def test_a_reader_that_raises_hostile_text_gives_a_closed_failure_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kw: Any) -> Any:
        raise RuntimeError(HOSTILE)

    monkeypatch.setattr(artifact_mod, "read_artifact", boom)
    got = read(write_artifact(tmp_path))
    assert isinstance(got, Outcome) and got.text is None
    assert failure_of(got).detail == "frozen_file"
    assert HOSTILE not in repr(got) and "secret" not in repr(got)


def table_rows() -> list[list[str]]:
    section = INTERFACE.split("## Session outcomes", 1)[1].split("\n## ", 1)[0]
    lines = [ln for ln in section.splitlines() if ln.startswith("| ") and "---" not in ln][1:]
    return [[cell.strip() for cell in ln.strip("|").split("|")] for ln in lines]


def drift_result(index: int, tmp_path: Path) -> tuple[Launched, bool, int | None]:
    """The launch result and mode of table row ``index``, and the exit the row names (None when
    the row says "the same code")."""
    report = AgentReport("blocked", False, None, "why", None)
    cases: list[tuple[Launched, bool]] = [
        (launched(done_run(write_artifact(tmp_path))), True),
        (launched(run_of("done", report=None)), True),
        (launched(run_of("done", report=AgentReport("done", True, None, None, None))), True),
        (launched(run_of("exited-unreported")), False),
        (launched(run_of("exited-unreported", first_working_at=None)), False),
        (launched(run_of("exited-unreported")), True),
        (launched(run_of("blocked", report=report)), False),
        (launched(run_of("killed")), True),
    ]
    result, headless = cases[index]
    return result, headless, None if index == 7 else int(table_rows()[index][3])


@pytest.mark.parametrize("index", range(8))
def test_each_row_of_the_interface_table_matches_what_settle_does(
    store: Store, tmp_path: Path, index: int
) -> None:
    cells = table_rows()[index]
    result, headless, exit_code = drift_result(index, tmp_path)
    new_draft(store)
    td = Teardowns()
    got = settle(store, result, headless=headless, spawn=td.spawn())
    status = re.match(r"`(\w+)`", cells[1])
    assert status is not None and row(store).status == status.group(1)
    assert got.outcome.exit_code == (exit_code if exit_code is not None else result.run.exit_code)
    if cells[2] == "torn down":
        assert [c[:3] for c in td.calls] == [("agent-spawn", "teardown", AGENT)]
    else:
        assert cells[2] == "parked" and td.calls == [] and row(store).agent_id == AGENT
    code = re.search(r"failure\.code: (\w+)", cells[1]) or re.search(r"\(`(\w+)`\)", cells[1])
    if code is not None:
        failure = row(store).failure
        assert failure is not None and failure.code == code.group(1)
