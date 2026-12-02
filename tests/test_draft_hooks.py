"""``draft`` and its hooks (issue #28): veto, escalation, payloads, post-draft, signals.

The hooks are ``tests/hook_probe.py`` run by the interpreter of the tests (see test_hooks.py for
the runner itself); the draft runs against the fake agent-spawn and the fake ticketctl.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from tests.hook_probe import HOOK_VARS
from tests.test_draft import DRAFT, TOKEN, Harness, assert_clean
from tests.test_hooks import PROBE, runs, wait_dead

SEED = "Add the thing"


def cmd(out: Path, *opts: str) -> str:
    return shlex.join([sys.executable, str(PROBE), str(out), *opts])


def config(**lists: list[str]) -> str:
    """A config file with ``pre-draft`` / ``post-draft`` hook lists (keys use ``_`` for ``-``)."""
    lines = ["hooks:"]
    for name, cmds in lists.items():
        if name in ("credential_env",):
            continue
        lines.append(f"  {name.replace('_', '-')}:")
        lines += [f"    - cmd: {json.dumps(c)}" for c in cmds]
    if "credential_env" in lists:
        lines.append("credential_env: " + json.dumps(lists["credential_env"]))
    return "\n".join(lines) + "\n"


@pytest.fixture
def h(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(tmp_path, monkeypatch)


@pytest.fixture
def out(tmp_path: Path) -> Path:
    d = tmp_path / "probe"
    d.mkdir()
    return d


def ticket_calls(h: Harness) -> list[list[str]]:
    return [a for a in h.argvs("ticketctl") if a[:1] in (["search"], ["get"], ["create"])]


def hook_events(h: Harness) -> list[dict[str, Any]]:
    return [r for r in h.log_records() if r["event"] == "hook_result"]


def ready(h: Harness) -> None:
    h.form()
    h.search()
    h.teardown()
    h.done(h.artifact())


class SignalOnceProbeRan:
    """Raise SIGTERM once the probe hook has recorded its run (it then sleeps), never on a clock.

    A fixed delay flakes under load: the hook may not have started yet, and the signal would
    land in a different phase of the draft than the test means to cover.
    """

    def __init__(self, out: Path) -> None:
        self._out = out
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._work, daemon=True)

    def _ran(self) -> bool:
        try:
            return "pid" in json.loads((self._out / "1.json").read_text())
        except (OSError, ValueError):
            return False  # not written yet, or half written

    def _work(self) -> None:
        deadline = time.monotonic() + 60
        while not self._ran() and time.monotonic() < deadline:
            if self._stop.wait(0.02):
                return
        if not self._stop.is_set():
            signal.raise_signal(signal.SIGTERM)

    def __enter__(self) -> SignalOnceProbeRan:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._thread.join(10)


# --- pre-draft ---------------------------------------------------------------------------------


def test_a_veto_exits_11_deletes_the_new_row_and_starts_nothing(h: Harness, out: Path) -> None:
    r = h.headless(config=config(pre_draft=[cmd(out, "exit=1", "stderr=denied by policy")]))
    assert r.code == 11, r.out
    assert r.error["code"] == "vetoed"
    assert r.error["details"]["hook"] == "pre-draft"
    assert "denied by policy" in r.error["details"]["hook_stderr"]
    assert h.ids() == [] and h.launches() == [] and h.kind_checks() == []
    assert ticket_calls(h) == []  # nothing was prefetched
    assert_clean(h)


def test_an_escalation_exits_13_deletes_the_new_row_and_starts_nothing(
    h: Harness, out: Path
) -> None:
    r = h.headless(config=config(pre_draft=[cmd(out, "exit=13")]))
    assert r.code == 13, r.out
    assert r.error["code"] == "escalated"
    assert r.error["details"]["hook"] == "pre-draft"
    assert h.ids() == [] and h.launches() == [] and h.kind_checks() == []
    assert ticket_calls(h) == []
    assert_clean(h)


def test_a_timeout_is_a_veto_and_the_group_dies(h: Harness, out: Path) -> None:
    spec = json.dumps({"cmd": cmd(out, "sleep=30"), "timeout": "1s"})
    text = f"hooks:\n  pre-draft:\n    - {spec}\n"
    started = time.monotonic()
    r = h.headless(config=text)
    assert time.monotonic() - started < 25
    assert r.code == 11 and r.error["code"] == "vetoed"
    assert wait_dead(runs(out)[0]["pid"])
    assert h.ids() == []
    assert_clean(h)


def test_the_hook_runs_after_the_row_and_before_the_prefetch(h: Harness, out: Path) -> None:
    ready(h)
    r = h.headless(config=config(pre_draft=[cmd(out)]))
    assert r.code == 0, r.out
    names = [(e["event"], e.get("to") or e.get("hook")) for e in h.log_records()]
    assert names.index(("draft_state", "drafting")) < names.index(("hook_result", "pre-draft"))
    [event] = [e for e in hook_events(h) if e["hook"] == "pre-draft"]
    assert (event["object_id"], event["exit_code"], event["vetoed"]) == (DRAFT, 0, False)


def test_the_pre_draft_payload_is_the_documented_document_and_holds_no_text(
    h: Harness, out: Path
) -> None:
    ready(h)
    r = h.headless(config=config(pre_draft=[cmd(out)]))
    assert r.code == 0, r.out
    [rec] = runs(out)
    payload = json.loads(rec["stdin"])
    golden.validator("hooks/pre-draft.json").validate(payload)
    assert payload["object_id"] == DRAFT
    assert (payload["origin"], payload["mode"], payload["continue"]) == (
        "headless",
        "headless",
        False,
    )
    assert (payload["has_seed"], payload["seed_bytes"]) == (True, len(SEED))
    assert (payload["site"], payload["project"]) == ("main", "DEMO")
    assert SEED not in rec["stdin"] and TOKEN not in rec["stdin"]
    assert rec["hook_vars"] == dict(zip(HOOK_VARS, ("pre-draft", DRAFT, "draft"), strict=True))
    assert SEED not in json.dumps(rec["argv"])


def test_a_hook_cannot_read_a_variable_listed_in_credential_env(h: Harness, out: Path) -> None:
    ready(h)
    text = config(pre_draft=[cmd(out)], post_draft=[cmd(out)], credential_env=["SECRET_TOKEN"])
    r = h.headless(config=text)
    assert r.code == 0, r.out
    records = runs(out)
    assert len(records) == 2
    for rec in records:
        assert "SECRET_TOKEN" not in rec["env_names"]
        assert "HOME" in rec["env_names"]


def test_a_signal_during_the_pre_draft_hook_kills_it_and_deletes_the_row(
    h: Harness, out: Path
) -> None:
    started = time.monotonic()
    with SignalOnceProbeRan(out):
        r = h.headless(config=config(pre_draft=[cmd(out, "sleep=40")]))
    assert time.monotonic() - started < 30  # the hook sleeps 40 s: it was killed, not awaited
    assert r.code == 143
    assert wait_dead(runs(out)[0]["pid"])
    assert h.ids() == [] and h.launches() == []
    assert_clean(h)
    [event] = hook_events(h)  # every invocation logs one hook_result, a signalled one included
    assert event["hook"] == "pre-draft" and event["exit_code"] is None
    assert event["timed_out"] is False and event["vetoed"] is False


# --- post-draft --------------------------------------------------------------------------------


def test_post_draft_after_a_ready_run_gets_the_documented_payload(h: Harness, out: Path) -> None:
    ready(h)
    r = h.headless(config=config(post_draft=[cmd(out)]))
    assert r.code == 0, r.out
    [rec] = runs(out)
    payload = json.loads(rec["stdin"])
    golden.validator("hooks/post-draft.json").validate(payload)
    row = h.row()
    assert row is not None and row.artifact is not None
    assert payload["object_id"] == DRAFT and payload["status"] == "ready"
    assert (payload["origin"], payload["outcome"], payload["failure"]) == ("headless", "done", None)
    assert payload["sizes"] == {"title": len(row.title or ""), "body": len(row.body_md or "")}
    assert payload["artifact_sha256"] == row.artifact.sha256
    assert (payload["type"], payload["site"], payload["project"]) == ("Task", "main", "DEMO")
    assert row.title and row.title not in rec["stdin"]
    assert TOKEN not in rec["stdin"]
    assert rec["hook_vars"]["TICKET_CREATE_HOOK"] == "post-draft"


def test_post_draft_after_a_failed_run_names_the_failure_and_keeps_the_exit(
    h: Harness, out: Path
) -> None:
    h.done(h.artifact(title=""))  # a refused artifact: the draft fails with artifact_invalid
    r = h.headless(config=config(post_draft=[cmd(out, "exit=1")]))
    assert r.code == 22, r.out
    [rec] = runs(out)
    payload = json.loads(rec["stdin"])
    golden.validator("hooks/post-draft.json").validate(payload)
    assert payload["status"] == "failed"
    assert payload["failure"]["code"] == "artifact_invalid"
    assert payload["sizes"] is None and payload["artifact_sha256"] is None


def test_a_failing_post_draft_hook_never_changes_the_exit_of_a_stored_draft(
    h: Harness, out: Path
) -> None:
    ready(h)
    r = h.headless(config=config(post_draft=[cmd(out, "exit=11"), cmd(out, "exit=13")]))
    assert r.code == 0, r.out
    assert [e["exit_code"] for e in hook_events(h)] == [11, 13]
    row = h.row()
    assert row is not None and row.status == "ready"


def test_a_post_draft_timeout_is_only_logged(h: Harness, out: Path) -> None:
    ready(h)
    spec = json.dumps({"cmd": cmd(out, "sleep=30"), "timeout": "1s"})
    r = h.headless(config=f"hooks:\n  post-draft:\n    - {spec}\n")
    assert r.code == 0, r.out
    [event] = hook_events(h)
    assert event["timed_out"] is True and event["vetoed"] is False
    assert wait_dead(runs(out)[0]["pid"])


def test_an_async_post_draft_hook_is_finished_before_the_command_returns(
    h: Harness, out: Path
) -> None:
    ready(h)
    spec = json.dumps({"cmd": cmd(out, "sleep=1"), "async": True})
    r = h.headless(config=f"hooks:\n  post-draft:\n    - {spec}\n")
    assert r.code == 0, r.out
    assert len(runs(out)) == 1
    [event] = hook_events(h)
    assert event["async"] is True and event["exit_code"] == 0


def test_post_draft_runs_after_the_row_is_stored(h: Harness, out: Path) -> None:
    ready(h)
    r = h.headless(config=config(post_draft=[cmd(out)]))
    assert r.code == 0, r.out
    names = [(e["event"], e.get("to") or e.get("hook")) for e in h.log_records()]
    assert names.index(("draft_state", "ready")) < names.index(("hook_result", "post-draft"))


def test_no_post_draft_hook_for_a_run_with_no_row(h: Harness, out: Path) -> None:
    h.sc.add("agent-spawn", match=["launch", "--dry-run"], exit=12, stdout="", times=None)
    r = h.headless(config=config(post_draft=[cmd(out)]))
    assert r.code != 0
    assert h.ids() == [] and runs(out) == []


def test_no_hook_runs_for_a_dry_run(h: Harness, out: Path) -> None:
    r = h.headless("--dry-run", config=config(pre_draft=[cmd(out)], post_draft=[cmd(out)]))
    assert r.code == 0
    assert runs(out) == []


def test_a_vetoed_draft_runs_no_post_draft_hook(h: Harness, out: Path) -> None:
    r = h.headless(config=config(pre_draft=[cmd(out, "exit=1")], post_draft=[cmd(out)]))
    assert r.code == 11
    assert [json.loads(x["stdin"])["hook"] for x in runs(out)] == ["pre-draft"]


def test_the_artifact_hash_in_the_payload_is_the_frozen_files(h: Harness, out: Path) -> None:
    path = h.artifact()
    h.form()
    h.search()
    h.teardown()
    h.done(path)
    r = h.headless(config=config(post_draft=[cmd(out)]))
    assert r.code == 0, r.out
    payload = json.loads(runs(out)[0]["stdin"])
    assert payload["artifact_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_signal_during_the_post_draft_hook_keeps_the_stored_draft_and_ends_the_hook(
    h: Harness, out: Path
) -> None:
    ready(h)
    target = h.tmp / "result.json"
    started = time.monotonic()
    with SignalOnceProbeRan(out):
        r = h.headless(
            "--result-file", str(target), config=config(post_draft=[cmd(out, "sleep=40")])
        )
    assert time.monotonic() - started < 30  # the hook sleeps 40 s: it was killed, not awaited
    assert r.code == 143
    assert not target.exists()  # the signal exits of draft print and write nothing
    assert [a["action"] for a in h.audit_records()]  # the audit record came before the hook
    [event] = hook_events(h)
    assert event["hook"] == "post-draft" and event["exit_code"] is None
    assert event["timed_out"] is False and event["vetoed"] is False
    assert wait_dead(runs(out)[0]["pid"])
    row = h.row()
    assert row is not None and row.status == "ready"
    assert h.leases() == 0
    assert h.leftovers() == {"prompts": [], "results": [], "tmp": []}


def test_an_async_post_draft_hook_after_a_failed_run_is_delivered_not_cancelled(
    h: Harness, out: Path
) -> None:
    h.done(h.artifact(title=""))  # a refused artifact: the call ends 22 through a returned error
    spec = json.dumps({"cmd": cmd(out, "sleep=1"), "async": True})
    r = h.headless(config=f"hooks:\n  post-draft:\n    - {spec}\n")
    assert r.code == 22, r.out
    assert len(runs(out)) == 1
    [event] = hook_events(h)
    assert event["async"] is True and event["exit_code"] == 0 and event["timed_out"] is False
