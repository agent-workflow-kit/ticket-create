"""The ``pre-create`` hook (issue #51; D-39; Hooks and Create order step 5a).

The runner and payload tests use ``tests/hook_probe.py`` through ``HookRunner``. The create tests
run the real command in this process with the human's ``y`` stood in (as ``test_create_write``
does), or on a pseudo-terminal where the second question or a signal needs one. Every hook is the
probe run by the interpreter of the tests, so no test reaches the ambient ``PATH``.
"""

from __future__ import annotations

import json
import shlex
import signal
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from ticket_create import create, drafts, hooks, lease, log
from ticket_create.config import Hook, Hooks
from ticket_create.create import Cancelled, Review
from ticket_create.errors import CliError
from ticket_create.terminal import Tty

from .create_support import D0, KEY0, Env, plan_doc
from .test_create_accept import EXISTING, answer_get, choose_accept
from .test_create_accept import seed as seed_attempts
from .test_create_finish import (
    assert_clean,
    audit_records,
    guarded_signals,  # noqa: F401 - autouse
    log_events,
    pairs,
)
from .test_create_sprint import add_ok, add_plan, answers, open_sprint
from .test_create_write import (
    OVERRIDE,
    Pty,
    answer_ok,
    approve,
    attempts,
    escalated_env,
    go,
    pty_tty,  # noqa: F401 - fixture
    say_yes_to_the_plan,
    start,
    tap,
    writes,
)
from .test_hooks import wait_dead

PROBE = Path(__file__).parent / "hook_probe.py"
DRAFT = D0
SHA = "a" * 64

FIELDS: dict[str, Any] = {
    "origin": "interactive",
    "site": "main",
    "project": "PROJ",
    "type": "Task",
    "generation": 0,
    "again": False,
    "attempt_count": 0,
    "prior_outcomes": [],
    "plan_sha256": SHA,
    "dedupe_key": f"ticket-create:{DRAFT}",
    "overrides": [],
    "warnings": [],
    "sprint_requested": False,
    "actor": "human:tester",
}


def probe_cmd(out: Path, *opts: str) -> str:
    return shlex.join([sys.executable, str(PROBE), str(out), *opts])


def runs(out: Path) -> list[dict[str, Any]]:
    files = sorted(out.glob("*.json"), key=lambda p: int(p.stem))
    found: list[dict[str, Any]] = []
    for path in files:
        try:
            found.append(json.loads(path.read_text()))
        except ValueError:
            continue  # the probe is still writing this file; a later call sees it whole
    return found


@pytest.fixture
def out(tmp_path: Path) -> Path:
    d = tmp_path / "probe"
    d.mkdir()
    return d


@pytest.fixture
def writer(tmp_path: Path) -> log.LogWriter:
    (tmp_path / "state").mkdir()
    return log.open_log(tmp_path / "state")


def runner(writer: log.LogWriter, *pre_create: Hook, pre_draft: tuple[Hook, ...] = ()) -> Any:
    return hooks.HookRunner(
        Hooks(pre_draft=pre_draft, pre_create=pre_create),
        env={"PATH": ""},
        credential_env=(),
        logger=writer,
    )


# --- the payload ---------------------------------------------------------------------------


def test_the_payload_validates_against_its_schema_and_carries_an_event_id() -> None:
    payload = hooks.build_payload("pre-create", DRAFT, FIELDS)
    golden.validator("hooks/pre-create.json").validate(payload)
    assert payload["hook"] == "pre-create" and payload["object_id"] == DRAFT
    assert payload["event_id"].startswith("ev-")
    assert payload["reads_third_party"] is False and payload["tainted"] is False
    assert payload["tool"] == "ticket-create"


@pytest.mark.parametrize(
    "extra",
    ["title", "body", "notes", "fields", "labels", "parent", "assignee", "run_token", "repo"],
)
def test_the_payload_refuses_ticket_text_and_any_key_outside_its_table(extra: str) -> None:
    with pytest.raises(ValueError):
        hooks.build_payload("pre-create", DRAFT, {**FIELDS, extra: "x"})


def test_the_payload_refuses_a_missing_field() -> None:
    with pytest.raises(ValueError):
        hooks.build_payload("pre-create", DRAFT, {k: v for k, v in FIELDS.items() if k != "actor"})


def test_the_schema_rejects_ticket_text_a_token_and_taint() -> None:
    check = golden.validator("hooks/pre-create.json")
    good = hooks.build_payload("pre-create", DRAFT, FIELDS)
    check.validate(good)
    for bad in (
        {**good, "title": "text"},
        {**good, "run_token": "a" * 32},
        {**good, "tainted": True},
        {**good, "prior_outcomes": ["bogus"]},
        {**good, "overrides": ["bogus"]},
        {**good, "prior_outcomes": ["failed"] * 17},
        {**good, "plan_sha256": "xyz"},
        {k: v for k, v in good.items() if k != "plan_sha256"},
    ):
        assert not check.is_valid(bad)


def test_payload_strings_pass_the_sanitizer() -> None:
    payload = hooks.build_payload("pre-create", DRAFT, {**FIELDS, "actor": "human:a\x1b[31mb‮c"})
    assert "\x1b" not in payload["actor"] and "‮" not in payload["actor"]


# --- the runner ----------------------------------------------------------------------------


def hook(out: Path, *opts: str, timeout: float = 30) -> Hook:
    return Hook(cmd=probe_cmd(out, *opts), timeout_s=timeout)


def test_the_hook_gets_the_payload_and_the_three_variables(
    out: Path, writer: log.LogWriter
) -> None:
    with runner(writer, hook(out)) as r:
        assert r.pre("pre-create", DRAFT, FIELDS) == ()
    [rec] = runs(out)
    assert rec["hook_vars"] == {
        "TICKET_CREATE_HOOK": "pre-create",
        "TICKET_CREATE_ID": DRAFT,
        "TICKET_CREATE_OBJECT_TYPE": "draft",
    }
    golden.validator("hooks/pre-create.json").validate(json.loads(rec["stdin"]))


def test_the_hook_lists_are_separate(out: Path, writer: log.LogWriter) -> None:
    with runner(writer, hook(out), pre_draft=(hook(out, "exit=9"),)) as r:
        r.pre("pre-create", DRAFT, FIELDS)  # the pre-draft hook would veto
    assert len(runs(out)) == 1


@pytest.mark.parametrize("code", [1, 2, 11, 12, 14, 127])
def test_any_exit_but_0_and_13_vetoes_and_later_hooks_do_not_run(
    out: Path, writer: log.LogWriter, code: int
) -> None:
    with runner(writer, hook(out, f"exit={code}"), hook(out)) as r:
        with pytest.raises(CliError) as caught:
            r.pre("pre-create", DRAFT, FIELDS)
    assert (caught.value.code, caught.value.exit_code) == ("vetoed", 11)
    assert caught.value.details["hook"] == "pre-create"
    assert "lower_error" not in caught.value.details
    assert len(runs(out)) == 1


def test_exit_13_escalates_after_the_remaining_hooks_and_a_veto_wins(
    out: Path, writer: log.LogWriter
) -> None:
    with runner(writer, hook(out, "exit=13"), hook(out)) as r:
        with pytest.raises(CliError) as caught:
            r.pre("pre-create", DRAFT, FIELDS)
    assert (caught.value.code, caught.value.exit_code) == ("escalated", 13)
    assert caught.value.details["hook"] == "pre-create" and len(runs(out)) == 2
    with runner(writer, hook(out, "exit=13"), hook(out, "exit=1")) as r:
        with pytest.raises(CliError) as caught:
            r.pre("pre-create", DRAFT, FIELDS)
    assert caught.value.code == "vetoed"


def test_the_decision_ids_of_stdout_are_returned_as_for_pre_draft(
    out: Path, writer: log.LogWriter
) -> None:
    with runner(writer, hook(out, 'stdout={"decision_id": ["d-1", "d-2"]}')) as r:
        assert r.pre("pre-create", DRAFT, FIELDS) == ("d-1", "d-2")


def test_the_reason_is_sanitized_and_bounded(out: Path, writer: log.LogWriter) -> None:
    with runner(
        writer, hook(out, "exit=1", "stderr=\\x1b[31mred\\x1b]0;t\\x07 " + "A" * 9000)
    ) as r:
        with pytest.raises(CliError) as caught:
            r.pre("pre-create", DRAFT, FIELDS)
    reason = caught.value.details["hook_stderr"]
    assert "\x1b" not in reason and "\x07" not in reason and len(reason) <= hooks.MAX_REASON


def test_a_reason_cut_for_length_ends_with_the_cut_marker(out: Path, writer: log.LogWriter) -> None:
    with runner(writer, hook(out, "exit=1", "stderr=" + "a" * 1500 + " TAIL")) as r:
        with pytest.raises(CliError) as caught:
            r.pre("pre-create", DRAFT, FIELDS)
    reason = caught.value.details["hook_stderr"]
    assert reason.endswith("<...>") and "TAIL" not in reason and len(reason) <= hooks.MAX_REASON


def test_a_short_reason_has_no_cut_marker(out: Path, writer: log.LogWriter) -> None:
    with runner(writer, hook(out, "exit=1", "stderr=short reason")) as r:
        with pytest.raises(CliError) as caught:
            r.pre("pre-create", DRAFT, FIELDS)
    assert caught.value.details["hook_stderr"] == "short reason"


def test_a_timeout_is_a_veto_and_the_group_dies(out: Path, writer: log.LogWriter) -> None:
    started = time.monotonic()
    with runner(writer, hook(out, "sleep=30", timeout=1)) as r:
        with pytest.raises(CliError) as caught:
            r.pre("pre-create", DRAFT, FIELDS)
    assert time.monotonic() - started < 20 and caught.value.code == "vetoed"
    [rec] = runs(out)
    assert wait_dead(rec["pid"])


def test_a_missing_program_and_a_signal_death_veto(writer: log.LogWriter) -> None:
    for cmd in ("/nonexistent-dir/no-such-hook", "kill -9 $$"):
        with runner(writer, Hook(cmd=cmd, timeout_s=10)) as r:
            with pytest.raises(CliError) as caught:
                r.pre("pre-create", DRAFT, FIELDS)
        assert caught.value.code == "vetoed"


def test_a_post_hook_name_is_refused_by_pre() -> None:
    with pytest.raises(ValueError):
        runner(None).pre("post-create", DRAFT, FIELDS)  # type: ignore[arg-type]


# --- the command ---------------------------------------------------------------------------


def make_env(
    tmp_path: Path, *cmds: str, post: str | None = None, status: str = "ready", **seed: Any
) -> Env:
    config: dict[str, Any] = {"pre-create": [{"cmd": c, "timeout": 20} for c in cmds]}
    if post is not None:
        config["post-create"] = [{"cmd": post}]
    e = Env(tmp_path, extra_config={"hooks": config})
    e.seed(status=status, **seed)
    e.plan(times=None)
    return e


@pytest.fixture
def human(pty_tty: Tty, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    approve(monkeypatch)


def audit_size(e: Env) -> int:
    path = e.state_home / "ticket-create" / "audit.jsonl"
    return path.stat().st_size if path.exists() else 0


CHECK = """\
import json, sys
from pathlib import Path

audit, out = Path(sys.argv[1]), Path(sys.argv[2])
size = audit.stat().st_size if audit.exists() else 0
out.write_text(json.dumps({"audit_size_at_hook_time": size, "stdin": sys.stdin.read()}))
"""


def test_the_hook_runs_once_after_the_yes_and_before_any_audit_record(
    tmp_path: Path, human: None
) -> None:
    script = tmp_path / "check.py"
    script.write_text(CHECK)
    seen = tmp_path / "seen.json"
    e = Env(tmp_path)  # config below needs the audit path, which depends on the env
    audit_path = e.state_home / "ticket-create" / "audit.jsonl"
    cmd = shlex.join([sys.executable, str(script), str(audit_path), str(seen)])
    e = make_env(tmp_path, cmd)
    answer_ok(e)
    code, _, err = go(e, "--json")
    assert code == 0, err
    record = json.loads(seen.read_text())
    assert record["audit_size_at_hook_time"] == 0  # no `attempted` record yet
    payload = json.loads(record["stdin"])
    golden.validator("hooks/pre-create.json").validate(payload)
    assert payload["object_id"] == D0 and len(writes(e)) == 1
    assert [p[0] for p in pairs(e)] == ["attempted", "outcome"]


def test_the_payload_is_draft_state_only(tmp_path: Path, out: Path, human: None) -> None:
    e = make_env(tmp_path, probe_cmd(out))
    answer_ok(e)
    code, _, err = go(
        e, "--json", "--type", "Bug", "--assign", "me", "--ticket-label", "secret-label"
    )
    assert code == 0, err
    [rec] = runs(out)
    text = rec["stdin"]
    for forbidden in ("Stored title", "Stored body", "secret-label"):
        assert forbidden not in text
    payload = json.loads(text)
    assert payload["origin"] == "interactive" and payload["site"] == "main"
    assert payload["project"] == "PROJ" and payload["type"] == "Bug"
    assert payload["generation"] == 0 and payload["again"] is False
    assert payload["attempt_count"] == 0 and payload["prior_outcomes"] == []
    assert payload["dedupe_key"] == f"ticket-create:{D0}"
    assert set(payload["overrides"]) == {"type", "assignee", "labels"}
    assert payload["sprint_requested"] is False and payload["actor"] == "human:tester"


def test_the_payload_warnings_are_the_sorted_codes_of_the_plan(
    tmp_path: Path, out: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path, extra_config={"hooks": {"pre-create": [{"cmd": probe_cmd(out)}]}})
    e.seed()
    e.plan(
        plan_doc(warnings=("sprint_moved", "body_near_limit")),
        times=None,
    )
    answer_ok(e)
    code, _, err = go(e, "--json")
    assert code == 0, err
    payload = json.loads(runs(out)[0]["stdin"])
    assert payload["warnings"] == ["body_near_limit", "sprint_moved"]


def test_the_payload_warnings_keep_only_code_shaped_values_and_at_most_32(
    tmp_path: Path, out: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    codes = [f"w{i:02d}" for i in range(40)]
    listed = [{"code": c} for c in reversed(codes)] + [
        {"code": "Bad-Code", "message": "secret text"},
        {"code": "w00"},
        {"code": "1starts_with_digit"},
    ]
    monkeypatch.setattr(create, "_warning_list", lambda planned: listed)
    e = make_env(tmp_path, probe_cmd(out))
    answer_ok(e)
    code, _, err = go(e, "--json")
    assert code == 0, err
    payload = json.loads(runs(out)[0]["stdin"])
    assert payload["warnings"] == codes[:32]
    assert "secret text" not in runs(out)[0]["stdin"]


def test_the_payload_carries_the_earlier_attempts_and_the_plan_hash_the_human_approved(
    tmp_path: Path, out: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path, extra_config={"hooks": {"pre-create": [{"cmd": probe_cmd(out)}]}})
    seed_attempts(e, "ready", [(0, "failed"), (0, "unknown")])
    e.plan(times=None)
    answer_ok(e)
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    answers(monkeypatch, "y")  # the sprint step's own question
    code, _, err = go(e, "--json", "--sprint", "open")
    assert code == 0, err
    [rec] = runs(out)
    payload = json.loads(rec["stdin"])
    golden.validator("hooks/pre-create.json").validate(payload)
    assert payload["attempt_count"] == 2 and payload["prior_outcomes"] == ["failed", "unknown"]
    assert payload["sprint_requested"] is True
    assert payload["plan_sha256"] in " ".join(writes(e)[0])  # the hash the write was approved for


def test_again_says_so_and_names_the_new_generation(tmp_path: Path, out: Path, human: None) -> None:
    e = Env(tmp_path, extra_config={"hooks": {"pre-create": [{"cmd": probe_cmd(out)}]}})
    e.seed(status="created", created_key="PROJ-1", created_url="https://x.example/PROJ-1")
    e.plan(plan_doc(key=f"{KEY0}:1"), times=None)
    answer_ok(e)
    code, _, err = go(e, "--json", "--again")
    assert code == 0, err
    payload = json.loads(runs(out)[0]["stdin"])
    assert payload["again"] is True and payload["generation"] == 1
    assert payload["dedupe_key"] == f"{KEY0}:1"


def test_prior_outcomes_are_the_last_16_oldest_first(
    tmp_path: Path, out: Path, human: None
) -> None:
    outcomes = ["unknown", "unknown", *["failed"] * 15, "unknown"]
    assert len(outcomes) == 18
    e = Env(tmp_path, extra_config={"hooks": {"pre-create": [{"cmd": probe_cmd(out)}]}})
    seed_attempts(e, "ready", [(0, o) for o in outcomes])
    e.plan(times=None)
    answer_ok(e)
    code, _, err = go(e, "--json")
    assert code == 0, err
    payload = json.loads(runs(out)[0]["stdin"])
    assert payload["attempt_count"] == 18
    assert payload["prior_outcomes"] == outcomes[-16:]


def test_the_lease_is_renewed_while_the_hook_runs(
    tmp_path: Path, out: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    depth = {"now": 0}
    real = lease.Lease.renewing

    @contextmanager
    def spy(this: lease.Lease) -> Iterator[None]:
        depth["now"] += 1
        try:
            with real(this):
                yield
        finally:
            depth["now"] -= 1

    monkeypatch.setattr(lease.Lease, "renewing", spy)
    seen: list[int] = []
    real_pre = hooks.HookRunner.pre

    def pre(self: Any, name: str, object_id: str, fields: Any) -> tuple[str, ...]:
        seen.append(depth["now"])
        return real_pre(self, name, object_id, fields)

    monkeypatch.setattr(hooks.HookRunner, "pre", pre)
    e = make_env(tmp_path, probe_cmd(out))
    answer_ok(e)
    assert go(e)[0] == 0
    assert seen == [1] and depth["now"] == 0


def test_the_hook_env_has_no_credential_variable(tmp_path: Path, out: Path, human: None) -> None:
    e = make_env(tmp_path, probe_cmd(out))
    assert {"TC_FAKE_SCENARIO", "TC_FAKE_PYTHON"} <= set(e.env)  # the call has them
    answer_ok(e)
    assert go(e)[0] == 0
    names = set(runs(out)[0]["env_names"])
    assert names.isdisjoint({"TC_FAKE_SCENARIO", "TC_FAKE_PYTHON"})
    assert {"TICKET_CREATE_HOOK", "TICKET_CREATE_ID"} <= names


def test_a_missing_runner_fails_closed(
    tmp_path: Path, out: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path, probe_cmd(out))
    answer_ok(e)
    real = create._Resources

    class NoRunner(real):  # type: ignore[valid-type, misc]
        def __setattr__(self, name: str, value: object) -> None:
            super().__setattr__(name, None if name == "runner" else value)

    monkeypatch.setattr(create, "_Resources", NoRunner)
    code, _, err = go(e, "--json")
    assert code == 1, err
    assert writes(e) == [] and audit_records(e) == [] and runs(out) == []


def test_a_draft_lost_before_the_hook_is_a_draft_error_with_its_context(
    tmp_path: Path, out: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = drafts.get_draft

    def get_draft(conn: Any, draft_id: str) -> Any:
        if sys._getframe(1).f_code.co_name == "_pre_create_fields":
            return None
        return real(conn, draft_id)

    monkeypatch.setattr(create.drafts, "get_draft", get_draft)
    e = make_env(tmp_path, probe_cmd(out))
    answer_ok(e)
    code, stdout, err = go(e, "--json")
    assert code == 10, (stdout, err)
    doc = json.loads(stdout)
    assert doc["error"]["code"] == "draft_not_found" and doc["error"]["draft_id"] == D0
    assert doc["draft"]["draft_id"] == D0  # the result document is the plan document
    assert writes(e) == [] and audit_records(e) == [] and runs(out) == []


def test_a_sprint_call_flags_the_create_records_and_not_the_sprint_records(
    tmp_path: Path, out: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(
        tmp_path,
        extra_config={"hooks": {"pre-create": [{"cmd": probe_cmd(out, "exit=13", "stderr=look")}]}},
    )
    e.seed()
    e.plan(times=None)
    answer_ok(e)
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    answers(monkeypatch, "y")  # the sprint step's own question
    monkeypatch.setattr(create, "read_answer", lambda tty, question: "y")  # the override
    code, stdout, err = go(e, "--json", "--sprint", "open")
    assert code == 0, (stdout, err)
    records = audit_records(e)
    creates = [r for r in records if r["action"] == "create"]
    sprints = [r for r in records if r["action"] == "sprint_add"]
    assert creates and sprints
    assert all(r["inputs"].get("pre_create_override") is True for r in creates)
    assert all("pre_create_override" not in r["inputs"] for r in sprints)


@pytest.mark.parametrize(
    "cmd",
    [
        pytest.param("exit 1", id="exit-1"),
        pytest.param("exit 12", id="exit-12"),
        pytest.param("/nonexistent-dir/no-such-hook", id="cannot-start"),
        pytest.param("kill -9 $$", id="signal-death"),
    ],
)
def test_a_veto_exits_11_and_writes_nothing(
    tmp_path: Path, out: Path, human: None, cmd: str
) -> None:
    post = probe_cmd(out)
    e = make_env(tmp_path, cmd, post=post)
    answer_ok(e)
    before = e.row()
    code, stdout, err = go(e, "--json")
    assert code == 11, (stdout, err)
    doc = json.loads(stdout or err)
    error = doc["error"]
    assert error["code"] == "vetoed" and error["details"]["hook"] == "pre-create"
    assert "lower_error" not in error["details"]
    assert writes(e) == []  # ticketctl was never asked to write
    assert audit_size(e) == 0 and audit_records(e) == []
    after = e.row()
    assert after.attempts == () and after.status == before.status == "ready"
    assert after.generation == before.generation and after.created_key is None
    assert runs(out) == []  # no post-create: nothing was attempted
    events = [r for r in log_events(e, "hook_result") if r["hook"] == "pre-create"]
    assert len(events) == 1 and events[0]["vetoed"] is True
    assert_clean(e)


def test_a_timeout_vetoes_and_the_hook_group_is_gone(
    tmp_path: Path, out: Path, human: None
) -> None:
    e = make_env(tmp_path, probe_cmd(out, "sleep=30"))
    e.config_path.write_text(
        json.dumps(
            {
                "me": {"name": "tester"},
                "credential_env": ["TC_FAKE_SCENARIO", "TC_FAKE_PYTHON"],
                "hooks": {"pre-create": [{"cmd": probe_cmd(out, "sleep=30"), "timeout": 1}]},
            }
        )
    )
    answer_ok(e)
    started = time.monotonic()
    code, stdout, err = go(e, "--json")
    assert code == 11 and time.monotonic() - started < 25, (stdout, err)
    assert writes(e) == [] and audit_records(e) == [] and e.row().attempts == ()
    [rec] = runs(out)
    assert wait_dead(rec["pid"])
    [event] = [r for r in log_events(e, "hook_result") if r["hook"] == "pre-create"]
    assert event["timed_out"] is True and event["vetoed"] is True
    assert_clean(e)


def test_the_reason_of_a_veto_is_shown_sanitized(tmp_path: Path, out: Path, human: None) -> None:
    e = make_env(tmp_path, probe_cmd(out, "exit=3", "stderr=blocked \\x1b[31mby policy"))
    answer_ok(e)
    code, stdout, err = go(e, "--json")
    assert code == 11
    error = json.loads(stdout or err)["error"]
    assert "blocked" in error["details"]["hook_stderr"] and "\x1b" not in stdout + err


def test_a_second_hook_does_not_run_after_a_veto(tmp_path: Path, out: Path, human: None) -> None:
    e = make_env(tmp_path, "exit 5", probe_cmd(out))
    answer_ok(e)
    assert go(e)[0] == 11 and runs(out) == [] and writes(e) == []


def test_a_payload_error_fails_closed(
    tmp_path: Path, out: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path, probe_cmd(out))
    answer_ok(e)

    def boom(*a: object, **k: object) -> dict[str, Any]:
        raise ValueError("bad payload")

    monkeypatch.setattr(hooks, "build_payload", boom)
    code, stdout, err = go(e, "--json")
    assert code == 1, (stdout, err)  # internal: nothing was sent
    assert writes(e) == [] and audit_records(e) == [] and e.row().attempts == ()
    assert runs(out) == []
    assert_clean(e)


def test_no_hook_configured_changes_nothing(tmp_path: Path, human: None) -> None:
    e = make_env(tmp_path)
    answer_ok(e)
    assert go(e)[0] == 0 and len(writes(e)) == 1


# --- where it does not run -----------------------------------------------------------------


def test_a_dry_run_runs_no_hook(tmp_path: Path, out: Path) -> None:
    e = make_env(tmp_path, probe_cmd(out, "exit=1"))
    code, _, _ = e.run("--dry-run")
    assert code == 0 and runs(out) == []


def test_a_declined_screen_runs_no_hook(
    tmp_path: Path,
    out: Path,
    pty_tty: Tty,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    e = make_env(tmp_path, probe_cmd(out, "exit=1"))
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)

    def interactive(self: Review, tty: Tty) -> Cancelled:
        planned = self.plan()
        self.save_overrides()
        return Cancelled(planned)

    monkeypatch.setattr(Review, "interactive", interactive)
    code, _, _ = go(e)
    assert code == 20 and runs(out) == []


def test_accept_runs_no_hook(
    tmp_path: Path,
    out: Path,
    pty_tty: Tty,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    e = Env(tmp_path, extra_config={"hooks": {"pre-create": [{"cmd": probe_cmd(out, "exit=1")}]}})
    seed_attempts(e, "ready", [])
    e.plan(plan_doc(steps=False, match=EXISTING, description="Stored body", key=KEY0), times=None)
    answer_get(e)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    choose_accept(monkeypatch)
    code, stdout, err = go(e)
    assert code == 0, (stdout, err)
    assert runs(out) == [] and writes(e) == []


def test_a_sprint_only_run_runs_no_hook(
    tmp_path: Path,
    out: Path,
    pty_tty: Tty,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .test_create_sprint import KEY, URL

    e = Env(tmp_path, extra_config={"hooks": {"pre-create": [{"cmd": probe_cmd(out, "exit=1")}]}})
    e.seed(status="created", created_key=KEY, created_url=URL, sprint=drafts.Sprint())
    e.plan(times=None)
    monkeypatch.setattr("ticket_create.create.open_tty", lambda: pty_tty)
    open_sprint(e)
    add_plan(e)
    add_ok(e)
    answers(monkeypatch, "y")
    code, stdout, err = go(e, "--sprint", "open")
    assert code == 0, (stdout, err)
    assert runs(out) == []


# --- the escalation question ---------------------------------------------------------------


def pty_env(tmp_path: Path, out: Path, *opts: str, ticketctl_escalates: bool = False) -> Env:
    if ticketctl_escalates:
        e = escalated_env(tmp_path)
        e.config_path.write_text(
            json.dumps(
                {
                    "me": {"name": "tester"},
                    "credential_env": ["TC_FAKE_SCENARIO", "TC_FAKE_PYTHON"],
                    "hooks": {"pre-create": [{"cmd": probe_cmd(out, *opts)}]},
                }
            )
        )
        return e
    e = make_env(tmp_path, probe_cmd(out, *opts))
    answer_ok(e)
    return e


ASK = ("exit=13", "stderr=needs a person \\x1b[31mto look")


def test_an_escalation_asks_once_and_yes_creates_with_the_override_audited(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = pty_env(tmp_path, out, *ASK)
    s = start(pty, e)
    fed = tap(s)
    say_yes_to_the_plan(s)
    assert '"pre-create"' in s.screen and "needs a person" in s.screen
    assert "\x1b[31m" not in s.screen
    s.line("y")
    assert s.wait_exit() == 0
    assert fed.count(OVERRIDE.encode()) == 1 and len(runs(out)) == 1 and len(writes(e)) == 1
    attempted = [r for r in audit_records(e) if r["phase"] == "attempted"]
    assert [r["inputs"].get("pre_create_override") for r in attempted] == [True]
    assert [r["inputs"]["override_escalation"] for r in attempted] == [None]
    assert all(r["inputs"].get("pre_create_override") is True for r in audit_records(e))
    for record in audit_records(e):
        golden.validator("audit.json").validate(record)  # the schema admits the new member
    assert attempts(e) == [("created", 0)]
    assert_clean(e)


@pytest.mark.parametrize("typed", ["n", "", "yy", "accept", "x"])
def test_an_escalation_not_overridden_exits_13_and_writes_nothing(
    pty: Pty, tmp_path: Path, out: Path, typed: str
) -> None:
    e = pty_env(tmp_path, out, *ASK)
    s = start(pty, e)
    say_yes_to_the_plan(s)
    s.line(typed)
    assert s.wait_exit() == 13
    assert writes(e) == [] and audit_records(e) == [] and len(runs(out)) == 1
    row = e.row()
    assert row.status == "ready" and row.attempts == () and row.created_key is None
    assert_clean(e)


def test_a_cut_reason_refuses_y(pty: Pty, tmp_path: Path, out: Path) -> None:
    long_reason = "\\n".join(f"line {i} of a long reason" for i in range(120))
    e = pty_env(tmp_path, out, "exit=13", f"stderr={long_reason}")
    s = start(pty, e)
    say_yes_to_the_plan(s)
    s.line("y")
    assert s.wait_exit() == 13
    assert writes(e) == [] and audit_records(e) == []


def test_a_short_reason_containing_the_cut_marker_refuses_y(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = pty_env(tmp_path, out, "exit=13", "stderr=short reason <...> here")
    s = start(pty, e)
    say_yes_to_the_plan(s)
    s.line("y")
    assert s.wait_exit() == 13
    assert writes(e) == [] and audit_records(e) == [] and len(runs(out)) == 1


def test_a_reason_cut_for_length_refuses_y_though_the_screen_is_not_cut(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = pty_env(tmp_path, out, "exit=13", "stderr=" + "a" * 1500 + " TAIL")
    s = start(pty, e, rows=60, cols=120)
    say_yes_to_the_plan(s)
    assert "TAIL" not in s.screen and "<...>" in s.screen
    s.line("y")
    assert s.wait_exit() == 13
    assert writes(e) == [] and audit_records(e) == [] and len(runs(out)) == 1


def test_a_ticketctl_escalation_alone_is_one_question_and_the_hook_did_not_ask(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = pty_env(tmp_path, out, ticketctl_escalates=True)  # the hook passes (exit 0)
    s = start(pty, e)
    fed = tap(s)
    s.wait_for("Create this ticket? [y/N]")
    s.line("y")
    s.wait_for(lambda em: "review-hook" in em.text() and fed.count(OVERRIDE.encode()) >= 1)
    s.line("y")
    assert s.wait_exit() == 0
    assert fed.count(OVERRIDE.encode()) == 1 and len(runs(out)) == 1
    attempted = [r for r in audit_records(e) if r["phase"] == "attempted"]
    assert [r["inputs"]["override_escalation"] for r in attempted] == [None, "ticketctl"]
    assert all("pre_create_override" not in r["inputs"] for r in audit_records(e))


def test_a_ticketctl_escalation_is_a_separate_question_after_the_override(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = pty_env(tmp_path, out, *ASK, ticketctl_escalates=True)
    s = start(pty, e)
    fed = tap(s)
    say_yes_to_the_plan(s)  # the pre-create question
    s.line("y")
    # ticketctl's own escalation, about its own hooks. The answer reader drops typed-ahead input
    # when it starts, so wait for the second prompt itself, not only for the screen text above it.
    s.wait_for(lambda em: "review-hook" in em.text() and fed.count(OVERRIDE.encode()) >= 2)
    s.line("y")
    assert s.wait_exit() == 0
    assert fed.count(OVERRIDE.encode()) == 2 and len(runs(out)) == 1  # the hook ran once
    first, second = writes(e)
    assert "--override-escalation=ticketctl" not in first
    assert "--override-escalation=ticketctl" in second
    attempted = [r for r in audit_records(e) if r["phase"] == "attempted"]
    assert [r["inputs"]["override_escalation"] for r in attempted] == [None, "ticketctl"]
    assert [r["inputs"].get("pre_create_override") for r in attempted] == [True, True]


def test_a_veto_on_the_terminal_exits_11_with_no_question(
    pty: Pty, tmp_path: Path, out: Path
) -> None:
    e = pty_env(tmp_path, out, "exit=2", "stderr=policy says no")
    s = start(pty, e)
    fed = tap(s)
    s.wait_for("Create this ticket? [y/N]")
    s.line("y")
    assert s.wait_exit() == 11
    assert OVERRIDE.encode() not in bytes(fed) and writes(e) == [] and audit_records(e) == []


# --- signals -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sig", "code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)]
)
def test_a_signal_while_the_hook_runs_writes_nothing_and_cleans_up(
    pty: Pty, tmp_path: Path, out: Path, sig: int, code: int
) -> None:
    e = pty_env(tmp_path, out, "sleep=30")
    s = start(pty, e)
    s.wait_for("Create this ticket? [y/N]")
    s.line("y")
    deadline = time.monotonic() + 20
    while len(runs(out)) < 1 and time.monotonic() < deadline:
        time.sleep(0.05)
    started = runs(out)
    assert len(started) == 1, f"the hook did not start within 20 seconds: {started!r}"
    [rec] = started
    s.send_signal(sig)
    assert s.wait_exit() == code
    assert wait_dead(rec["pid"])  # the hook's process group was killed
    assert writes(e) == [] and audit_records(e) == []
    row = e.row()
    assert row.attempts == () and row.status == "ready"
    events = [r for r in log_events(e, "hook_result") if r["hook"] == "pre-create"]
    assert len(events) == 1 and events[0]["exit_code"] is None and events[0]["vetoed"] is False
    assert_clean(e)
