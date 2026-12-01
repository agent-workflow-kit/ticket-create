"""The ``create`` plan round without a terminal (issue #35): gate, overrides, plan, screen state.

These run ``cli.main`` in this process against the fake ``ticketctl``: the ``--dry-run`` path (no
terminal, no lease, nothing saved), every refusal that comes before the prompt and the
arguments the plan call is made with. The review loop on a pseudo-terminal is in
``test_create_review.py``.
"""

from __future__ import annotations

import json
import os
import signal
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from ticket_create import drafts, lease
from ticket_create.create import Cancelled, Review
from ticket_create.drafts import DraftWarning
from ticket_create.state import open_store
from ticket_create.terminal import Tty
from ticket_create.workdir import Workdir

from .create_support import (
    BODY,
    D0,
    HASH1,
    KEY0,
    NOW,
    Env,
    plan_doc,
)
from .support import load_sample

SCHEMAS = Path(__file__).parent.parent / "schemas"


def _registry() -> Registry:
    reg: Registry = Registry()
    for path in sorted(SCHEMAS.rglob("*.json")):
        doc = json.loads(path.read_text())
        reg = reg.with_resource(doc["$id"], Resource.from_contents(doc))
    return reg


def assert_create_doc(doc: Any) -> None:
    """The document matches schemas/cli/create.json."""
    reg = _registry()
    schema = reg.get_or_retrieve("ticket-create/cli/create.json").value.contents
    Draft202012Validator(schema, registry=reg).validate(doc)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def arg(argv: list[str], name: str) -> str | None:
    """The value of ``--name=value`` in an argv, or None."""
    prefix = f"--{name}="
    return next((a[len(prefix) :] for a in argv if a.startswith(prefix)), None)


def args(argv: list[str], name: str) -> list[str]:
    prefix = f"--{name}="
    return [a[len(prefix) :] for a in argv if a.startswith(prefix)]


# --- the dry-run: facts, no terminal, nothing saved ------------------------------------------


def test_dry_run_prints_the_facts_and_exits_zero_with_no_terminal(env: Env) -> None:
    env.seed()
    env.plan()
    code, out, err = env.run("--dry-run")
    assert code == 0, err
    assert "state: ready" in out
    assert f"plan: {HASH1}" in out
    assert 'title: "Stored title"' in out
    assert "site: main" in out and "project: PROJ" in out
    assert err == ""


def test_dry_run_json_is_the_result_object(env: Env) -> None:
    env.seed()
    env.plan()
    code, out, _ = env.run("--dry-run", "--json")
    assert code == 0
    doc = json.loads(out)
    assert_create_doc(doc)
    assert doc["dry_run"] is True
    assert doc["ticket"] is None and doc["attempt"] is None
    assert doc["sprint_step"] == "none" and doc["sprint"] is None
    plan = doc["plan"]
    assert plan["state"] == "ready" and plan["plan_sha256"] == HASH1
    assert plan["dedupe_key"] == KEY0 and plan["generation"] == 0
    assert plan["overridden"] == [] and plan["blocked"] is None
    assert plan["existing_key"] is None and plan["existing_ticket"] is None
    assert doc["draft"]["status"] == "ready" and doc["draft"]["draft_id"] == D0


def test_dry_run_takes_no_lease_runs_no_write_and_saves_nothing(env: Env) -> None:
    before = env.seed()
    env.plan()
    assert env.run("--dry-run", "--type", "Bug", "--set", "Points=3")[0] == 0
    after = env.row()
    assert after == before  # not even updated_at moves
    calls = env.calls()
    assert len(calls) == 1 and "--yes" not in calls[0]
    from ticket_create.state import open_store

    with open_store(env.env) as store:
        assert store.conn.execute("SELECT count(*) FROM lease").fetchone()[0] == 0


def test_dry_run_runs_as_the_human_actor_whatever_the_callers_actor(env: Env) -> None:
    env.seed()
    env.plan(times=2)
    assert env.run("--dry-run", "--actor", "auto:bot")[0] == 0
    assert arg(env.plan_calls()[0], "actor") == "human:tester"
    assert env.run("--dry-run", "--actor", "auto:bot", human=True)[0] == 0
    assert arg(env.plan_calls()[1], "actor") == "human:tester"


def test_dry_run_keeps_a_human_actor_the_caller_gave(env: Env) -> None:
    env.seed()
    env.plan()
    assert env.run("--dry-run", "--actor", "human:alice")[0] == 0
    assert arg(env.plan_calls()[0], "actor") == "human:alice"


def test_the_plan_call_carries_the_drafts_values_in_files(env: Env) -> None:
    env.seed(
        parent="PROJ-3",
        assignee="me",
        ticket_labels=("a", "b"),
        fields={"Points": "3", "Tags": ["x", "y"]},
    )
    env.plan()
    assert env.run("--dry-run")[0] == 0
    argv = env.plan_calls()[0]
    assert arg(argv, "site") == "main" and arg(argv, "project") == "PROJ"
    assert arg(argv, "type") == "Task"
    assert arg(argv, "parent") == "PROJ-3" and arg(argv, "assign") == "me"
    assert args(argv, "label") == ["a", "b"]
    assert arg(argv, "dedupe-key") == KEY0
    sets = args(argv, "set")
    assert [s.split("=@")[0] for s in sets] == ["Points", "Tags"]
    for flag in ("title-file", "body-file"):
        assert (arg(argv, flag) or "").startswith(str(env.state_home))
    assert "Stored title" not in " ".join(argv) and BODY not in " ".join(argv)  # text only in files


def test_the_work_directory_is_gone_after_the_call(env: Env) -> None:
    env.seed()
    env.plan()
    assert env.run("--dry-run")[0] == 0
    tmp = env.state_home / "ticket-create" / "tmp"
    assert list(tmp.iterdir()) == []


def test_the_work_directory_is_gone_after_a_failed_plan_too(env: Env) -> None:
    env.seed()
    env.fail(12, "unavailable")
    assert env.run("--dry-run")[0] == 12
    assert list((env.state_home / "ticket-create" / "tmp").iterdir()) == []


def test_the_files_the_plan_was_made_from_hold_the_drafts_text(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.seed(title="Fancy é title", body_md="Body\n\n- one\n")
    seen: dict[str, str] = {}
    from ticket_create import workdir

    real = workdir.Workdir.create

    def spy(root: Path, draft: drafts.Draft) -> workdir.Workdir:
        made = real(root, draft)
        seen["title"] = made.title_file.read_text(encoding="utf-8")
        seen["body"] = made.body_file.read_text(encoding="utf-8")
        return made

    monkeypatch.setattr(workdir.Workdir, "create", staticmethod(spy))
    env.plan()
    assert env.run("--dry-run")[0] == 0
    assert seen == {"title": "Fancy é title", "body": "Body\n\n- one\n"}


# --- screen states in the dry-run -------------------------------------------------------------


def test_dry_run_blocked_exits_22_with_the_facts_and_the_reason(env: Env) -> None:
    env.seed()
    env.fail(22, "invalid_request", reason="empty_body", message="body is empty\x1b[2J")
    code, out, err = env.run("--dry-run")
    assert code == 22
    assert "state: blocked" in out and "plan: none" in out
    assert "press e to edit the body" in out
    assert "\x1b" not in out and "\x1b" not in err
    assert "empty_body" in err


def test_dry_run_blocked_json_carries_the_plan_and_the_error(env: Env) -> None:
    env.seed()
    env.fail(
        22,
        "invalid_request",
        reason="missing_required_fields",
        details={"required_fields": [{"name": "Component", "kind": "option"}]},
    )
    code, out, _ = env.run("--dry-run", "--json")
    assert code == 22
    doc = json.loads(out)
    assert_create_doc(doc)
    assert doc["plan"]["state"] == "blocked" and doc["plan"]["plan_sha256"] is None
    assert doc["plan"]["blocked"] == {
        "reason": "missing_required_fields",
        "required_fields": [{"name": "Component", "kind": "option"}],
    }
    assert doc["error"]["code"] == "missing_required_fields" and doc["error"]["draft_id"] == D0
    assert doc["dry_run"] is True


def test_dry_run_already_created_from_a_plan_with_no_steps_exits_zero(env: Env) -> None:
    env.seed()
    env.plan(plan_doc(steps=False, match="PROJ-7", description=BODY))
    env.scenario.add(
        "ticketctl",
        match=["get", "PROJ-7"],
        stdout_json=_ticket("PROJ-7", "Task", "Existing title"),
        schema="ticketctl/cli/get.json",
    )
    code, out, _ = env.run("--dry-run", "--json")
    assert code == 0
    doc = json.loads(out)
    assert_create_doc(doc)
    assert doc["plan"]["state"] == "already_created"
    assert doc["plan"]["existing_key"] == "PROJ-7"
    assert doc["plan"]["existing_ticket"] == {"type": "Task", "title": "Existing title"}


def test_dry_run_already_created_from_exit_20_reads_the_ticket_once(env: Env) -> None:
    env.seed()
    env.scenario.add(
        "ticketctl",
        match=["create", "--dry-run"],
        stdout_json=load_sample("ticketctl", "error-already-exists"),
        schema="ticketctl/cli/error.json",
        exit=20,
    )
    env.scenario.add(
        "ticketctl",
        match=["get", "DEMO-4"],
        stdout_json=_ticket("DEMO-4", "Bug", "Other"),
        schema="ticketctl/cli/get.json",
    )
    code, out, _ = env.run("--dry-run", "--json")
    assert code == 0
    doc = json.loads(out)
    assert doc["plan"]["state"] == "already_created" and doc["plan"]["existing_key"] == "DEMO-4"
    assert [w["code"] for w in doc["warnings"]] == ["existing_differs"]
    gets = [c for c in env.calls() if c[0] == "get"]
    assert len(gets) == 1 and arg(gets[0], "fields") == "key,type,title,url"


def test_a_failed_ticket_read_does_not_fail_the_screen(env: Env) -> None:
    env.seed()
    env.scenario.add(
        "ticketctl",
        match=["create", "--dry-run"],
        stdout_json=load_sample("ticketctl", "error-already-exists"),
        schema="ticketctl/cli/error.json",
        exit=20,
    )
    code, out, _ = env.run("--dry-run", "--json")  # no `get` entry: exit 99 from the fake
    assert code == 0
    assert json.loads(out)["plan"]["existing_ticket"] is None


def test_the_ticket_read_runs_only_for_already_created(env: Env) -> None:
    env.seed()
    env.plan()
    assert env.run("--dry-run")[0] == 0
    assert all(c[0] != "get" for c in env.calls())


@pytest.mark.parametrize(
    ("exit", "code", "want"),
    [(21, "ambiguous_site", 21), (12, "unavailable", 12), (12, "forbidden", 12)],
)
def test_a_non_screen_answer_ends_the_call_with_its_exit(
    env: Env, exit: int, code: str, want: int
) -> None:
    env.seed()
    env.fail(exit, code, details={"candidates": ["a", "b"]} if exit == 21 else None)
    got, out, err = env.run("--dry-run", "--json")
    assert got == want
    assert json.loads(out)["error"]["code"] in ("ambiguous", "lower_failed")


def test_a_plan_whose_body_is_not_a_string_is_exit_12_lower_failed(env: Env) -> None:
    env.seed()
    doc = plan_doc()
    doc["changes"] = [{"from": None, "name": "description", "to": ["not", "a", "string"]}]
    env.plan(doc)
    code, out, _ = env.run("--dry-run", "--json")
    assert code == 12
    assert json.loads(out)["error"]["code"] == "lower_failed"


def test_attribution_disabled_does_not_loop(env: Env) -> None:
    """A body ticketctl sends as written (no attribution paragraph) is one plan call, not a loop."""
    env.seed()
    env.plan(plan_doc(description=BODY))
    assert env.run("--dry-run")[0] == 0
    assert len(env.plan_calls()) == 1


def test_a_plan_warning_is_passed_through_to_the_result(env: Env) -> None:
    env.seed()
    env.plan(plan_doc(warnings=("body_near_limit",)))
    _, out, _ = env.run("--dry-run", "--json")
    doc = json.loads(out)
    assert_create_doc(doc)
    assert {"code": "body_near_limit"} in doc["warnings"]


# --- history only adds warnings ---------------------------------------------------------------


def _history(env: Env, outcome: str) -> None:
    from ticket_create import transitions
    from ticket_create.state import open_store

    with open_store(env.env) as store:
        applied = transitions.apply(
            store.conn, D0, "T10", check_lease=transitions.NO_LEASE, plan_sha256="a" * 64
        )
        assert applied.attempt is not None
        if outcome != "unknown":
            transitions.apply(
                store.conn, D0, "T12", check_lease=transitions.NO_LEASE, attempt_n=applied.attempt.n
            )


def test_an_unknown_attempt_adds_the_warning_and_keeps_the_state(env: Env) -> None:
    env.seed()
    _history(env, "unknown")
    env.plan()
    code, out, _ = env.run("--dry-run", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["plan"]["state"] == "ready"
    assert {"code": "previous_attempt_unknown"} in doc["warnings"]
    assert doc["draft"]["status"] == "unknown" and len(doc["draft"]["attempts"]) == 1


# --- overrides: in memory, applied to the plan, listed ----------------------------------------


def _sprints(env: Env, state: str, *ids: int) -> None:
    """``sprints list --state STATE`` answers with these sprints (the ``--sprint`` resolution)."""
    env.scenario.add(
        "ticketctl",
        match=["sprints", "list", f"--state={state}"],
        stdout_json={
            "site": "main",
            "sprints": [
                {
                    "id": i,
                    "name": f"Sprint {i}",
                    "state": state,
                    "start": None,
                    "end": None,
                    "board": 1,
                }
                for i in ids
            ],
        },
        schema="ticketctl/cli/sprints-list.json",
        times=None,
    )


def test_every_override_reaches_the_plan_call_and_the_result(env: Env, tmp_path: Path) -> None:
    env.seed()
    env.plan()
    _sprints(env, "active", 2)
    value = tmp_path / "v.txt"
    value.write_text("from a file")
    code, out, _ = env.run(
        "--dry-run", "--json", "--type", "Bug", "--parent", "PROJ-9", "--assign", "none",
        "--ticket-label", "x", "--ticket-label", "y", "--set", "Points=5",
        "--set", f"Note=@{value}", "--sprint", "open", "--board", "B1",
    )  # fmt: skip
    assert code == 0
    argv = env.plan_calls()[0]
    assert arg(argv, "type") == "Bug" and arg(argv, "parent") == "PROJ-9"
    assert arg(argv, "assign") == "none" and args(argv, "label") == ["x", "y"]
    assert [s.split("=@")[0] for s in args(argv, "set")] == ["Points", "Note"]
    doc = json.loads(out)
    assert_create_doc(doc)
    assert doc["plan"]["overridden"] == [
        "type", "parent", "assignee", "labels", "fields", "sprint",
    ]  # fmt: skip
    assert doc["plan"]["type"] == "Bug" and doc["plan"]["field_names"] == ["Points", "Note"]
    assert doc["sprint"] == {  # resolved for the screen, never saved by a dry-run
        "selector": "open",
        "id": "2",
        "name": "Sprint 2",
        "board": "B1",
        "step": "none",
    }
    assert env.row().overrides == ()


def test_a_site_and_a_project_override_reach_the_plan_scope(env: Env) -> None:
    env.seed()
    env.plan()
    assert env.run("--dry-run", "--site", "alt", "--project", "OTHER")[0] == 0
    argv = env.plan_calls()[0]
    assert arg(argv, "site") == "alt" and arg(argv, "project") == "OTHER"
    assert arg(argv, "dedupe-key") == KEY0  # the scope never changes the key


@pytest.mark.parametrize(
    "assignment",
    ["epic=1", "Title=x", "summary=x", "Parent=PROJ-1", "1x=v", "a/b=v", "x" * 101 + "=v"],
)
def test_a_reserved_or_malformed_set_name_is_exit_2_before_any_ticketctl_call(
    env: Env, assignment: str
) -> None:
    env.seed()
    code, out, _ = env.run("--dry-run", "--json", "--set", assignment)
    assert code == 2
    assert json.loads(out)["error"]["reason"] == "invalid_argument"
    assert env.calls() == []


def test_a_bad_set_value_is_exit_2_and_never_echoed(env: Env) -> None:
    env.seed()
    code, out, err = env.run("--dry-run", "--json", "--set", "F=x\x1b[2Jsecret-marker")
    assert code == 2
    assert "secret-marker" not in out + err
    assert env.calls() == []


def test_a_set_file_that_is_missing_is_exit_2(env: Env, tmp_path: Path) -> None:
    env.seed()
    code, out, _ = env.run("--dry-run", "--json", "--set", f"F=@{tmp_path}/missing")
    assert code == 2 and json.loads(out)["error"]["reason"] == "invalid_argument"


def test_set_removes_a_stored_field_from_the_plan(env: Env) -> None:
    env.seed(fields={"Keep": "1", "Drop": "2"})
    env.plan()
    assert env.run("--dry-run", "--set", "drop=")[0] == 0
    assert [s.split("=@")[0] for s in args(env.plan_calls()[0], "set")] == ["Keep"]


def test_a_board_without_a_sprint_is_exit_2_invalid_combination(env: Env) -> None:
    env.seed()
    code, out, _ = env.run("--dry-run", "--json", "--board", "B")
    assert code == 2 and json.loads(out)["error"]["reason"] == "invalid_combination"


# --- a fixed field the artifact changed -------------------------------------------------------


def test_a_fixed_type_the_artifact_changed_is_kept_and_adopted_with_create_type(
    env: Env,
) -> None:
    env.seed()
    with_seed = env.row()
    assert with_seed.type == "Task"
    # The draft keeps the fixed type; the artifact's own value lives in the warning.
    from ticket_create.state import open_store

    with open_store(env.env) as store:
        drafts.update_draft(
            store.conn, D0, {"warnings": (DraftWarning("fixed_field_changed", "type", "Bug"),)}
        )
    env.plan(times=2)
    code, out, _ = env.run("--dry-run", "--json")
    doc = json.loads(out)
    assert code == 0 and arg(env.plan_calls()[0], "type") == "Task"  # the fixed value is kept
    assert doc["plan"]["type"] == "Task"
    assert {
        "code": "fixed_field_changed",
        "message": "the artifact changed the fixed field type",
    } in doc["warnings"]
    # `create --type Bug` adopts the suggestion: it is an override, and the suggestion is spent.
    code, out, _ = env.run("--dry-run", "--json", "--type", "Bug")
    doc = json.loads(out)
    assert arg(env.plan_calls()[1], "type") == "Bug"
    assert doc["plan"]["overridden"] == ["type"]


# --- the freeze, the gate and the generation --------------------------------------------------


@pytest.mark.parametrize("flag", ["--project", "--site"])
def test_a_scope_override_after_an_attempt_is_exit_20_attempt_recorded(env: Env, flag: str) -> None:
    env.seed()
    _history(env, "unknown")
    code, out, _ = env.run("--dry-run", "--json", flag, "OTHER" if flag == "--project" else "alt")
    assert code == 20
    err = json.loads(out)["error"]
    assert err["code"] == "refused" and err["reason"] == "attempt_recorded"
    assert env.calls() == []  # before the plan call, on the dry-run path too
    assert env.row().project == "PROJ" and env.row().site == "main"


def test_the_same_scope_after_an_attempt_is_fine(env: Env) -> None:
    env.seed()
    _history(env, "unknown")
    env.plan()
    assert env.run("--dry-run", "--project", "PROJ", "--site", "main")[0] == 0


def test_a_failed_attempt_does_not_freeze_the_scope(env: Env) -> None:
    env.seed()
    _history(env, "failed")
    env.plan()
    assert env.run("--dry-run", "--project", "OTHER")[0] == 0


def test_again_lifts_the_freeze_and_plans_the_next_generation(env: Env) -> None:
    env.seed()
    _history(env, "unknown")
    env.plan(plan_doc(key=f"{KEY0}:1"))
    code, out, _ = env.run("--dry-run", "--json", "--again", "--project", "OTHER")
    doc = json.loads(out)
    assert code == 0, out
    assert arg(env.plan_calls()[0], "dedupe-key") == f"{KEY0}:1"
    assert arg(env.plan_calls()[0], "project") == "OTHER"
    assert doc["plan"]["generation"] == 1 and doc["plan"]["dedupe_key"] == f"{KEY0}:1"
    assert env.row().generation == 0  # a dry-run writes nothing


def test_again_on_a_ready_draft_is_exit_2_invalid_combination(env: Env) -> None:
    env.seed()
    code, out, _ = env.run("--dry-run", "--json", "--again")
    assert code == 2 and json.loads(out)["error"]["reason"] == "invalid_combination"
    assert env.calls() == []


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("drafting", "draft_not_ready"),
        ("failed", "draft_not_ready"),
        ("abandoned", "draft_not_ready"),
        ("created", "already_created"),
    ],
)
def test_the_gate_table_refuses_before_any_plan_call(env: Env, status: str, reason: str) -> None:
    env.seed(status=status)
    code, out, _ = env.run("--dry-run", "--json")
    assert code == 20 and json.loads(out)["error"]["reason"] == reason
    assert env.calls() == []


def test_an_unknown_draft_is_exit_10(env: Env) -> None:
    code, out, _ = env.run("--dry-run", "--json", draft="ffffffffffff")
    assert code == 10 and json.loads(out)["error"]["code"] == "draft_not_found"


def test_an_unknown_status_draft_plans_with_the_same_key(env: Env) -> None:
    env.seed()
    _history(env, "unknown")
    env.plan()
    assert env.run("--dry-run")[0] == 0
    assert arg(env.plan_calls()[0], "dedupe-key") == KEY0


# --- duplicates -------------------------------------------------------------------------------


def test_duplicate_hits_are_warnings_and_run_on_the_dry_run_too(tmp_path: Path) -> None:
    env = Env(tmp_path, duplicates=True)
    env.seed()
    env.plan()
    env.scenario.add(
        "ticketctl",
        match=["search"],
        stdout_json=load_sample("ticketctl", "search-basic"),
        schema="ticketctl/cli/search.json",
    )
    code, out, _ = env.run("--dry-run", "--json")
    doc = json.loads(out)
    assert code == 0
    assert_create_doc(doc)
    hits = [w for w in doc["warnings"] if w["code"] == "duplicate_candidates"]
    assert hits and "DEMO-1" in hits[0]["message"]
    search = [c for c in env.calls() if c[0] == "search"]
    assert len(search) == 1
    assert arg(search[0], "project") == "PROJ"


def test_a_failed_search_is_no_warning_and_no_failure(tmp_path: Path) -> None:
    env = Env(tmp_path, duplicates=True)
    env.seed()
    env.plan()  # no search entry: the fake answers exit 99
    code, out, _ = env.run("--dry-run", "--json")
    assert code == 0 and not [w for w in json.loads(out)["warnings"] if "message" in w]


# --- refusals that precede the gate's lease, in the ordinary (not dry-run) path ---------------


def test_create_without_a_human_is_exit_13_before_anything_else(env: Env) -> None:
    env.seed()
    code, out, _ = env.run("--json", human=False)
    assert code == 13 and json.loads(out)["error"]["code"] == "needs_human"
    assert env.calls() == []


def test_create_with_a_human_and_an_auto_actor_is_exit_2_human_only(env: Env) -> None:
    env.seed()
    code, out, _ = env.run("--json", "--actor", "auto:x", human=True)
    assert code == 2 and json.loads(out)["error"]["reason"] == "human_only"
    assert env.calls() == []


# --- helpers ----------------------------------------------------------------------------------


def _ticket(key: str, type_: str, title: str) -> dict[str, Any]:
    doc = json.loads(json.dumps(load_sample("ticketctl", "get-fields")))
    first = doc["tickets"][0]
    first["key"], first["title"] = key, title
    first["type"] = {"name": type_, "subtask": False}
    doc["tickets"] = [first]
    return doc


def test_the_helpers_build_valid_documents() -> None:
    assert _ticket("PROJ-1", "Task", "T")["tickets"][0]["key"] == "PROJ-1"
    assert NOW.endswith("Z")


# --- the sprint freeze and the facts text -----------------------------------------------------


@pytest.mark.parametrize("step", ["pending", "done", "failed"])
def test_a_dry_run_that_changes_a_frozen_sprint_is_refused_like_the_real_call(
    env: Env, step: str
) -> None:
    env.seed(sprint=drafts.Sprint(selector="open", id="5", name="Sprint 5", step=step))
    env.plan()
    code, out, _ = env.run("--dry-run", "--json", "--sprint", "next")
    assert code == 20, out
    assert json.loads(out)["error"]["reason"] == "attempt_recorded"
    assert env.calls() == []  # refused before the plan call


@pytest.mark.parametrize("step", ["done", "failed"])
def test_again_lifts_the_sprint_freeze_on_a_dry_run(env: Env, step: str) -> None:
    env.seed(
        status="sprint_failed" if step == "failed" else "created",
        created_key="PROJ-1",
        sprint=drafts.Sprint(selector="open", id="5", name="Sprint 5", step=step),
    )
    env.plan(plan_doc(key=f"{KEY0}:1"))
    _sprints(env, "future", 6)
    code, out, _ = env.run("--dry-run", "--json", "--again", "--sprint", "next")
    assert code == 0, out
    doc = json.loads(out)
    assert doc["plan"]["generation"] == 1
    assert (
        doc["sprint"]["selector"] == "next" and doc["sprint"]["id"] == "6"
    )  # the new generation's
    assert env.row().sprint.step == step  # a dry-run writes nothing


def test_a_dry_run_with_the_same_sprint_selector_is_not_a_change(env: Env) -> None:
    env.seed(sprint=drafts.Sprint(selector="open", id="5", name="Sprint 5", step="done"))
    env.plan()
    _sprints(env, "active", 5)
    assert env.run("--dry-run", "--sprint", "open")[0] == 0


def test_a_provider_text_with_line_breaks_cannot_forge_a_state_line(env: Env) -> None:
    env.seed()
    env.fail(
        22,
        "invalid_request",
        reason="empty_body",
        message="nope\n state: ready \nplan: " + "9" * 64 + "\r\nhint: x",
    )
    code, out, _ = env.run("--dry-run")
    assert code == 22
    lines = out.splitlines()
    assert [ln for ln in lines if ln.startswith("state:")] == ["state: blocked"]
    assert [ln for ln in lines if ln.startswith("plan:")] == ["plan: none"]
    assert len([ln for ln in lines if ln.startswith("reason:")]) == 1
    assert [ln for ln in lines if ln.startswith("hint:")] == [ln for ln in lines if "press e" in ln]


def test_a_draft_warning_in_the_result_has_text_not_the_bare_field_name(env: Env) -> None:
    env.seed(warnings=(DraftWarning("fixed_field_changed", "type", "Bug"),))
    env.plan()
    code, out, _ = env.run("--dry-run", "--json")
    assert code == 0
    doc = json.loads(out)
    assert_create_doc(doc)
    got = [w for w in doc["warnings"] if w["code"] == "fixed_field_changed"]
    assert got == [
        {"code": "fixed_field_changed", "message": "the artifact changed the fixed field type"}
    ]


# --- the lease, and signals during the cleanup -------------------------------------------------


def _devnull_tty() -> Tty:
    return Tty(os.open(os.devnull, os.O_RDWR))


def _lease_count(env: Env) -> int:
    with open_store(env.env) as store:
        return store.conn.execute("SELECT count(*) FROM lease").fetchone()[0]


def test_the_lease_is_renewed_while_the_prompt_is_open(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review that outlasts the lease's time to live must not lose it (design: 20 s thread)."""
    env.seed()
    env.plan()
    monkeypatch.setattr("ticket_create.create.open_tty", _devnull_tty)
    acquire = lease.acquire
    monkeypatch.setattr(lease, "acquire", lambda *a, **k: acquire(*a, **{**k, "interval": 0.05}))
    seen: dict[str, bool] = {}

    def expiry() -> float:
        with open_store(env.env) as store:
            return store.conn.execute("SELECT expires_at FROM lease").fetchone()[0]

    def interactive(self: Review, tty: Tty) -> Cancelled:
        planned = self.plan()
        first = expiry()
        deadline = time.monotonic() + 10
        while expiry() == first and time.monotonic() < deadline:
            time.sleep(0.05)
        seen["renewed"] = expiry() != first
        return Cancelled(planned)

    monkeypatch.setattr(Review, "interactive", interactive)
    code, _, _ = env.run(human=True)
    assert code == 20
    assert seen == {"renewed": True}
    assert _lease_count(env) == 0


class _Unhandled(BaseException):
    """What a SIGTERM raises where the command had no handler installed (the test survives)."""


@pytest.fixture
def guarded_sigterm() -> Iterator[None]:
    """A SIGTERM outside the command's own handlers raises instead of ending the test run."""

    def boom(signum: int, frame: object) -> None:
        raise _Unhandled

    old = signal.signal(signal.SIGTERM, boom)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, old)


def test_a_signal_during_the_cleanup_is_deferred_until_the_cleanup_is_done(
    env: Env, monkeypatch: pytest.MonkeyPatch, guarded_sigterm: None
) -> None:
    env.seed()
    env.plan()
    monkeypatch.setattr("ticket_create.create.open_tty", _devnull_tty)
    close = Review.delete_workdir

    def interrupted(self: Review) -> None:
        signal.raise_signal(signal.SIGTERM)  # arrives while the work directory is still there
        assert self.workdir is not None and self.workdir.path.exists()
        close(self)

    monkeypatch.setattr(Review, "delete_workdir", interrupted)

    def interactive(self: Review, tty: Tty) -> Cancelled:
        return Cancelled(self.plan())

    monkeypatch.setattr(Review, "interactive", interactive)
    previous = signal.getsignal(signal.SIGTERM)
    code, _, _ = env.run(human=True)
    assert code == 143  # the signal ends the call, after the cleanup
    assert _lease_count(env) == 0
    assert list((env.state_home / "ticket-create" / "tmp").iterdir()) == []
    assert signal.getsignal(signal.SIGTERM) == previous


def test_a_signal_right_after_the_work_directory_is_made_leaves_none_behind(
    env: Env, monkeypatch: pytest.MonkeyPatch, guarded_sigterm: None
) -> None:
    env.seed()
    env.plan()
    create = Workdir.create

    def signalled(root: Path, draft: drafts.Draft) -> Workdir:
        made = create(root, draft)
        signal.raise_signal(signal.SIGTERM)  # between the directory and its owner
        return made

    monkeypatch.setattr(Workdir, "create", staticmethod(signalled))
    code, _, _ = env.run("--dry-run")
    assert code == 143
    assert list((env.state_home / "ticket-create" / "tmp").iterdir()) == []
