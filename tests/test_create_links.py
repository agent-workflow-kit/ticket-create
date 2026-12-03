"""``create``'s link step and the link-only run (issue #50; Link step, T20 to T26).

The in-process tests stand in for the human (``Review.interactive`` returns ``Approved``; the
link-only screen's answer comes from a patched ``read_answer``) and run everything else for real:
the gate, the version check, the reads of the other tickets, the plan round and the writes against
the fake ``ticketctl``, the lease, the audit and log files and ``cli.main``'s output.
"""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ticket_create import drafts, links
from ticket_create.drafts import Link
from ticket_create.terminal import Tty

from .create_support import Env
from .support import load_sample
from .test_create_finish import audit_records, guarded_signals, lease_count, log_events  # noqa: F401
from .test_create_write import answer_ok, approve, go, writes
from .test_siblings import install_fakes
from .test_ticketctl_client import envelope

LINK_SCHEMA = "ticketctl/cli/link-add.json"
GET_SCHEMA = "ticketctl/cli/get.json"
ERR_SCHEMA = "ticketctl/cli/error.json"
KEY = load_sample("ticketctl", "create-ok")["key"]
BLOCKS = Link("Blocks", "outward", "PROJ-1")
RELATES = Link("Relates", "inward", "PROJ-2")


@pytest.fixture
def pty_tty() -> Iterator[Tty]:
    master, slave = os.openpty()
    tty = Tty(slave)
    try:
        yield tty
    finally:
        tty.close()
        os.close(master)


def get_doc(key: str, kind: str = "Story", title: str = "The other ticket") -> dict[str, Any]:
    doc = copy.deepcopy(load_sample("ticketctl", "get-single"))
    ticket = doc["tickets"][0]
    ticket.update({"key": key, "title": title, "type": {"name": kind, "subtask": False}})
    return doc


def script_get(e: Env, key: str, kind: str = "Story", title: str = "The other ticket") -> None:
    e.scenario.add(
        "ticketctl",
        match=["get", key],
        stdout_json=get_doc(key, kind, title),
        schema=GET_SCHEMA,
        times=None,
    )


def link_plan(
    other: str, *, kind: str = "Blocks", direction: str = "outward", sha: str = "4" * 64
) -> dict[str, Any]:
    doc = copy.deepcopy(load_sample("ticketctl", "link-add-dry-run"))
    doc["key"] = KEY
    doc["plan_sha256"] = sha
    doc["steps"] = [{"kind": "add_link", "link_type": kind, "direction": direction, "other": other}]
    doc["changes"] = [{"name": "links", "from": [], "to": f"{kind}: {KEY} to {other}"}]
    return doc


def script_plan(e: Env, other: str, *, times: int | None = 1, **kw: Any) -> None:
    e.scenario.add(
        "ticketctl",
        match=["link", "add", "--dry-run", f"--other={other}"],
        stdout_json=link_plan(other, **kw),
        schema=LINK_SCHEMA,
        times=times,
    )


def script_write_ok(e: Env, other: str, *, times: int | None = 1) -> None:
    e.scenario.add(
        "ticketctl",
        match=["link", "add", "--yes", f"--other={other}"],
        stdout_json=load_sample("ticketctl", "link-add-ok"),
        schema=LINK_SCHEMA,
        times=times,
    )


def script_write_fail(
    e: Env, other: str, exit: int, code: str, *, reason: str | None = None, unknown: bool = False
) -> None:
    e.scenario.add(
        "ticketctl",
        match=["link", "add", "--yes", f"--other={other}"],
        stdout_json=envelope(code, reason=reason, outcome_unknown=unknown),
        schema=ERR_SCHEMA,
        exit=exit,
    )


def link_calls(e: Env) -> list[list[str]]:
    return [a for a in e.calls() if a[:2] == ["link", "add"]]


def link_writes(e: Env) -> list[list[str]]:
    return [a for a in link_calls(e) if "--yes" in a]


def version(e: Env, text: str = "ticketctl 0.42.2\n") -> None:
    e.scenario.add("ticketctl", match=["--version"], stdout=text, times=None)


def make_env(
    tmp_path: Path,
    pty_tty: Tty,
    monkeypatch: pytest.MonkeyPatch,
    *,
    held: tuple[Link, ...] = (BLOCKS, RELATES),
    status: str = "ready",
    ticketctl_version: str = "ticketctl 0.42.2\n",
    gets: bool = True,
    **seed: Any,
) -> Env:
    e = Env(tmp_path)
    e.env["PATH"] = str(install_fakes(tmp_path, e.scenario, ("ticketctl",)))
    e.seed(status=status, links=held, **seed)
    e.plan(times=None)
    version(e, ticketctl_version)
    for link in held if gets else ():
        script_get(e, link.other)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)
    return e


@pytest.fixture
def env(tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch) -> Env:
    return make_env(tmp_path, pty_tty, monkeypatch)


def steps(e: Env) -> list[str]:
    return [link.step for link in e.row().links]


# --- the flag and the stored list ---------------------------------------------------------------


def test_the_flag_grammar_is_three_parts_with_a_closed_direction_and_an_upper_case_key() -> None:
    from ticket_create import grammars

    assert grammars.link_flag("Blocks:outward:PROJ-1") == ("Blocks", "outward", "PROJ-1")
    assert grammars.link_flag("") is None
    for bad in (
        "Blocks:outward",  # two parts
        "Blocks:outward:PROJ-1:x",  # four
        "Blocks:sideways:PROJ-1",  # a direction
        "Blocks:outward:proj-1",  # a lower-case key
        "Blocks:outward:https://x.example/PROJ-1",  # a URL
        ":outward:PROJ-1",  # no type
        "-x:outward:PROJ-1",  # a leading dash
        "Blo:cks:outward:PROJ-1",  # a colon in the type
        "Blocks:outward:PROJ-1\n",  # a trailing newline
        "Blocks\n:outward:PROJ-1",
    ):
        with pytest.raises(Exception):  # noqa: B017, PT011 - argparse's ArgumentTypeError
            grammars.link_flag(bad)


def test_merge_keeps_a_done_link_and_replaces_the_rest() -> None:
    stored = (replace_step(BLOCKS, "done"), replace_step(RELATES, "failed"))
    merged = links.merge(
        stored, [Link("RELATES", "inward", "PROJ-2"), Link("Clones", "inward", "PROJ-9")]
    )
    assert [(x.type, x.step) for x in merged] == [
        ("Blocks", "done"),
        ("Relates", "failed"),  # the same link (type case-insensitive): the stored one stays
        ("Clones", "none"),
    ]
    assert links.merge(stored, [BLOCKS]) == (stored[0],)  # a repeat of a done link is no new link
    assert links.merge(stored, []) == (stored[0],)  # '' drops what is not done


def test_more_than_five_links_are_refused() -> None:
    many = [Link("T", "inward", f"PROJ-{n}") for n in range(1, 7)]
    with pytest.raises(Exception, match="at most"):
        links.merge((), many)
    with pytest.raises(Exception, match="at most"):
        links.from_flags([(x.type, x.direction, x.other) for x in many])


def test_an_empty_flag_is_given_alone() -> None:
    assert links.from_flags([None]) == ()
    with pytest.raises(Exception, match="alone"):
        links.from_flags([None, ("T", "inward", "PROJ-1")])


def replace_step(link: Link, step: str) -> Link:
    return Link(link.type, link.direction, link.other, step)


def test_the_plan_check_compares_the_canonical_type_after_case_folding() -> None:
    from ticket_create import ticketctl_client as tc

    def plan(**step: Any) -> tc.LinkPlan:
        base = {
            "kind": "add_link",
            "link_type": "BLOCKS",
            "direction": "outward",
            "other": "PROJ-1",
        }
        doc = link_plan("PROJ-1")
        doc["steps"] = [{**base, **step}]
        return tc.LinkPlan(tc._plan(doc, need_description=False, action="link_add"), None)  # pyright: ignore[reportPrivateUsage]

    assert links.check_plan(plan(), BLOCKS) is None  # the case of the type differs: fine
    assert links.check_plan(plan(link_type="Relates"), BLOCKS) is not None
    assert links.check_plan(plan(direction="inward"), BLOCKS) is not None
    assert links.check_plan(plan(other="PROJ-9"), BLOCKS) is not None
    assert links.check_plan(plan(kind="remove_link"), BLOCKS) is not None


# --- a full create ------------------------------------------------------------------------------


def test_a_create_writes_each_link_after_the_ticket_with_an_audit_pair_each(env: Env) -> None:
    answer_ok(env)
    for other in ("PROJ-1", "PROJ-2"):
        script_plan(
            env,
            other,
            kind="Blocks" if other == "PROJ-1" else "Relates",
            direction="outward" if other == "PROJ-1" else "inward",
        )
        script_write_ok(env, other)
    code, out, _ = go(env, "--json")
    assert code == 0, out
    doc = json.loads(out)
    assert doc["link_step"] == "done"
    assert [x["step"] for x in doc["links"]] == ["done", "done"]
    assert doc["draft"]["status"] == "created"
    calls = env.calls()
    first_link = next(i for i, a in enumerate(calls) if a[:2] == ["link", "add"])
    assert [a[:2] for a in calls[:first_link]].count(["create", "--yes"]) == 1  # ticket first
    for write in link_writes(env):
        assert write[2] == KEY
        assert write[3] == "--yes" or "--yes" in write
        assert any(a.startswith("--type=") for a in write)
        assert any(a.startswith("--direction=") for a in write)
        assert any(a.startswith("--expect-plan=") for a in write)
    assert len(link_writes(env)) == 2
    records = audit_records(env)
    attempted = [r for r in records if r["phase"] == "attempted" and r["action"] == "link_add"]
    outcome = [r for r in records if r["phase"] == "outcome" and r["action"] == "link_add"]
    assert [r["inputs"]["link"]["n"] for r in attempted] == [1, 2]
    assert [r["attempt_id"] for r in attempted] == [r["attempt_id"] for r in outcome]
    assert [r["result"]["outcome"] for r in outcome] == ["done", "done"]
    raw = (Path(env.state_home) / "ticket-create" / "audit.jsonl").read_text()
    assert "Blocks" not in raw and "Relates" not in raw  # only the type's hash is recorded
    assert lease_count(env) == 0


def test_the_link_step_runs_after_the_sprint_step_and_never_after_a_failed_one(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_create_sprint import add_fail, add_plan, open_sprint

    e = make_env(tmp_path, pty_tty, monkeypatch, sprint=drafts.Sprint(selector="open"))
    open_sprint(e)
    add_plan(e)
    add_fail(e, 12, "rejected")
    answer_ok(e)
    code, out, _ = go(e, "--json")
    assert code == 12
    doc = json.loads(out)
    assert doc["error"]["code"] == "partial" and doc["error"]["details"]["step"] == "sprint_add"
    assert link_calls(e) == []  # a failed sprint step leaves every link pending, no link add
    assert steps(e) == ["pending", "pending"]
    assert e.row().status == "sprint_failed"


def test_a_failed_link_stops_the_step_and_names_the_links_done(env: Env) -> None:
    answer_ok(env)
    script_plan(env, "PROJ-1")
    script_write_ok(env, "PROJ-1")
    env.scenario.add(
        "ticketctl",
        match=["link", "add", "--dry-run", "--other=PROJ-2"],
        stdout_json=envelope(
            "invalid_request", reason="invalid_value", details={"candidates": ["Blocks", "Cloners"]}
        ),
        schema=ERR_SCHEMA,
        exit=22,
    )
    code, out, _ = go(env, "--json")
    assert code == 12
    doc = json.loads(out)
    assert doc["error"]["code"] == "partial"
    assert doc["error"]["details"]["step"] == "link_dry_run"
    assert doc["error"]["details"]["candidates"] == ["Blocks", "Cloners"]
    assert "Relates" not in doc["error"]["message"]  # the stored type is never echoed
    assert doc["link_step"] == "failed"
    assert steps(env) == ["done", "failed"]
    assert env.row().status == "links_failed"
    outcomes = [r for r in audit_records(env) if r["action"] == "link_add"]
    assert len(outcomes) == 2  # only link 1 reached a write: its pair, and none for the dry-run
    assert [r["phase"] for r in outcomes] == ["attempted", "outcome"]


def test_an_unknown_outcome_is_never_sent_again(env: Env) -> None:
    answer_ok(env)
    script_plan(env, "PROJ-1")
    script_write_fail(env, "PROJ-1", 12, "provider_changed", unknown=True)
    code, out, _ = go(env, "--json")
    assert code == 12
    assert json.loads(out)["error"]["code"] == "partial"
    assert len(link_writes(env)) == 1  # one write, and link 2 never started
    assert steps(env) == ["failed", "pending"]
    [closed] = [
        r for r in audit_records(env) if r["action"] == "link_add" and r["phase"] == "outcome"
    ]
    assert closed["result"]["outcome"] == "unknown" and "code" not in closed["result"]


def test_a_definite_refusal_is_a_failed_link_with_its_code(env: Env) -> None:
    answer_ok(env)
    script_plan(env, "PROJ-1")
    script_write_fail(env, "PROJ-1", 22, "invalid_request", reason="invalid_value")
    code, out, _ = go(env, "--json")
    assert code == 12
    [closed] = [
        r for r in audit_records(env) if r["action"] == "link_add" and r["phase"] == "outcome"
    ]
    assert closed["result"] == {"outcome": "failed", "code": "link_invalid"}
    assert steps(env) == ["failed", "pending"]


def test_a_plan_that_differs_from_the_draft_sends_nothing(env: Env) -> None:
    answer_ok(env)
    script_plan(env, "PROJ-1", direction="inward")  # the draft says outward
    code, out, _ = go(env, "--json")
    assert code == 12
    assert json.loads(out)["error"]["details"]["step"] == "link_dry_run"
    assert link_writes(env) == []
    assert [r for r in audit_records(env) if r["action"] == "link_add"] == []
    assert steps(env) == ["failed", "pending"]


def test_an_other_ticket_that_changed_since_the_screen_is_not_written(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path, pty_tty, monkeypatch, held=(BLOCKS,), gets=False)
    # the screen reads one title; the re-read right before the write finds another
    e.scenario.add(
        "ticketctl",
        match=["get", "PROJ-1"],
        stdout_json=get_doc("PROJ-1", title="Old"),
        schema=GET_SCHEMA,
    )
    e.scenario.add(
        "ticketctl",
        match=["get", "PROJ-1"],
        stdout_json=get_doc("PROJ-1", title="New"),
        schema=GET_SCHEMA,
        times=None,
    )
    answer_ok(e)
    code, out, _ = go(e, "--json")
    assert code == 12
    assert json.loads(out)["error"]["details"]["step"] == "link_dry_run"
    assert link_calls(e) == []  # nothing was planned or sent for the changed ticket
    assert [r for r in audit_records(e) if r["action"] == "link_add"] == []
    assert steps(e) == ["failed"] and e.row().status == "links_failed"


def test_an_unchanged_plan_is_done_with_no_write_and_no_audit_pair(env: Env) -> None:
    answer_ok(env)
    for other in ("PROJ-1", "PROJ-2"):
        env.scenario.add(
            "ticketctl",
            match=["link", "add", "--dry-run", f"--other={other}"],
            stdout_json=load_sample("ticketctl", "link-add-unchanged-dry-run"),
            schema=LINK_SCHEMA,
        )
    code, out, _ = go(env, "--json")
    assert code == 0
    assert steps(env) == ["done", "done"] and env.row().status == "created"
    assert link_writes(env) == []
    assert [r for r in audit_records(env) if r["action"] == "link_add"] == []


def test_link_remove_is_never_built() -> None:
    root = Path(__file__).parent.parent / "src" / "ticket_create"
    for path in root.glob("*.py"):
        text = path.read_text()
        assert not re.search(r"[\"']remove[\"']", text), path.name
        assert "link_remove" not in text.replace("`link_remove`", ""), path.name
        assert "link remove" not in re.sub(r"``link remove``|never[^\n]*link remove", "", text), (
            path.name
        )


# --- the version gate ---------------------------------------------------------------------------


def test_a_draft_with_links_and_an_old_ticketctl_exits_12_tool_too_old(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path, pty_tty, monkeypatch, ticketctl_version="ticketctl 0.36.9\n")
    for flags in ((), ("--dry-run",)):
        code, out, _ = go(e, "--json", *flags)
        assert code == 12
        err = json.loads(out)["error"]
        assert err["code"] == "tool_too_old" and err["details"]["minimum"] == "0.37.0"
    assert [a for a in e.calls() if a[0] == "create"] == []  # nothing planned, nothing written


def test_a_draft_without_links_never_checks_the_version(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path, pty_tty, monkeypatch, held=())
    answer_ok(e)
    assert go(e)[0] == 0
    assert [a for a in e.calls() if a == ["--version"]] == []


# --- the screen state ---------------------------------------------------------------------------


def test_a_missing_other_ticket_is_the_blocked_state_link_not_found(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path, pty_tty, monkeypatch, held=(BLOCKS,), gets=False)
    e.scenario.add(
        "ticketctl",
        match=["get", "PROJ-1"],
        stdout_json=envelope("not_found"),
        schema=ERR_SCHEMA,
        exit=10,
        times=None,
    )
    code, out, _ = go(e, "--json", "--dry-run")
    assert code == 22
    doc = json.loads(out)
    assert (
        doc["plan"]["state"] == "blocked" and doc["plan"]["blocked"]["reason"] == "link_not_found"
    )
    assert [a for a in e.calls() if a[:2] == ["create", "--yes"]] == []


def test_the_dry_run_shows_the_links_and_the_cross_project_warning(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Link("Relates", "inward", "OTHER-2")
    e = make_env(tmp_path, pty_tty, monkeypatch, held=(BLOCKS, other))
    code, out, _ = go(e, "--json", "--dry-run")
    assert code == 0
    doc = json.loads(out)
    assert [x["n"] for x in doc["plan"]["links"]] == [1, 2]
    assert all(x["plan_sha256"] is None and x["phrase"] is None for x in doc["plan"]["links"])
    assert doc["plan"]["links"][1]["other_ticket"] == {"type": "Story", "title": "The other ticket"}
    assert {"code": "link_cross_project", "message": "link 2"} in doc["warnings"]
    code, text, _ = go(e, "--dry-run")
    assert "links: 2" in text


def test_a_dry_run_without_links_has_no_links_row(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path, pty_tty, monkeypatch, held=())
    code, text, _ = go(e, "--dry-run")
    assert code == 0 and "links:" not in text.replace("labels:", "")


# --- the link-only run --------------------------------------------------------------------------


def yes(monkeypatch: pytest.MonkeyPatch, answer: str = "y") -> None:
    monkeypatch.setattr("ticket_create.sprint.read_answer", lambda tty, prompt: answer)


def failed_draft(tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch, **kw: Any) -> Env:
    held = (replace_step(BLOCKS, "done"), replace_step(RELATES, "failed"))
    return make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=held,
        status="links_failed",
        created_key=KEY,
        created_url="https://tracker.example.test/browse/DEMO-4",
        **kw,
    )


def test_a_links_failed_draft_runs_only_the_links_that_are_not_done(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    script_write_ok(e, "PROJ-2")
    yes(monkeypatch)
    code, out, _ = go(e, "--json")
    assert code == 0, out
    assert len(link_writes(e)) == 1 and link_writes(e)[0][-1] != ""
    assert [a for a in e.calls() if a[:2] == ["create", "--yes"]] == []  # no second ticket
    assert e.row().status == "created" and steps(e) == ["done", "done"]
    assert json.loads(out)["link_step"] == "done"
    assert lease_count(e) == 0


def test_declining_the_link_only_run_saves_nothing_and_writes_nothing(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    yes(monkeypatch, "n")
    before = e.row()
    code, _, _ = go(e, "--json")
    assert code == 20
    assert link_writes(e) == [] and e.row() == before
    assert [r for r in audit_records(e) if r["action"] == "link_add"] == []


def test_a_link_flag_on_a_created_draft_is_a_link_only_run_that_saves_after_the_yes(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=(),
        status="created",
        created_key=KEY,
        created_url="https://tracker.example.test/browse/DEMO-4",
    )
    script_get(e, "PROJ-5")
    script_plan(e, "PROJ-5")
    script_write_ok(e, "PROJ-5")
    yes(monkeypatch)
    code, out, _ = go(e, "--json", "--link", "Blocks:outward:PROJ-5")
    assert code == 0, out
    assert [x.other for x in e.row().links] == ["PROJ-5"] and steps(e) == ["done"]
    assert "links" in e.row().overrides


def test_the_link_only_run_takes_no_other_flag(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    code, out, _ = go(e, "--json", "--type", "Bug")
    assert code == 2 and json.loads(out)["error"]["reason"] == "invalid_combination"


def test_a_link_only_dry_run_takes_no_lease_and_prints_the_links(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward")
    code, out, _ = go(e, "--dry-run")
    assert code == 0 and out.startswith("state: links_only") and "link: " in out
    assert link_writes(e) == [] and lease_count(e) == 0


def test_a_stale_ticket_in_a_link_only_run_fails_the_link_without_a_new_plan(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward", times=None)
    script_write_fail(e, "PROJ-2", 20, "stale_ticket", reason="stale_ticket")
    yes(monkeypatch)
    code, _, _ = go(e, "--json")
    assert code != 0
    assert len(link_writes(e)) == 1
    assert len([a for a in link_calls(e) if "--dry-run" in a]) == 1  # no re-plan after the screen
    assert steps(e)[1] == "failed"


# --- the log ----------------------------------------------------------------------------------


def test_the_log_records_the_lower_calls_and_the_state_changes_of_the_link_step(env: Env) -> None:
    answer_ok(env)
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(env, other, kind=kind, direction=direction)
        script_write_ok(env, other)
    assert go(env)[0] == 0
    calls = [e for e in log_events(env, "lower_call") if e.get("call") == "link_add"]
    assert len(calls) == 2 and all(c["tool"] == "ticketctl" for c in calls)
    reasons = [e["reason"] for e in log_events(env, "draft_state")]
    assert "links_done" in reasons


def test_the_post_create_payload_counts_links_and_names_none() -> None:
    from ticket_create.finish import CreateCall

    call = CreateCall(actor="human:tester", decision_ids=())
    call.links_total, call.links_done, call.link_ran, call.link_step = 3, 1, True, "failed"
    fields = call.post_create_fields()
    assert fields["link_step"] == "failed" and fields["link_counts"] == {"total": 3, "done": 1}
    assert call.post_create_result() == "partial"
    assert "Blocks" not in json.dumps(fields)


# --- the golden files (rendered by the real command) ---------------------------------------------

LINK_GOLDENS = ("dry-run-links", "write-created-links", "write-links-partial", "links-only-done")
STAMP = "2026-01-02T03:04:05.123456Z"


def settle(doc: dict[str, Any]) -> dict[str, Any]:
    """The random and clock-bound members of a result, fixed for the golden file."""
    for a in doc["draft"]["attempts"]:
        a.update(attempt_id="A" * 22, started_at=STAMP)
    if isinstance(doc.get("attempt"), dict):
        doc["attempt"].update(attempt_id="A" * 22, started_at=STAMP)
    return doc


def test_the_dry_run_with_links_golden(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests import golden

    e = make_env(
        tmp_path, pty_tty, monkeypatch, held=(BLOCKS, Link("Relates", "inward", "OTHER-2"))
    )
    code, out, _ = go(e, "--json", "--dry-run")
    assert code == 0 and out.isascii()
    golden.assert_golden("cli", "create", "dry-run-links", json.loads(out))


def test_the_created_with_links_golden(env: Env) -> None:
    from tests import golden

    answer_ok(env)
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(env, other, kind=kind, direction=direction, sha="2" * 64)
        script_write_ok(env, other)
    code, out, _ = go(env, "--json")
    assert code == 0 and out.isascii()
    doc = settle(json.loads(out))
    assert [x["plan_sha256"] for x in doc["plan"]["links"]] == ["2" * 64, "2" * 64]
    golden.assert_golden("cli", "create", "write-created-links", doc)


def test_the_partial_with_links_golden(env: Env) -> None:
    from tests import golden

    answer_ok(env)
    script_plan(env, "PROJ-1", sha="2" * 64)
    script_write_ok(env, "PROJ-1")
    env.scenario.add(
        "ticketctl",
        match=["link", "add", "--dry-run", "--other=PROJ-2"],
        stdout_json=envelope(
            "invalid_request", reason="invalid_value", details={"candidates": ["Blocks", "Cloners"]}
        ),
        schema=ERR_SCHEMA,
        exit=22,
    )
    code, out, _ = go(env, "--json")
    assert code == 12 and out.isascii()
    golden.assert_golden("cli", "create", "write-links-partial", settle(json.loads(out)))


def test_the_link_only_done_golden(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests import golden

    e = failed_draft(tmp_path, pty_tty, monkeypatch)
    script_plan(e, "PROJ-2", kind="Relates", direction="inward", sha="3" * 64)
    script_write_ok(e, "PROJ-2")
    yes(monkeypatch)
    code, out, _ = go(e, "--json")
    assert code == 0 and out.isascii()
    golden.assert_golden("cli", "create", "links-only-done", settle(json.loads(out)))
