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
import shlex
import signal
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.test_hooks import PROBE
from ticket_create import drafts, links
from ticket_create.drafts import Link
from ticket_create.terminal import Tty

from .create_support import Env
from .support import load_sample
from .test_create_finish import (  # noqa: F401
    audit_records,
    guarded_signals,
    hook_payloads,
    lease_count,
    log_events,
)
from .test_create_write import answer_ok, approve, go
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
    plan: dict[str, Any] | None = None,
    out: Path | None = None,
    extra_config: dict[str, object] | None = None,
    **seed: Any,
) -> Env:
    extra: dict[str, object] = dict(extra_config or {})
    if out is not None:  # a post-create hook that records its payload under ``out``
        post = {"cmd": shlex.join([sys.executable, str(PROBE), str(out)])}
        extra["hooks"] = {**dict(extra.get("hooks") or {}), "post-create": [post]}  # type: ignore[call-overload]
    e = Env(tmp_path, extra_config=extra)
    e.env["PATH"] = str(install_fakes(tmp_path, e.scenario, ("ticketctl",)))
    e.seed(status=status, links=held, **seed)
    e.plan(plan, times=None)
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


def test_a_signal_before_the_first_link_only_write_names_the_unsaved_edit_links(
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
    real = links.read_others
    real_session = links.Session
    sessions: list[Any] = []
    reads: list[int] = []

    def session(*args: Any, **kw: Any) -> Any:
        sessions.append(real_session(*args, **kw))
        return sessions[-1]

    def read_others(*args: Any, **kw: Any) -> Any:
        reads.append(1)
        got = real(*args, **kw)
        if len(reads) == 2:  # the re-read right after the yes: a signal is remembered there
            sessions[0].call.pending_signal = signal.SIGINT
        return got

    monkeypatch.setattr(links, "Session", session)

    monkeypatch.setattr(links, "read_others", read_others)
    ended: list[Any] = []
    real_finished = links._finished  # pyright: ignore[reportPrivateUsage]

    def finished(s: Any, row: Any, end: Any, warnings: Any) -> Any:
        ended.append(end)
        return real_finished(s, row, end, warnings)

    monkeypatch.setattr(links, "_finished", finished)
    go(e, "--json", "--link", "Blocks:outward:PROJ-5")  # the exit is the signal's (130)
    assert len(ended) == 1 and ended[0].error is not None
    assert "not done: 1" in ended[0].error.message  # the edit's link, not the stored (empty) list
    assert link_writes(e) == [] and e.row().links == ()  # the edit was not saved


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
    code, out, _ = go(e, "--json")
    assert code == 12  # the write was sent: a partial, as in a full create
    err = json.loads(out)["error"]
    assert err["code"] == "partial"
    assert err["details"]["key"] == KEY and err["details"]["step"] == "link_add"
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


# --- the screen, on a pseudo-terminal -------------------------------------------------------------


def pty_env(tmp_path: Path, held: tuple[Link, ...] = (BLOCKS, RELATES), **kw: Any) -> Env:
    e = Env(tmp_path)
    e.env["PATH"] = str(install_fakes(tmp_path, e.scenario, ("ticketctl",)))
    e.seed(links=held)
    e.plan(times=None)
    version(e)
    for link in held:
        script_get(e, link.other, **kw)
    return e


def test_the_screen_shows_each_link_above_the_line_with_the_glossary_and_the_links_row(
    pty: Any, tmp_path: Path
) -> None:
    from .test_create_write import start

    e = pty_env(tmp_path, title="A <b>hostile</b> title \x1b[31m")
    s = start(pty, e)
    s.wait_for("Create this ticket? [y/N]")
    screen = s.screen
    assert "Blocks outward PROJ-1 (the new ticket is the source)" in screen
    assert "Relates inward PROJ-2 (the new ticket is the target)" in screen
    assert "outward: the new ticket is the source; inward: the new ticket is the target" in screen
    assert "Story: A <b>hostile</b> title" in screen  # provider text, above the line only
    assert "\x1b[31m" not in screen
    rows = screen.splitlines()
    facts = [r for r in rows if r.startswith(("links:", "fields:", "sprint", "origin:"))]
    assert "links: 2" in facts
    s.line("n")
    assert s.wait_exit() == 20
    assert [a for a in e.calls() if a[:2] == ["create", "--yes"]] == []  # nothing was written
    assert link_calls(e) == []  # and no link was planned before the ticket exists


def test_y_is_refused_while_a_link_item_is_cut_until_v_has_shown_it(
    pty: Any, tmp_path: Path
) -> None:
    from .test_create_write import start

    long_title = "\n".join(f"line {i} of a very long title of the other ticket" for i in range(40))
    e = pty_env(tmp_path, held=(BLOCKS,), title=long_title)
    answer_ok(e)
    script_plan(e, "PROJ-1")
    script_write_ok(e, "PROJ-1")
    s = start(pty, e, rows=19)
    s.wait_for("item(s) are cut")
    s.line("y")  # refused: a cut item has not been shown
    assert s.wait_exit() == 20
    assert [a for a in e.calls() if a[:2] == ["create", "--yes"]] == []
    assert link_calls(e) == []


def test_accept_with_links_names_them_in_the_prompt_and_writes_them_under_the_same_yes(
    pty: Any, tmp_path: Path
) -> None:
    from .create_support import plan_doc
    from .test_create_write import start

    e = Env(tmp_path)
    e.env["PATH"] = str(install_fakes(tmp_path, e.scenario, ("ticketctl",)))
    e.seed(links=(BLOCKS, RELATES))
    e.plan(plan_doc(steps=False, match="PROJ-7", description="Stored body"), times=None)
    version(e)
    for key in ("PROJ-1", "PROJ-2", "PROJ-7"):
        script_get(e, key)
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(e, other, kind=kind, direction=direction)
        script_write_ok(e, other)
    s = start(pty, e)
    s.wait_for("Type accept to record it and add them, anything else cancels:")
    assert "2 link(s) are added to it." in s.screen.replace("\n", "")  # the line wraps
    s.line("y")  # y is not accepted on this screen
    assert s.wait_exit() == 20
    assert link_calls(e) == []


def test_accept_with_links_runs_the_link_step_after_recording_the_ticket(
    pty: Any, tmp_path: Path
) -> None:
    from .create_support import plan_doc
    from .test_create_write import start

    e = Env(tmp_path)
    e.env["PATH"] = str(install_fakes(tmp_path, e.scenario, ("ticketctl",)))
    e.seed(links=(BLOCKS, RELATES))
    e.plan(plan_doc(steps=False, match="PROJ-7", description="Stored body"), times=None)
    version(e)
    for key in ("PROJ-1", "PROJ-2", "PROJ-7"):
        script_get(e, key)
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(e, other, kind=kind, direction=direction)
        script_write_ok(e, other)
    s = start(pty, e)
    s.wait_for("Type accept to record it and add them")
    s.line("accept")
    assert s.wait_exit() == 0
    row = e.row()
    assert row.created_key == "PROJ-7" and row.status == "created"
    assert [x.step for x in row.links] == ["done", "done"]
    assert [a[2] for a in link_writes(e)] == ["PROJ-7", "PROJ-7"]  # the existing ticket
    assert [a for a in e.calls() if a[:2] == ["create", "--yes"]] == []  # accept never creates


# --- signals in the write window -----------------------------------------------------------


def signal_in_first_link_write(monkeypatch: pytest.MonkeyPatch, signum: int) -> None:
    from ticket_create import ticketctl_client as tc

    real = tc.Client.link_add_write

    def write(self: tc.Client, *args: Any, **kw: Any) -> tc.LinkWrite:
        signal.raise_signal(signum)  # remembered, not raised: the signals are deferred
        return real(self, *args, **kw)

    monkeypatch.setattr(tc.Client, "link_add_write", write)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
def test_a_signal_in_a_link_write_starts_no_further_write_and_never_changes_the_exit(
    env: Env, monkeypatch: pytest.MonkeyPatch, signum: int
) -> None:
    answer_ok(env)
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(env, other, kind=kind, direction=direction)
        script_write_ok(env, other)
    signal_in_first_link_write(monkeypatch, signum)
    code, out, _ = go(env, "--json")
    assert code == 12, out  # the partial of the writes sent, never 130, 129 or 143
    assert json.loads(out)["error"]["code"] == "partial"
    assert len(link_writes(env)) == 1  # the second link was not started
    assert steps(env) == ["done", "pending"] and env.row().status == "links_failed"
    closed = [
        r for r in audit_records(env) if r["action"] == "link_add" and r["phase"] == "outcome"
    ]
    assert [r["result"]["outcome"] for r in closed] == ["done"]
    assert lease_count(env) == 0


def test_every_attempted_link_record_is_closed_even_when_the_audit_outcome_is_unknown(
    env: Env,
) -> None:
    answer_ok(env)
    script_plan(env, "PROJ-1")
    env.scenario.add(
        "ticketctl", match=["link", "add", "--yes", "--other=PROJ-1"], stdout="{", exit=1
    )
    code, _, _ = go(env, "--json")
    assert code == 12
    attempted = [r["attempt_id"] for r in audit_records(env) if r["phase"] == "attempted"]
    outcomes = [r["attempt_id"] for r in audit_records(env) if r["phase"] == "outcome"]
    assert sorted(attempted) == sorted(outcomes)


# --- --again --------------------------------------------------------------------------------------


def test_again_takes_the_calls_links_and_never_copies_a_done_link(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .create_support import KEY0, plan_doc

    e = failed_draft(tmp_path, pty_tty, monkeypatch, plan=plan_doc(key=f"{KEY0}:1"))
    script_get(e, "PROJ-9")
    answer_ok(e)
    script_plan(e, "PROJ-9", kind="Clones", direction="inward")
    script_write_ok(e, "PROJ-9")
    code, out, _ = go(e, "--json", "--again", "--link", "Clones:inward:PROJ-9")
    assert code == 0, out
    row = e.row()
    assert row.generation == 1 and row.status == "created"
    assert [(x.type, x.other, x.step) for x in row.links] == [("Clones", "PROJ-9", "done")]
    assert [a[2] for a in link_writes(e)] == [KEY]  # the new ticket, not the old one


def test_a_declined_again_leaves_the_stored_links_alone(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create.create import Cancelled, Review

    from .create_support import KEY0, plan_doc

    e = failed_draft(tmp_path, pty_tty, monkeypatch, plan=plan_doc(key=f"{KEY0}:1"))
    script_get(e, "PROJ-9")

    def decline(self: Review, tty: Tty) -> Cancelled:
        planned = self.plan()
        self.save_overrides()
        return Cancelled(planned)

    monkeypatch.setattr(Review, "interactive", decline)
    before = e.row().links
    code, _, _ = go(e, "--json", "--again", "--link", "Clones:inward:PROJ-9")
    assert code == 20
    after = e.row()
    assert after.links == before and after.generation == 0 and after.status == "links_failed"
    assert "links" not in after.overrides  # nothing of them is saved: T25 sets them, not T24


# --- the escalation question of `pre-link` ---------------------------------------------------


def escalating_write(e: Env, other: str, then_ok: bool = True) -> None:
    e.scenario.add(
        "ticketctl",
        match=["link", "add", "--yes", f"--other={other}"],
        forbid=["--override-escalation"],
        stdout_json=envelope(
            "escalated",
            details={
                "escalated_hooks": ["pre-link"],
                "hook_stderr": "needs a person",
                "decision_ids": ["dec-1"],
            },
        ),
        schema=ERR_SCHEMA,
        exit=13,
    )
    if then_ok:
        e.scenario.add(
            "ticketctl",
            match=["link", "add", "--yes", f"--other={other}", "--override-escalation"],
            stdout_json=load_sample("ticketctl", "link-add-ok"),
            schema=LINK_SCHEMA,
        )


def test_an_escalated_link_asks_one_question_naming_the_link_and_overrides_on_yes(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[list[str], str]] = []

    def ask(s: Any, items: Any, facts: Any, prompt: str) -> bool:
        asked.append(([f"{i.label}: {i.text}" for i in items], prompt))
        return True

    monkeypatch.setattr("ticket_create.sprint.ask", ask)
    answer_ok(env)
    script_plan(env, "PROJ-1")
    escalating_write(env, "PROJ-1")
    script_plan(env, "PROJ-2", kind="Relates", direction="inward")
    script_write_ok(env, "PROJ-2")
    code, out, _ = go(env, "--json")
    assert code == 0, out
    [(items, prompt)] = asked
    assert prompt == "A hook asked for review. Override and create? [y/N]"
    assert "link: 1 of 2 PROJ-1" in items and any(i.startswith("hooks:") for i in items)
    first, second = [
        a for a in link_writes(env) if a[-1] != "--other=PROJ-2" and "PROJ-1" in " ".join(a)
    ]
    assert "--override-escalation=ticketctl" not in first
    assert "--override-escalation=ticketctl" in second and "--decision-id=dec-1" in second
    attempted = [
        r for r in audit_records(env) if r["action"] == "link_add" and r["phase"] == "attempted"
    ]
    assert [r["inputs"]["override_escalation"] for r in attempted] == [None, "ticketctl", None]
    assert attempted[1]["decision_id"] == ["dec-1"]


def test_a_declined_link_escalation_is_a_failed_link_and_asks_once(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    monkeypatch.setattr(
        "ticket_create.sprint.ask", lambda s, items, facts, prompt: asked.append(prompt) and False
    )
    answer_ok(env)
    script_plan(env, "PROJ-1")
    escalating_write(env, "PROJ-1", then_ok=False)
    code, out, _ = go(env, "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "partial"
    assert len(asked) == 1 and len(link_writes(env)) == 1
    assert steps(env) == ["failed", "pending"]


# --- the sprint-only run goes on to the link-only run ----------------------------------------


def test_a_sprint_failed_draft_runs_the_sprint_then_the_links_with_their_own_question(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_create_sprint import add_ok, add_plan, open_sprint

    pending = (replace_step(BLOCKS, "pending"), replace_step(RELATES, "pending"))
    e = make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=pending,
        status="sprint_failed",
        created_key=KEY,
        created_url="https://tracker.example.test/browse/DEMO-4",
        sprint=drafts.Sprint(selector="open", step="failed"),
    )
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    for other, kind, direction in (
        ("PROJ-1", "Blocks", "outward"),
        ("PROJ-2", "Relates", "inward"),
    ):
        script_plan(e, other, kind=kind, direction=direction)
        script_write_ok(e, other)
    questions: list[str] = []

    def answer(tty: Any, prompt: str) -> str:
        questions.append(prompt)
        return "y"

    monkeypatch.setattr("ticket_create.sprint.read_answer", answer)
    code, out, _ = go(e, "--json")
    assert code == 0, out
    assert len(questions) == 2 and "sprint" in questions[0] and "link(s)" in questions[1]
    row = e.row()
    assert row.status == "created" and row.sprint.step == "done" and steps(e) == ["done", "done"]
    assert json.loads(out)["link_step"] == "done"


def test_a_failed_sprint_step_in_a_sprint_only_run_leaves_the_links_untouched(
    tmp_path: Path, pty_tty: Tty, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_create_sprint import add_fail, add_plan, open_sprint

    pending = (replace_step(BLOCKS, "pending"),)
    e = make_env(
        tmp_path,
        pty_tty,
        monkeypatch,
        held=pending,
        status="sprint_failed",
        created_key=KEY,
        created_url="https://tracker.example.test/browse/DEMO-4",
        sprint=drafts.Sprint(selector="open", step="failed"),
    )
    open_sprint(e)
    add_plan(e)
    add_fail(e, 12, "rejected")
    yes(monkeypatch)
    code, out, _ = go(e, "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "lower_failed"
    assert link_calls(e) == [] and steps(e) == ["pending"]
    assert e.row().status == "sprint_failed"


# --- show, list, the previous block, the skill, the lease ---------------------------------


def test_show_prints_one_line_per_link_sanitized_and_the_count(world: Any) -> None:
    from tests.manage_support import did

    d = world.draft(1, "links_failed", title="A title")
    drafts.update_draft(
        world.store.conn,
        d,
        {"links": (replace_step(BLOCKS, "done"), replace_step(RELATES, "failed"))},
    )
    code, out, _ = world.run("show", d)
    assert code == 0
    assert "link 1: Blocks outward PROJ-1 done" in out
    assert "link 2: Relates inward PROJ-2 failed" in out
    assert "links: 1 done of 2" in out
    assert did(1) == d


def test_show_never_prints_a_hostile_stored_link_type(world: Any) -> None:
    """The writer refuses a type with a right-to-left override, so the row is made by hand: the
    reader refuses it too (an unreadable row), and nothing hostile is printed."""
    d = world.draft(1, "links_failed", title="A title")
    hostile = [{"type": "Blo\u202ecks", "direction": "outward", "other": "PROJ-1", "step": "done"}]
    world.store.conn.execute("UPDATE drafts SET links = ?", (json.dumps(hostile),))
    world.store.conn.commit()
    code, out, err = world.run("show", d)
    assert "\u202e" not in out + err
    assert code == 1 and out == ""
    assert "unreadable links" in err


def test_list_selects_a_links_failed_draft_by_status(world: Any) -> None:
    d = world.draft(1, "links_failed", title="One")
    world.draft(2, "ready", title="Two")
    code, doc, _ = world.run("list", "--status", "links_failed", schema="cli/list.json")
    assert code == 0 and [r["draft_id"] for r in doc["drafts"]] == [d]
    assert doc["drafts"][0]["status"] == "links_failed"


def test_a_new_session_gets_the_stored_links_in_the_previous_block() -> None:
    from ticket_create import draft_continue

    from .create_support import draft

    text = draft_continue._previous_text(draft(links=(BLOCKS,)))  # pyright: ignore[reportPrivateUsage]
    assert json.loads(text)["links"] == [
        {"type": "Blocks", "direction": "outward", "other": "PROJ-1"}
    ]  # no step: the session is told what to propose, not what was written


def test_the_bundled_skill_documents_the_links_key() -> None:
    skill = (Path(__file__).parent.parent / "plugin/skills/draft-ticket/SKILL.md").read_text()
    assert "`links`: optional, at most 5 objects" in skill
    assert '"direction": "outward"' in skill and "never a URL" in skill


def test_a_stale_lease_before_a_link_write_sends_nothing_and_closes_the_record_unsent(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create.lease import Lease

    answer_ok(env)
    script_plan(env, "PROJ-1")
    script_write_ok(env, "PROJ-1")
    calls = {"n": 0}
    real = Lease.check_fresh

    def check(self: Lease) -> None:
        calls["n"] += 1
        if calls["n"] >= 2:  # the first call is T10's, the second is the link write's
            raise RuntimeError("the lease is stale")
        real(self)

    monkeypatch.setattr(Lease, "check_fresh", check)
    code, out, _ = go(env, "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "partial"
    assert link_writes(env) == []  # nothing was sent
    [closed] = [
        r for r in audit_records(env) if r["action"] == "link_add" and r["phase"] == "outcome"
    ]
    assert closed["result"] == {"outcome": "failed", "code": "not_sent"}
