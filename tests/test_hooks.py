"""The hook runner (issue #28): payloads, environment, veto and escalation, timeouts, async.

Every hook is ``tests/hook_probe.py`` run by the interpreter of the tests, so no test depends on
the ambient ``PATH``. A test that starts a hook that sleeps or starts a grandchild records the
process ids the probe wrote and the teardown signals exactly those, never by pattern.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from ticket_create import gateway, hooks, log
from ticket_create.config import Hook, Hooks
from ticket_create.errors import CliError

PROBE = Path(__file__).parent / "hook_probe.py"
DRAFT = "0123456789abcdef0123456789abcdef"
EVENT_ID = r"ev-[a-z2-7]{16}"

PRE = {
    "origin": "headless",
    "site": "site-a",
    "project": "PROJ",
    "type": None,
    "mode": "headless",
    "skill": "draft-ticket",
    "has_seed": True,
    "seed_bytes": 12,
    "continue": False,
}
POST = {
    "origin": "headless",
    "status": "ready",
    "failure": None,
    "outcome": "done",
    "site": "site-a",
    "project": "PROJ",
    "type": "Task",
    "sizes": {"title": 13, "body": 13},
    "artifact_sha256": "a" * 64,
}


SLEEPER = shlex.join([sys.executable, "-c", "import time; time.sleep(40)"])


def probe(
    out: Path,
    *opts: str,
    timeout: float = 30,
    async_run: bool = False,
    grandchild: bool = False,
) -> Hook:
    """The probe as a hook; ``grandchild`` first starts a sleeper in its group (pid in gc.pid)."""
    cmd = shlex.join([sys.executable, str(PROBE), str(out), *opts])
    if grandchild:
        cmd = f"{SLEEPER} & echo $! > {shlex.quote(str(out / 'gc.pid'))}; {cmd}"
    return Hook(cmd=cmd, timeout_s=timeout, async_run=async_run)


def grandchild(out: Path) -> int:
    return int((out / "gc.pid").read_text().strip())


def runs(out: Path) -> list[dict[str, Any]]:
    files = sorted(out.glob("*.json"), key=lambda p: int(p.stem))
    return [json.loads(p.read_text()) for p in files]


@pytest.fixture
def out(tmp_path: Path) -> Path:
    d = tmp_path / "probe"
    d.mkdir()
    return d


@pytest.fixture
def writer(tmp_path: Path) -> log.LogWriter:
    (tmp_path / "state").mkdir()
    return log.open_log(tmp_path / "state")


def events(writer: log.LogWriter, tmp_path: Path) -> list[dict[str, Any]]:
    return [r for r in log.read(tmp_path / "state").records if r["event"] == "hook_result"]


ENV = {"PATH": "", "KEEP": "visible", "SECRET_TOKEN": "hunter2-do-not-print"}


def make(
    writer: log.LogWriter,
    pre: tuple[Hook, ...] = (),
    post_draft: tuple[Hook, ...] = (),
    post_create: tuple[Hook, ...] = (),
    credential_env: tuple[str, ...] = (),
) -> hooks.HookRunner:
    return hooks.HookRunner(
        Hooks(pre_draft=pre, post_draft=post_draft, post_create=post_create),
        env=ENV,
        credential_env=credential_env,
        logger=writer,
    )


@pytest.fixture(autouse=True)
def reap(out: Path) -> Iterator[None]:
    """Teardown: kill exactly the probe processes and grandchildren this test recorded."""
    yield
    pidfile = out / "gc.pid"
    if pidfile.exists():  # exactly the pid the test recorded, signalled through the gateway
        gateway.run(["/bin/kill", "-9", pidfile.read_text().strip()], env={}, timeout=10)


def alive(pid: int) -> bool:
    try:
        os.getpgid(pid)
    except ProcessLookupError:
        return False
    return True


def wait_dead(pid: int) -> bool:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


# --- payloads --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hook", "fields"),
    [("pre-draft", PRE), ("post-draft", POST)],
)
def test_a_payload_validates_against_its_schema(hook: str, fields: dict[str, Any]) -> None:
    payload = hooks.build_payload(hook, DRAFT, fields)
    golden.validator(f"hooks/{hook}.json").validate(payload)
    assert payload["tool"] == "ticket-create" and payload["object_id"] == DRAFT
    assert payload["reads_third_party"] is False and payload["tainted"] is False


def test_a_post_create_payload_validates_and_carries_an_event_id() -> None:
    fields = {
        "result": "created",
        "site": "site-a",
        "project": "PROJ",
        "key": "PROJ-12",
        "sprint_step": "none",
        "link_step": "none",
        "link_counts": {"total": 0, "done": 0},
        "attempt": {"n": 1, "plan_sha256": "b" * 64},
        "dedupe_key": f"ticket-create:{DRAFT}",
    }
    payload = hooks.build_payload("post-create", DRAFT, fields)
    golden.validator("hooks/post-create.json").validate(payload)
    assert re.fullmatch(EVENT_ID, payload["event_id"])


def test_a_pre_payload_has_no_event_id() -> None:
    assert "event_id" not in hooks.build_payload("pre-draft", DRAFT, PRE)


@pytest.mark.parametrize("extra", ["title", "body", "notes", "run_token", "repo", "labels"])
def test_a_payload_refuses_a_field_outside_its_table(extra: str) -> None:
    with pytest.raises(ValueError):
        hooks.build_payload("pre-draft", DRAFT, {**PRE, extra: "x"})


def test_a_payload_refuses_a_missing_field() -> None:
    fields = {k: v for k, v in PRE.items() if k != "seed_bytes"}
    with pytest.raises(ValueError):
        hooks.build_payload("pre-draft", DRAFT, fields)


def test_payload_strings_pass_the_sanitizer() -> None:
    payload = hooks.build_payload("pre-draft", DRAFT, {**PRE, "skill": "a\x1b[31mb‮c"})
    assert "\x1b" not in payload["skill"] and "‮" not in payload["skill"]


def test_event_ids_are_fresh_and_well_formed() -> None:
    ids = {hooks.new_event_id() for _ in range(50)}
    assert len(ids) == 50 and all(re.fullmatch(EVENT_ID, i) for i in ids)


# --- what a hook is given --------------------------------------------------------------------


def test_a_hook_gets_the_payload_on_stdin_and_the_three_variables(
    out: Path, writer: log.LogWriter
) -> None:
    with make(writer, pre=(probe(out),)) as runner:
        runner.pre("pre-draft", DRAFT, PRE)
    [rec] = runs(out)
    assert json.loads(rec["stdin"]) == hooks.build_payload("pre-draft", DRAFT, PRE)
    assert rec["hook_vars"] == {
        "TICKET_CREATE_HOOK": "pre-draft",
        "TICKET_CREATE_ID": DRAFT,
        "TICKET_CREATE_OBJECT_TYPE": "draft",
    }


def test_no_payload_text_reaches_the_argument_vector_or_the_environment(
    out: Path, writer: log.LogWriter
) -> None:
    marker = "payload-marker-seed-text"
    with make(writer, pre=(probe(out),)) as runner:
        runner.pre("pre-draft", DRAFT, {**PRE, "skill": marker})
    [rec] = runs(out)
    assert marker in rec["stdin"]
    assert marker not in json.dumps(rec["argv"])
    assert marker not in json.dumps(rec["env_names"])


def test_a_hook_cannot_read_a_variable_listed_in_credential_env(
    out: Path, writer: log.LogWriter
) -> None:
    with make(writer, pre=(probe(out),), credential_env=("SECRET_TOKEN",)) as runner:
        runner.pre("pre-draft", DRAFT, PRE)
    [rec] = runs(out)
    assert "SECRET_TOKEN" not in rec["env_names"]
    assert "KEEP" in rec["env_names"]


def test_without_credential_env_the_environment_is_inherited(
    out: Path, writer: log.LogWriter
) -> None:
    with make(writer, pre=(probe(out),)) as runner:
        runner.pre("pre-draft", DRAFT, PRE)
    assert "SECRET_TOKEN" in runs(out)[0]["env_names"]


def test_the_ambient_environment_is_never_inherited(
    out: Path, writer: log.LogWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AMBIENT_ONLY_NAME", "x")
    with make(writer, pre=(probe(out),)) as runner:
        runner.pre("pre-draft", DRAFT, PRE)
    assert "AMBIENT_ONLY_NAME" not in runs(out)[0]["env_names"]


def test_a_hook_runs_in_its_own_process_group(out: Path, writer: log.LogWriter) -> None:
    with make(writer, pre=(probe(out),)) as runner:
        runner.pre("pre-draft", DRAFT, PRE)
    assert runs(out)[0]["pgid"] != os.getpgrp()


# --- pre-draft: veto, escalation, timeout ----------------------------------------------------


def test_exit_zero_continues_and_all_hooks_run(out: Path, writer: log.LogWriter) -> None:
    with make(writer, pre=(probe(out), probe(out))) as runner:
        assert runner.pre("pre-draft", DRAFT, PRE) == ()
    assert len(runs(out)) == 2


@pytest.mark.parametrize("code", [1, 2, 11, 12, 14, 127, 255])
def test_any_other_non_zero_exit_vetoes_and_stops_the_later_hooks(
    out: Path, writer: log.LogWriter, code: int
) -> None:
    with make(writer, pre=(probe(out, f"exit={code}"), probe(out))) as runner:
        with pytest.raises(CliError) as caught:
            runner.pre("pre-draft", DRAFT, PRE)
    assert (caught.value.code, caught.value.exit_code) == ("vetoed", 11)
    assert caught.value.details["hook"] == "pre-draft"
    assert len(runs(out)) == 1


def test_exit_13_escalates_after_the_remaining_hooks_ran(out: Path, writer: log.LogWriter) -> None:
    with make(writer, pre=(probe(out, "exit=13"), probe(out))) as runner:
        with pytest.raises(CliError) as caught:
            runner.pre("pre-draft", DRAFT, PRE)
    assert (caught.value.code, caught.value.exit_code) == ("escalated", 13)
    assert caught.value.details["hook"] == "pre-draft"
    assert len(runs(out)) == 2


def test_a_veto_after_an_escalation_wins(out: Path, writer: log.LogWriter) -> None:
    with make(writer, pre=(probe(out, "exit=13"), probe(out, "exit=1"), probe(out))) as runner:
        with pytest.raises(CliError) as caught:
            runner.pre("pre-draft", DRAFT, PRE)
    assert caught.value.code == "vetoed"
    assert len(runs(out)) == 2


def test_a_missing_program_is_a_veto(out: Path, writer: log.LogWriter) -> None:
    hook = Hook(cmd="/nonexistent-dir/no-such-hook", timeout_s=10)
    with make(writer, pre=(hook,)) as runner:
        with pytest.raises(CliError) as caught:
            runner.pre("pre-draft", DRAFT, PRE)
    assert caught.value.code == "vetoed"


def test_a_hook_ended_by_a_signal_is_a_veto(out: Path, writer: log.LogWriter) -> None:
    hook = Hook(cmd="kill -9 $$", timeout_s=10)
    with make(writer, pre=(hook,)) as runner:
        with pytest.raises(CliError) as caught:
            runner.pre("pre-draft", DRAFT, PRE)
    assert caught.value.code == "vetoed"


def test_a_timeout_is_a_veto_and_the_whole_group_is_killed(
    out: Path, writer: log.LogWriter, tmp_path: Path
) -> None:
    started = time.monotonic()
    with make(writer, pre=(probe(out, "sleep=30", timeout=1, grandchild=True),)) as runner:
        with pytest.raises(CliError) as caught:
            runner.pre("pre-draft", DRAFT, PRE)
    assert time.monotonic() - started < 20
    assert caught.value.code == "vetoed"
    [rec] = runs(out)
    assert wait_dead(rec["pid"]) and wait_dead(grandchild(out))
    [event] = events(writer, tmp_path)
    assert event["timed_out"] is True and event["exit_code"] is None and event["vetoed"] is True


def test_the_reason_is_sanitized_and_bounded(out: Path, writer: log.LogWriter) -> None:
    hostile = "\\x1b[31mred\\x1b]0;title\\x07 " + "A" * 10000
    with make(writer, pre=(probe(out, "exit=1", f"stderr={hostile}"),)) as runner:
        with pytest.raises(CliError) as caught:
            runner.pre("pre-draft", DRAFT, PRE)
    reason = caught.value.details["hook_stderr"]
    assert "\x1b" not in reason and "\x07" not in reason
    assert len(reason) <= hooks.MAX_REASON
    assert "\x1b" not in caught.value.message


def test_a_timed_out_reason_with_its_prefix_stays_within_the_cut(
    out: Path, writer: log.LogWriter
) -> None:
    noisy = "B" * 3000
    with make(writer, pre=(probe(out, "sleep=30", f"stderr={noisy}", timeout=1),)) as runner:
        with pytest.raises(CliError) as caught:
            runner.pre("pre-draft", DRAFT, PRE)
    reason = caught.value.details["hook_stderr"]
    assert reason.startswith("timed out after 1 seconds")
    assert len(reason) <= hooks.MAX_REASON


def test_a_flood_of_output_is_bounded_and_does_not_hang(out: Path, writer: log.LogWriter) -> None:
    started = time.monotonic()
    with make(writer, pre=(probe(out, "flood=400", "exit=1"),)) as runner:
        with pytest.raises(CliError) as caught:
            runner.pre("pre-draft", DRAFT, PRE)
    assert time.monotonic() - started < 30
    assert len(caught.value.details["hook_stderr"]) <= hooks.MAX_REASON


# --- decision ids ----------------------------------------------------------------------------


def test_decision_ids_from_stdout_are_returned_and_logged(
    out: Path, writer: log.LogWriter, tmp_path: Path
) -> None:
    doc = '{"decision_id": ["d-1", "d-2"]}'
    with make(writer, pre=(probe(out, f"stdout={doc}"),)) as runner:
        assert runner.pre("pre-draft", DRAFT, PRE) == ("d-1", "d-2")
    [event] = events(writer, tmp_path)
    assert event["decision_ids"] == ["d-1", "d-2"]


@pytest.mark.parametrize(
    "stdout",
    [
        "not json",
        '{"decision_id": 7}',
        '{"decision_id": ["bad id with spaces"]}',
        '{"decision_id": "x", "decision_id": "y"}',
        "[1]",
    ],
)
def test_a_malformed_decision_id_is_ignored(out: Path, writer: log.LogWriter, stdout: str) -> None:
    with make(writer, pre=(probe(out, f"stdout={stdout}"),)) as runner:
        assert runner.pre("pre-draft", DRAFT, PRE) == ()


# --- log ---------------------------------------------------------------------------------------


def test_every_hook_logs_one_hook_result_event(
    out: Path, writer: log.LogWriter, tmp_path: Path
) -> None:
    with make(writer, pre=(probe(out), probe(out, "exit=13"))) as runner:
        with pytest.raises(CliError):
            runner.pre("pre-draft", DRAFT, PRE)
    first, second = events(writer, tmp_path)
    assert (first["hook"], first["exit_code"], first["timed_out"]) == ("pre-draft", 0, False)
    assert first["object_id"] == DRAFT and first["vetoed"] is False
    assert second["exit_code"] == 13 and second["vetoed"] is False


# --- post hooks --------------------------------------------------------------------------------


def test_a_post_hook_failure_is_logged_and_never_raised(
    out: Path, writer: log.LogWriter, tmp_path: Path
) -> None:
    with make(writer, post_draft=(probe(out, "exit=1"), probe(out, "exit=13"), probe(out))) as r:
        r.post("post-draft", DRAFT, POST)
    assert len(runs(out)) == 3
    codes = [e["exit_code"] for e in events(writer, tmp_path)]
    assert codes == [1, 13, 0]


def test_a_post_hook_timeout_is_only_logged(
    out: Path, writer: log.LogWriter, tmp_path: Path
) -> None:
    with make(writer, post_draft=(probe(out, "sleep=30", timeout=1),)) as runner:
        runner.post("post-draft", DRAFT, POST)
    [event] = events(writer, tmp_path)
    assert event["timed_out"] is True and event["vetoed"] is False


def test_a_missing_post_program_is_only_logged(writer: log.LogWriter, tmp_path: Path) -> None:
    hook = Hook(cmd="/nonexistent-dir/no-such-hook", timeout_s=10)
    with make(writer, post_draft=(hook,)) as runner:
        runner.post("post-draft", DRAFT, POST)
    [event] = events(writer, tmp_path)
    assert event["exit_code"] == 127


def test_each_post_invocation_gets_a_fresh_event_id(out: Path, writer: log.LogWriter) -> None:
    with make(writer, post_draft=(probe(out), probe(out))) as runner:
        runner.post("post-draft", DRAFT, POST)
        runner.post("post-draft", DRAFT, POST)
    ids = [json.loads(r["stdin"])["event_id"] for r in runs(out)]
    assert len(set(ids)) == 4 and all(re.fullmatch(EVENT_ID, i) for i in ids)
    for rec in runs(out):
        golden.validator("hooks/post-draft.json").validate(json.loads(rec["stdin"]))


def test_post_create_hooks_use_their_own_list(out: Path, writer: log.LogWriter) -> None:
    fields = {
        "result": "failed",
        "site": "site-a",
        "project": "PROJ",
        "key": None,
        "sprint_step": "none",
        "link_step": "none",
        "link_counts": {"total": 0, "done": 0},
        "attempt": {"n": 2, "plan_sha256": "c" * 64},
        "dedupe_key": f"ticket-create:{DRAFT}",
    }
    with make(writer, post_create=(probe(out),), post_draft=(probe(out, "exit=9"),)) as runner:
        runner.post("post-create", DRAFT, fields)
    [rec] = runs(out)
    assert rec["hook_vars"]["TICKET_CREATE_HOOK"] == "post-create"


def test_no_configured_hook_runs_nothing_and_logs_nothing(
    writer: log.LogWriter, tmp_path: Path
) -> None:
    with make(writer) as runner:
        assert runner.pre("pre-draft", DRAFT, PRE) == ()
        runner.post("post-draft", DRAFT, POST)
    assert events(writer, tmp_path) == []


def test_pre_refuses_a_post_hook_name(writer: log.LogWriter) -> None:
    with make(writer) as runner:
        with pytest.raises(ValueError):
            runner.pre("post-draft", DRAFT, POST)
        with pytest.raises(ValueError):
            runner.post("pre-draft", DRAFT, PRE)


# --- async -------------------------------------------------------------------------------------


def test_an_async_hook_runs_in_the_background_and_is_awaited_on_exit(
    out: Path, writer: log.LogWriter, tmp_path: Path
) -> None:
    hook = probe(out, "sleep=1", async_run=True)
    started = time.monotonic()
    with make(writer, post_draft=(hook,)) as runner:
        runner.post("post-draft", DRAFT, POST)
        assert time.monotonic() - started < 0.9  # post() did not wait for it
    [event] = events(writer, tmp_path)  # the exit waited and logged it
    assert event["async"] is True and event["exit_code"] == 0


def test_an_error_leaving_the_runner_cancels_an_async_hook_and_kills_its_group(
    out: Path, writer: log.LogWriter, tmp_path: Path
) -> None:
    hook = probe(out, "sleep=60", async_run=True, timeout=120, grandchild=True)
    with pytest.raises(RuntimeError):
        with make(writer, post_draft=(hook,)) as runner:
            runner.post("post-draft", DRAFT, POST)
            deadline = time.monotonic() + 10
            while not runs(out) and time.monotonic() < deadline:
                time.sleep(0.02)
            raise RuntimeError("the call failed")
    [rec] = runs(out)
    assert wait_dead(rec["pid"]) and wait_dead(grandchild(out))
    [event] = events(writer, tmp_path)
    assert event["timed_out"] is True


def test_a_cancelled_hook_says_cancelled_not_timed_out(out: Path, writer: log.LogWriter) -> None:
    import threading

    cancel = threading.Event()
    cancel.set()
    hook = probe(out, "sleep=60", timeout=120)
    runner = make(writer, post_draft=(hook,))
    result = runner._execute("post-draft", hook, DRAFT, POST, cancel=cancel)  # pyright: ignore
    assert result.timed_out is True
    assert "cancelled" in result.reason and "timed out" not in result.reason


def test_a_message_line_never_ends_inside_a_marker(out: Path, writer: log.LogWriter) -> None:
    # The sanitizer cuts this line to 198 characters plus the 5-character cut marker; a plain cut
    # of that at 200 characters would end inside the marker.
    stderr = "stderr=" + "a" * 198 + "\\x1b" * 20
    with pytest.raises(CliError) as caught:
        with make(writer, pre=(probe(out, "exit=1", stderr),)) as runner:
            runner.pre("pre-draft", DRAFT, PRE)
    first = caught.value.message.split("): ", 1)[1]
    assert not re.search(r"<[^>]*$", first), first
    assert first.endswith("a") or first.endswith("<...>"), first


def test_a_signal_during_a_hook_kills_its_group_and_propagates(
    out: Path, writer: log.LogWriter
) -> None:
    class Stop(BaseException):
        pass

    def handler(_s: int, _f: object) -> None:
        raise Stop

    old = signal.signal(signal.SIGTERM, handler)
    import threading

    timer = threading.Timer(1.0, lambda: signal.raise_signal(signal.SIGTERM))
    timer.start()
    try:
        with make(writer, pre=(probe(out, "sleep=60", timeout=120, grandchild=True),)) as runner:
            with pytest.raises(Stop):
                runner.pre("pre-draft", DRAFT, PRE)
    finally:
        timer.cancel()
        signal.signal(signal.SIGTERM, old)
    [rec] = runs(out)
    assert wait_dead(rec["pid"]) and wait_dead(grandchild(out))
