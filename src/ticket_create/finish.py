"""The finish step, the signal deferral of the write window and the exit-code rule of ``create``.

One :class:`CreateCall` lives for one ``create`` call (the ``ctx`` of the interface's Create
order). The steps tell it what happened; ``finish`` then runs every part that must run on every
exit, none of them able to skip another:

1. delete the work directory;
2. close every audit ``attempted`` record this call opened (``unknown`` when the answer is not
   known, ``failed`` with the code ``not_sent`` when the call never started);
3. run ``post-create`` exactly once, when a write call was opened, a sprint step ran or an accept
   was recorded (never for a declined, blocked, dry-run or error-before-the-write call);
4. release the lease (compare-and-set on its token), then wait for async hooks and close what the
   call opened.

Writing the result file and the output stays with ``cli.main``, which does it from what ``run``
returns or raises after this finishes. The signal deferral outlives ``finish`` for that: ``run``
registers its release on the context (``Context.finalizers``) and ``cli.main`` runs it after the
output and the result file are written, so a signal in that window never changes the exit code.

The write window. :meth:`open_write` writes the audit ``attempted`` record and from then on
SIGINT, SIGHUP and SIGTERM are remembered, not raised. They stay remembered until
:meth:`end_write` says the call definitely wrote nothing (then the first remembered signal is
raised at once) or until the process ends; ``finish`` defers them as well, so a second Ctrl-C
during the 30-second hook cannot skip the lease release or the result file.

The exit-code rule (:meth:`final_exit`): when a write call may have landed the exit is the write's
own mapped result and a signal never changes it; otherwise it is the remembered signal, otherwise
the step's own exit. A signal exit of ``create`` prints and writes nothing (no error code of the
envelope stands for it), as for ``draft``.

What this module does not do, and who does:

* the attempt transaction and the ``ticketctl create --yes`` call that call ``open_write``,
  ``mark_sent``, ``answer`` and ``end_write``: ``create.write_step`` (issue #37);
* ``accept`` (sets ``accepted``, no ``attempted`` record): ``create.accept_step`` (issue #38);
  the sprint step (sets ``sprint_ran`` and ``sprint_step``): ``ticket_create.sprint``.
"""

from __future__ import annotations

import re
import signal
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import dataclass, field
from types import FrameType
from typing import Any

from . import audit, log, records
from .errors import CliError, internal_error
from .records import RecordInvalid
from .runtime import Outcome
from .terminal import SignalExit, deferral_handlers, put_back, signal_exit

NOT_SENT = "not_sent"
"""The ``code`` of the ``failed`` outcome record of a write call that was never started."""

_TICKET_KEY = r"[A-Z][A-Z0-9_]*-[0-9]+"
_SIGNAL_OF_CODE = {130: signal.SIGINT, 129: signal.SIGHUP, 143: signal.SIGTERM}

Final = Outcome | CliError | SignalExit


@dataclass
class OpenRecord:
    """One audit ``attempted`` record this call opened, until ``finish`` closes it."""

    attempt_id: str
    action: str  # create | sprint_add | link_add
    target: str
    inputs: dict[str, Any]
    decision_ids: tuple[str, ...] | None = None  # None: the call's own (an override adds more)
    may_have_landed: bool = False
    answer: dict[str, Any] | None = None
    closed: bool = False


@dataclass(frozen=True)
class AttemptFacts:
    """What ``post-create`` says about this call's ``ticketctl create --yes`` attempt."""

    outcome: str  # created | reused | failed | unknown
    n: int
    plan_sha256: str
    dedupe_key: str
    key: str | None = None

    def valid_n(self) -> int | None:
        n = self.n
        return n if isinstance(n, int) and not isinstance(n, bool) and n >= 1 else None

    def valid_plan_sha256(self) -> str | None:
        return _matching("sha256", self.plan_sha256)

    def valid_dedupe_key(self) -> str | None:
        return _matching("dedupe_key", self.dedupe_key)


def _matching(pattern: str, value: object) -> str | None:
    """``value`` when it is a string the shape ``pattern`` of ``records`` accepts, else None."""
    if isinstance(value, str) and re.fullmatch(records.DEF_PATTERNS[pattern], value):
        return value
    return None


def _nothing() -> None:
    return None


def _no_hold() -> AbstractContextManager[None]:
    return nullcontext()


@dataclass
class Parts:
    """The parts of the call that ``finish`` runs; each one is optional and independent."""

    delete_workdir: Callable[[], None] = _nothing
    post: Callable[[str, str, Mapping[str, Any]], None] | None = None  # HookRunner.post
    hold: Callable[[], AbstractContextManager[None]] = _no_hold  # keeps the lease while it runs
    release_lease: Callable[[], None] = _nothing
    wait_hooks: Callable[[bool], None] = lambda cancel: None  # async hooks; True cancels them
    close_terminal: Callable[[], None] = _nothing
    close_store: Callable[[], None] = _nothing


@dataclass
class CreateCall:
    """The state of one ``create`` call that the finish step and the exit-code rule read."""

    actor: str
    decision_ids: Sequence[str]
    auditor: audit.AuditWriter | None = None
    logger: log.LogWriter | None = None
    draft_id: str = ""
    site: str = ""
    project: str = ""
    ticket_key: str | None = None
    records: list[OpenRecord] = field(default_factory=lambda: [])
    last_create_attempt: AttemptFacts | None = None
    sprint_ran: bool = False
    sprint_step: str | None = None
    link_ran: bool = False
    link_step: str | None = None
    links_total: int = 0
    """The links the ticket was given (set once the ticket exists); counts only reach a hook."""
    links_done: int = 0
    link_plans: dict[int, tuple[str, str | None]] = field(default_factory=lambda: {})
    """Link number -> (plan hash, provider phrase) of the plans a link step made (result doc)."""
    accepted: bool = False
    pending_signal: int | None = None
    exit: Final | None = None
    _previous: dict[int, Any] = field(default_factory=lambda: {}, repr=False)
    _deferred: bool = field(default=False, repr=False)

    # -- signals

    def _remember(self, signum: int, _frame: FrameType | None) -> None:
        if self.pending_signal is None:
            self.pending_signal = signum

    def defer_signals(self) -> None:
        """SIGINT, SIGHUP and SIGTERM are only remembered from here on (idempotent)."""
        if not self._deferred:
            self._previous = deferral_handlers(self._remember)
            self._deferred = True

    @property
    def deferring(self) -> bool:
        return self._deferred

    def remember(self, signum: int, frame: FrameType | None = None) -> None:
        """Remember ``signum`` as the deferral handler does (the first one stays)."""
        self._remember(signum, frame)

    def restore_signals(self) -> None:
        if self._deferred:
            put_back(self._previous)
            self._previous, self._deferred = {}, False

    def forget_deferral(self) -> None:
        """Clear the deferral state without touching a handler (the caller restores the originals).

        ``restore_signals`` puts back whatever was installed before the deferral, which in
        ``create`` is the raising handlers; a signal landing before the caller restores the
        originals would then raise out of the finalizer.
        """
        self._previous, self._deferred = {}, False

    def _note(self, exc: BaseException) -> None:
        """A signal that reached a part of ``finish`` as an exception is remembered, not raised."""
        if isinstance(exc, SignalExit):
            if exc.signum is not None:
                self._remember(exc.signum, None)
            elif exc.code in _SIGNAL_OF_CODE:
                self._remember(_SIGNAL_OF_CODE[exc.code], None)
        elif isinstance(exc, KeyboardInterrupt):
            self._remember(signal.SIGINT, None)

    # -- the write window

    @property
    def write_may_have_landed(self) -> bool:
        return any(r.may_have_landed for r in self.records)

    def open_write(
        self,
        action: str,
        target: str,
        inputs: Mapping[str, Any],
        *,
        decision_ids: Sequence[str] | None = None,
    ) -> OpenRecord:
        """Write the audit ``attempted`` record, then defer signals (``begin_write``).

        Signals are deferred before the record is written, so none can fall between the record
        and its owner. A failed audit write raises ``AuditWriteError`` with nothing begun (the
        write step maps it to exit 1 before any state change or call). ``decision_ids`` replaces
        the call's own ids on this record and on its outcome record (the ids of an escalation
        override).
        """
        if self.auditor is None:
            raise RuntimeError("the call has no audit writer")
        self.defer_signals()
        ids = None if decision_ids is None else tuple(decision_ids)
        record = OpenRecord(audit.new_attempt_id(), action, target, dict(inputs), ids)
        try:
            self.auditor.append(self._entry("attempted", record, {"outcome": "attempted"}))
        except BaseException:
            if not self.write_may_have_landed and not self.accepted:
                self.restore_signals()  # a pending signal still decides the exit (final_exit)
            raise
        self.records.append(record)
        return record

    def mark_sent(self, record: OpenRecord) -> None:
        """The write call is about to start (or has): it may have landed from here on."""
        record.may_have_landed = True

    def answer(
        self,
        record: OpenRecord,
        outcome: str,
        *,
        key: str | None = None,
        reused: bool | None = None,
        ticketctl_attempt_id: str | None = None,
        code: str | None = None,
    ) -> None:
        """The outcome ``finish`` writes for this record (fixed codes and ids, never text)."""
        result: dict[str, Any] = {"outcome": outcome}
        if key is not None:
            result["key"] = key
        if reused is not None:
            result["reused"] = reused
        if ticketctl_attempt_id is not None:
            result["ticketctl_attempt_id"] = ticketctl_attempt_id
        if code is not None:
            result["code"] = code
        record.answer = result

    def end_write(self, record: OpenRecord) -> None:
        """The call definitely wrote nothing: signals work again and a remembered one is raised."""
        record.may_have_landed = False
        if self.write_may_have_landed or self.accepted:
            return  # an earlier write or an applied accept: keep deferring (a signal never decides)
        self.restore_signals()
        if self.pending_signal is not None:
            raise signal_exit(self.pending_signal)

    def attempt_made(self, facts: AttemptFacts) -> None:
        """This call's ``ticketctl create --yes`` attempt, for ``post-create``."""
        self.last_create_attempt = facts

    # -- the exit-code rule

    def final_exit(self) -> Final:
        """What the call ends with: the write's result, else the signal, else the step's exit."""
        exit_ = self.exit
        if self.write_may_have_landed:
            if isinstance(exit_, Outcome) or (
                isinstance(exit_, CliError) and exit_.code != "internal"
            ):
                return exit_
            return CliError(  # no mapped result (a signal, a bug): never claim either as the exit
                "outcome_unknown", "the outcome of the write is not known", outcome_unknown=True
            )
        if self.accepted and (
            isinstance(exit_, Outcome) or (isinstance(exit_, CliError) and exit_.code == "partial")
        ):
            return exit_  # an applied accept is a result (or a partial): a signal never changes it
        if self.pending_signal is not None:
            return signal_exit(self.pending_signal)
        if exit_ is None:
            return internal_error(RuntimeError("the call ended without a result"))
        return exit_

    def final_code(self) -> int:
        final = self.final_exit()
        if isinstance(final, Outcome):
            return 0
        return final.exit_code if isinstance(final, CliError) else final.code

    # -- post-create

    def post_create_result(self) -> str:
        last = self.last_create_attempt
        sprint_failed = self.sprint_ran and self.sprint_step == "failed"
        links_failed = self.link_ran and self.link_step == "failed"
        sprint_failed = sprint_failed or links_failed  # the result is "partial" for either
        if last is None:  # a sprint- or link-only run, an accept, or a record with no attempt
            if sprint_failed:
                return "partial"
            if self.accepted:
                return "reused"
            if any(r.action == "create" and r.may_have_landed for r in self.records):
                return "unknown"  # the call was sent and no attempt was read back
            return "created" if self.sprint_ran or self.link_ran else "failed"
        if last.outcome in ("created", "reused"):
            return "partial" if sprint_failed else last.outcome
        return last.outcome

    def post_create_fields(self) -> dict[str, Any]:
        last = self.last_create_attempt
        key = self.ticket_key or (last.key if last is not None else None)
        if key is not None and (
            len(key) > records.TICKET_KEY_MAX or not re.fullmatch(_TICKET_KEY, key)
        ):
            key = None  # provider text that is no ticket key never reaches a hook
        step = self.sprint_step if self.sprint_step in ("done", "failed") else "none"
        link_step = self._link_step_word()
        n = None if last is None else last.valid_n()
        sha = None if last is None else last.valid_plan_sha256()
        return {
            "result": self.post_create_result(),
            "site": self.site,
            "project": self.project,
            "key": key,
            "sprint_step": step,
            "link_step": link_step,
            "link_counts": {"total": self.links_total, "done": self.links_done},
            "attempt": {"n": n, "plan_sha256": sha} if n is not None and sha is not None else None,
            "dedupe_key": None if last is None else last.valid_dedupe_key(),
        }

    def _link_step_word(self) -> str:
        """``none`` (no links were given to a ticket), ``done`` or ``failed`` (any link failed or
        was not run, a sprint step that failed first included)."""
        if self.links_total == 0:
            return "none"
        if self.link_step in ("done", "failed"):
            return self.link_step
        return "done" if self.links_done == self.links_total else "failed"

    # -- finish

    def finish(self, parts: Parts) -> None:
        """Every part that must run on every exit. Never raises; each part is independent."""
        self.defer_signals()
        self._part("delete_workdir", parts.delete_workdir)
        self._part("close_records", self._close_records)
        if (
            self.records or self.sprint_ran or self.link_ran or self.accepted
        ) and parts.post is not None:
            post = parts.post
            self._part("post_create", lambda: self._post_create(post, parts.hold))
        self._part("release_lease", parts.release_lease)
        # an async hook is cancelled on a signal or internal-error exit, not on a returned error;
        # computed here so a signal remembered during post-create or the lease release counts
        final = self.final_exit()
        cancel = isinstance(final, SignalExit) or (
            isinstance(final, CliError) and final.code == "internal"
        )
        self._part("wait_hooks", lambda: parts.wait_hooks(cancel))
        self._part("close_terminal", parts.close_terminal)
        self._part("close_store", parts.close_store)

    def _part(self, name: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 - no part may skip another
            self._warn(f"finish_{name}_failed")  # the part's name only, never the error's text
        except BaseException as exc:  # noqa: BLE001 - a signal: remembered, the finish goes on
            self._note(exc)

    def _post_create(
        self,
        post: Callable[[str, str, Mapping[str, Any]], None],
        hold: Callable[[], AbstractContextManager[None]],
    ) -> None:
        fields = self.post_create_fields()
        with ExitStack() as stack:
            try:
                stack.enter_context(hold())  # the lease is renewed while a slow hook runs
            except Exception:  # noqa: BLE001 - the hook still runs, without the renewal
                self._warn("lease_hold_failed")
            post("post-create", self.draft_id, fields)

    def _entry(self, phase: str, record: OpenRecord, result: Mapping[str, Any]) -> audit.AuditEntry:
        return audit.AuditEntry(
            phase=phase,
            attempt_id=record.attempt_id,
            actor=self.actor,
            decision_ids=self.decision_ids if record.decision_ids is None else record.decision_ids,
            action=record.action,
            target=record.target,
            inputs=record.inputs,
            result=result,
        )

    def _close_records(self) -> None:
        for record in self.records:
            if record.closed:
                continue
            record.closed = True
            if record.answer is not None:
                result = record.answer
            elif record.may_have_landed:
                result = {"outcome": "unknown"}
            else:
                result = {"outcome": "failed", "code": NOT_SENT}
            try:
                self._write_outcome(record, result)
            except Exception:  # noqa: BLE001 - one record never leaves the later ones unpaired
                self._warn("audit_outcome_failed")

    def _write_outcome(self, record: OpenRecord, result: Mapping[str, Any]) -> None:
        if self.auditor is None:
            return
        try:
            self.auditor.append(self._entry("outcome", record, result))
            return
        except RecordInvalid:
            pass  # an answer the shape refuses (provider text): the pair still closes, bare
        except audit.AuditWriteError:
            self._warn("audit_outcome_failed")
            return
        try:
            self.auditor.append(self._entry("outcome", record, {"outcome": result["outcome"]}))
        except (audit.AuditWriteError, RecordInvalid):
            self._warn("audit_outcome_failed")

    def note(self, code: str) -> None:
        """A fixed-code ``warning`` log event (a lost one changes nothing)."""
        self._warn(code)

    def _warn(self, code: str) -> None:
        if self.logger is None:
            return
        fields: dict[str, Any] = {"code": code}
        if self.draft_id:
            fields["draft_id"] = self.draft_id
        try:
            self.logger.try_append("warning", level="warn", **fields)
        except RecordInvalid:
            pass


__all__ = ["NOT_SENT", "AttemptFacts", "CreateCall", "OpenRecord", "Parts"]
