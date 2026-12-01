"""The post-draft review offer of ``draft`` (issue #40).

An interactive draft that reaches ``ready`` on a terminal asks ``Review and create now? [y/N]`` on
``/dev/tty`` after its own result is printed and its lease is released. The tests run ``cli.main``
through the ``Harness`` and the ``Interactive`` doubles of ``test_draft`` with a real
pseudo-terminal pair: a thread plays the human at the master end, every wait is bounded, and
``create.run`` is replaced by a recorder (the create flow has its own tests).
"""

from __future__ import annotations

import argparse
import os
import select
import signal
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.test_draft import DRAFT, Harness, Interactive, Result, assert_clean
from tests.test_draft_continue import (
    NEW,
    NEW2,
    agent_known,
    done_run_with_artifact,
)
from tests.test_draft_continue import cont as continue_draft
from tests.test_draft_continue import store as store_row
from ticket_create import cli, create, draft
from ticket_create.errors import CliError
from ticket_create.runtime import Outcome
from ticket_create.terminal import SignalExit, Tty

QUESTION = "Review and create now? [y/N]"
BOUND = 10.0


@pytest.fixture
def h(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(tmp_path, monkeypatch)


@pytest.fixture
def hc(h: Harness, monkeypatch: pytest.MonkeyPatch) -> Harness:
    box = h
    tokens = iter([NEW, NEW2, "c3" * 16])
    monkeypatch.setattr("ticket_create.draft.new_hex", lambda: next(tokens))
    return box


class Human:
    """Plays the person at the master end of the pseudo-terminal, once the question is shown."""

    def __init__(self, term: Interactive, answer: bytes | None, bound: float = BOUND) -> None:
        self.master = term.master
        self.answer = answer
        self.bound = bound
        self.seen = b""
        self.asked = threading.Event()
        self.stop = threading.Event()
        self.failure: OSError | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _send(self, data: bytes) -> bool:
        try:
            os.write(self.master, data)
        except OSError as exc:  # loud: __exit__ re-raises it
            self.failure = exc
            return False
        return True

    def _run(self) -> None:
        deadline = time.monotonic() + self.bound
        sent = False
        while not self.stop.is_set() and time.monotonic() < deadline:
            ready, _, _ = select.select([self.master], [], [], 0.05)
            if not ready:
                continue
            try:
                chunk = os.read(self.master, 4096)
            except OSError:
                return
            self.seen += chunk
            if not sent and QUESTION.encode() in self.seen:
                self.asked.set()
                sent = True
                if self.answer is not None and not self._send(self.answer):
                    return
        if self.stop.is_set() or (sent and self.answer is not None):
            return
        # The deadline passed with nothing answered: end the input (EOF) so the prompt declines
        # and the test fails fast on its asserts instead of blocking until the pytest timeout.
        # Repeated, because a prompt that starts later flushes input typed before it.
        give_up = time.monotonic() + BOUND
        while not self.stop.is_set() and time.monotonic() < give_up:
            if not self._send(b"\x04"):
                return
            time.sleep(0.1)

    def __enter__(self) -> Human:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop.set()
        self.thread.join(BOUND)
        if self.failure is not None and not any(exc):
            raise AssertionError(f"the test human could not write: {self.failure}")

    @property
    def text(self) -> str:
        return self.seen.decode("utf-8", "replace")


class Created:
    """Replaces ``create.run``: records the call and what held at that moment."""

    def __init__(self, h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
        self.h = h
        self.calls: list[dict[str, Any]] = []
        self.result: Outcome | CliError = Outcome({"created": True}, text="CREATED\n")
        monkeypatch.setattr(create, "run", self._run)

    def _run(self, ctx: Any, args: argparse.Namespace) -> Outcome:
        self.calls.append({"args": args, "leases": self.h.leases(), "json": ctx.json})
        if isinstance(self.result, CliError):
            raise self.result
        return self.result


@pytest.fixture
def term(h: Harness) -> Iterator[Interactive]:
    t = Interactive(h)
    try:
        yield t
    finally:
        t.close()


@pytest.fixture
def made(h: Harness, monkeypatch: pytest.MonkeyPatch) -> Created:
    return Created(h, monkeypatch)


def ready(h: Harness, term: Interactive) -> None:
    term.doc = h.done_doc(h.artifact())
    h.teardown()


def interactive(h: Harness, *argv: str, **kw: Any) -> Result:
    return h.draft("--idea", "x", "--timeout", "30s", *argv, tty=kw.pop("tty", True),
                   json_out=kw.pop("json_out", False), **kw)  # fmt: skip


def assert_not_asked(term: Interactive) -> None:
    ready_, _, _ = select.select([term.master], [], [], 0.05)
    data = os.read(term.master, 65536) if ready_ else b""
    assert QUESTION.encode() not in data


# --- the offer and its answers ---------------------------------------------------------------


def test_yes_runs_create_for_the_draft_after_the_lease_is_released(
    h: Harness, term: Interactive, made: Created
) -> None:
    ready(h, term)
    with Human(term, b"y\n") as human:
        r = interactive(h)
    assert human.asked.is_set() and r.code == 0, r.err
    (call,) = made.calls
    args = call["args"]
    assert args.draft_id == DRAFT and args.again is False and args.dry_run is False
    assert (args.sprint, args.board, args.type, args.result_file) == (None, None, None, None)
    assert call["leases"] == 0 and call["json"] is False
    assert "CREATED" in r.out
    assert_clean(h)


def test_the_draft_result_is_printed_before_the_question(
    h: Harness, term: Interactive, made: Created
) -> None:
    ready(h, term)
    with Human(term, b"n\n"):
        r = interactive(h)
    assert r.code == 0 and DRAFT[:8] in r.out  # the draft's own summary was printed


@pytest.mark.parametrize("answer", [b"n\n", b"\n", b"yep\n", b"y\nextra\n", b"\x04"])
def test_anything_but_yes_declines_with_exit_0_and_creates_nothing(
    h: Harness, term: Interactive, made: Created, answer: bytes
) -> None:
    ready(h, term)
    with Human(term, answer) as human:
        r = interactive(h)
    assert human.asked.is_set()
    assert r.code == 0 and made.calls == []
    row = h.row()
    assert row is not None and row.status == "ready"
    assert_clean(h)


def test_a_yes_that_create_refuses_exits_with_creates_code(
    h: Harness, term: Interactive, made: Created
) -> None:
    ready(h, term)
    made.result = CliError("refused", "declined at the screen", reason="declined")
    with Human(term, b"yes\n"):
        r = interactive(h)
    assert r.code == 20 and "declined at the screen" in r.err
    row = h.row()
    assert row is not None and row.status == "ready"  # the draft's own stored state is untouched
    assert_clean(h)


def test_a_yes_that_create_fails_midway_keeps_the_exit_code_of_create(
    h: Harness, term: Interactive, made: Created
) -> None:
    ready(h, term)
    made.result = CliError("lower_failed", "ticketctl failed")
    with Human(term, b"y\n"):
        r = interactive(h)
    assert r.code == 12


def test_a_stale_typed_ahead_yes_never_answers_the_offer(
    h: Harness, term: Interactive, made: Created, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(h, term)
    opened: list[int] = []
    real = term._open

    def open_and_type_ahead() -> Tty:
        opened.append(1)
        if len(opened) == 2:  # the offer's terminal: "y" was typed before the question
            os.write(term.master, b"y\n")
        return real()

    monkeypatch.setattr(draft, "open_tty", open_and_type_ahead)
    # Nobody answers the question: without the flush the stale "y" would answer it. With it the
    # prompt waits, and the human ends the input with EOF after 2 s, which declines.
    with Human(term, None, bound=2.0) as human:
        r = interactive(h)
    assert human.asked.is_set() and r.code == 0 and made.calls == []


def test_a_real_signal_between_the_draft_result_and_the_question_exits_with_its_code(
    h: Harness, term: Interactive, made: Created, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(h, term)
    real = cli._report_success
    sent: list[int] = []

    def report_then_signal(*a: Any, **kw: Any) -> int:
        code = real(*a, **kw)
        if not sent:  # the draft's own result is printed; the follow-up has not started
            sent.append(1)
            signal.raise_signal(signal.SIGTERM)
        return code

    got: list[int] = []
    before = signal.signal(signal.SIGTERM, lambda signum, frame: got.append(signum))
    monkeypatch.setattr(cli, "_report_success", report_then_signal)
    try:
        with Human(term, b"y\n", bound=3.0):
            r = interactive(h)
    finally:
        signal.signal(signal.SIGTERM, before)
    assert r.code == 143 and made.calls == [] and got == []
    assert_clean(h)


@pytest.mark.parametrize("code", [130, 129, 143])
def test_a_signal_at_the_offer_exits_with_its_code_and_creates_nothing(
    h: Harness, term: Interactive, made: Created, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    ready(h, term)

    def interrupted(tty: Tty, question: str) -> bool:
        assert question.startswith(QUESTION)
        raise SignalExit(code)

    monkeypatch.setattr(draft.terminal, "prompt", interrupted)
    r = interactive(h)
    assert r.code == code and made.calls == []
    row = h.row()
    assert row is not None and row.status == "ready"
    assert_clean(h)
    for tty in term.terminals:  # the offer's terminal is closed on the signal path too
        with pytest.raises(ValueError):
            _ = tty.fd


def test_the_terminal_of_the_offer_is_closed_on_every_exit(
    h: Harness, term: Interactive, made: Created
) -> None:
    ready(h, term)
    with Human(term, b"n\n"):
        interactive(h)
    assert len(term.terminals) == 2
    for tty in term.terminals:
        with pytest.raises(ValueError):
            _ = tty.fd


def test_a_terminal_that_cannot_be_opened_for_the_offer_skips_it_silently(
    h: Harness, term: Interactive, made: Created, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(h, term)
    opened: list[int] = []
    real = term._open

    def open_once() -> Tty:
        opened.append(1)
        if len(opened) == 2:
            raise CliError("needs_human", "no terminal")
        return real()

    monkeypatch.setattr(draft, "open_tty", open_once)
    r = interactive(h)
    assert r.code == 0 and made.calls == [] and r.err == ""
    assert_clean(h)


def test_a_failure_of_the_terminal_during_the_offer_never_changes_the_draft_exit(
    h: Harness, term: Interactive, made: Created, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(h, term)

    def broken(*a: Any) -> bool:
        raise OSError("terminal gone")

    monkeypatch.setattr(draft.terminal, "prompt", broken)
    r = interactive(h)
    assert r.code == 0 and made.calls == []


# --- when it is never offered ----------------------------------------------------------------


def test_json_output_never_asks(h: Harness, term: Interactive, made: Created) -> None:
    ready(h, term)
    r = interactive(h, json_out=True)
    assert r.code == 0 and made.calls == []
    assert_not_asked(term)


def test_a_result_file_never_asks(
    h: Harness, term: Interactive, made: Created, tmp_path: Path
) -> None:
    ready(h, term)
    r = interactive(h, "--result-file", str(tmp_path / "out.json"))
    assert r.code == 0 and made.calls == []
    assert_not_asked(term)


def test_no_review_never_asks(h: Harness, term: Interactive, made: Created) -> None:
    ready(h, term)
    r = interactive(h, "--no-review")
    assert r.code == 0 and made.calls == []
    assert_not_asked(term)


def test_a_headless_run_never_asks_even_with_a_terminal(
    h: Harness, term: Interactive, made: Created
) -> None:
    h.done(h.artifact())
    h.teardown()
    r = h.headless(tty=True, json_out=False)
    assert r.code == 0 and made.calls == []
    assert_not_asked(term)


def test_no_terminal_never_asks(h: Harness, term: Interactive, made: Created) -> None:
    ready(h, term)
    r = interactive(h, tty=False)  # human_present is false: no /dev/tty
    assert r.code == 0 and made.calls == []
    assert len(term.terminals) == 1  # only the session's terminal was opened
    assert_not_asked(term)


def test_an_automated_actor_never_asks_because_create_is_human_only(
    h: Harness, term: Interactive, made: Created
) -> None:
    ready(h, term)
    r = interactive(h, "--actor", "auto:bot")
    assert r.code == 0 and made.calls == []
    assert_not_asked(term)


def test_a_draft_that_did_not_reach_ready_never_asks(
    h: Harness, term: Interactive, made: Created
) -> None:
    term.doc = h.done_doc(None, outcome="killed")
    term.code = 15
    r = interactive(h)
    assert r.code != 0 and made.calls == []
    assert_not_asked(term)


def test_a_dry_run_never_asks(h: Harness, term: Interactive, made: Created) -> None:
    r = interactive(h, "--dry-run")
    assert r.code == 0 and made.calls == []
    assert_not_asked(term)


# --- the facts and the continuation ----------------------------------------------------------


def test_the_offer_is_a_follow_up_of_the_outcome_not_a_print_inside_the_handler(
    h: Harness, term: Interactive, made: Created, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(h, term)
    seen: list[dict[str, Any]] = []

    def offer(**facts: Any) -> None:
        seen.append({k: v for k, v in facts.items() if k != "ctx"})

    monkeypatch.setattr(draft, "offer_review", offer)
    assert interactive(h).code == 0
    assert seen == [
        {"draft_id": DRAFT, "mode": "interactive", "json": False, "result_file": None,
         "no_review": False}
    ]  # fmt: skip


def test_a_continuation_that_reaches_ready_offers_the_review_too(
    hc: Harness, term: Interactive, made: Created, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_row(hc, "drafting", origin="interactive")
    agent_known(hc, "parked", done_run_with_artifact(hc, "d0" * 16), mode="interactive")
    hc.teardown()
    hc.search()
    hc.form()
    with Human(term, b"y\n") as human:
        r = continue_draft(hc, tty=True, json_out=False)
    assert human.asked.is_set() and r.code == 0, r.err
    (call,) = made.calls
    assert call["args"].draft_id == DRAFT and call["leases"] == 0


def test_a_continuation_with_no_review_never_asks(
    hc: Harness, term: Interactive, made: Created
) -> None:
    store_row(hc, "drafting", origin="interactive")
    agent_known(hc, "parked", done_run_with_artifact(hc, "d0" * 16), mode="interactive")
    hc.teardown()
    hc.search()
    hc.form()
    r = continue_draft(hc, "--no-review", tty=True, json_out=False)
    assert r.code == 0 and made.calls == []
    assert_not_asked(term)
