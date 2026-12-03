"""``browse``: the logic of the draft picker, with no Textual import (design D-41).

The picker is a front end for the commands of the interface and holds no rule of its own:

* the list is ``manage.run_list`` called in process, so the statuses are the data ``list``
  gives (``Model`` keeps no list of statuses);
* every action is the CLI command of the same name run as a child process through the gateway
  (``child_argv``), with a draft id that is a full 32-hex id read from the store and checked
  again here, never displayed text;
* a command that needs the human's terminal (``create``, ``draft --continue``, ``discard``)
  runs through ``run_on_terminal``: the screen is suspended by the caller, the terminal is
  snapshotted and restored, and the child asks its own questions, so the human gate of
  ``create`` is exactly the CLI's;
* the picker writes nothing itself. The intent document (``intent_document``) is the only
  thing it hands back, and ``cli.main`` writes it to ``--result-file``.

``browse_ui`` (the Textual screen) is imported only by ``run``, so every other command and every
test of this module works without the ``tui`` extra.
"""

from __future__ import annotations

import argparse
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Final

from . import gateway, manage, terminal
from .editor import DEFAULT_GRACE, POLL, end_for_signal, forwarded_signals
from .errors import CliError, usage_error
from .gateway import InteractiveStartError
from .grammars import DRAFT_ID_LEN
from .runtime import Context, Outcome
from .sanitize import sanitize

INTENTS: Final = ("create", "continue", "back")
LIST_LIMIT: Final = 100
CHILD_TIMEOUT: Final = 120.0
CHILD_MAX_OUTPUT: Final = 1024 * 1024
SHOWN_TEXT_MAX: Final = 64 * 1024
CUT_MARKER: Final = "\n<...>"
PRUNE_WINDOW: Final = 3.0
"""Seconds the first press of ``P`` waits for the second."""

TUI_HINT: Final = (
    "browse needs the tui extra: uv tool install "
    "'ticket-create[tui] @ git+https://github.com/agent-workflow-kit/ticket-create'"
)

_ID = re.compile(rf"[0-9a-f]{{{DRAFT_ID_LEN}}}")
_PREFIX = re.compile(rf"[0-9a-f]{{6,{DRAFT_ID_LEN}}}")


def valid_draft_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def one_line(text: str | None) -> str:
    """The text through the sanitizer, then on one line (each white space run is one space)."""
    return " ".join(sanitize(text or "").split())


# --- actions and child argument vectors ----------------------------------------------------


@dataclass(frozen=True)
class Action:
    """One key of the picker and the CLI command it runs.

    ``terminal``: the child needs the human's terminal and asks its own questions. ``intent``:
    with ``--result-file`` the key only records this intent and exits.
    """

    key: str
    command: tuple[str, ...]
    needs_draft: bool
    terminal: bool = False
    intent: str | None = None
    help: str = ""


# ``{id}`` stands for the draft id; no action has a skip or ``--json`` flag.
ACTIONS: Final[Mapping[str, Action]] = {
    "show": Action("enter", ("show", "{id}"), True, help="show the draft"),
    "show_body": Action("b", ("show", "{id}", "--body"), True, help="show the draft with its body"),
    "create": Action(
        "c", ("create", "{id}"), True, terminal=True, intent="create", help="create the ticket"
    ),
    "continue": Action(
        "o",
        ("draft", "--continue", "{id}"),
        True,
        terminal=True,
        intent="continue",
        help="continue the draft session",
    ),
    "discard": Action("x", ("discard", "{id}"), True, terminal=True, help="discard the draft"),
    "prune_dry_run": Action(
        "p", ("prune", "--dry-run"), False, help="show what prune would delete"
    ),
    "prune": Action("P", ("prune",), False, help="prune (press twice)"),
}


@dataclass(frozen=True)
class Forward:
    """The global flags the picker passes on, so a child acts as the picker's caller does."""

    config: str | None = None
    actor: str | None = None
    decision_ids: tuple[str, ...] = ()


def forward_from(ctx: Context) -> Forward:
    return Forward(
        config=str(ctx.config_path) if ctx.config_path is not None else None,
        actor=ctx.actor_arg,
        decision_ids=ctx.decision_ids,
    )


def child_program() -> list[str]:
    """This package run as a child. ``-P`` keeps the current directory off the import path."""
    return [sys.executable, "-P", "-m", "ticket_create"]


def child_argv(action: str, draft_id: str | None, fwd: Forward) -> list[str]:
    """The argument vector of ``action``; the only text in it that is not fixed is the draft id,
    which must be a full draft id (``ValueError`` otherwise)."""
    spec = ACTIONS[action]
    if spec.needs_draft:
        if not valid_draft_id(draft_id):
            raise ValueError("a draft action needs a full draft id")
    elif draft_id is not None:
        raise ValueError(f"{action} takes no draft")
    argv = child_program()
    if fwd.config is not None:
        argv += ["--config", fwd.config]
    if fwd.actor is not None:
        argv += ["--actor", fwd.actor]
    for decision in fwd.decision_ids:
        argv += ["--decision-id", decision]
    argv += [draft_id if part == "{id}" and draft_id is not None else part for part in spec.command]
    return argv


# --- rows ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    """One listed draft; every text is already sanitized and on one line."""

    draft_id: str
    status: str
    agent: str
    updated_at: str
    where: str
    title: str

    def matches(self, query: str) -> bool:
        needle = query.lower()
        return needle in self.draft_id or needle in self.title.lower()


def rows_from_list(result: Mapping[str, Any]) -> list[Row]:
    """The rows of a ``list`` result; a row whose id is not a full draft id is dropped."""
    rows: list[Row] = []
    for item in result.get("drafts", ()):
        if not valid_draft_id(item.get("draft_id")):
            continue
        rows.append(
            Row(
                draft_id=item["draft_id"],
                status=one_line(str(item.get("status", ""))),
                agent=one_line(item.get("agent")) or "-",
                updated_at=one_line(item.get("updated_at")),
                where=one_line(f"{item.get('site')}/{item.get('project')}"),
                title=one_line(item.get("title")),
            )
        )
    return rows


def load_rows(ctx: Context, *, include_created: bool) -> list[Row]:
    """``list`` (same function, same process); ``CliError`` when it fails."""
    args = argparse.Namespace(
        status=None, origin=None, all=include_created, limit=LIST_LIMIT, no_agents=False
    )
    return rows_from_list(manage.run_list(ctx, args).result)


# --- the model -----------------------------------------------------------------------------


class Model:
    """Rows, filters and the selection; no I/O and no Textual."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.rows: list[Row] = []
        self.query = ""
        self.status_filter: str | None = None
        self.selected: str | None = None
        self._prune_armed_at: float | None = None

    @property
    def statuses(self) -> tuple[str, ...]:
        """The statuses of the rows read, in order of first appearance (data, not a list)."""
        return tuple(dict.fromkeys(r.status for r in self.rows))

    @property
    def visible(self) -> list[Row]:
        return [
            r
            for r in self.rows
            if (self.status_filter is None or r.status == self.status_filter)
            and (not self.query or r.matches(self.query))
        ]

    def _keep(self, previous: str | None, index: int) -> None:
        shown = self.visible
        ids = [r.draft_id for r in shown]
        if previous in ids:
            self.selected = previous
        elif shown:
            self.selected = shown[min(index, len(shown) - 1)].draft_id
        else:
            self.selected = None

    def _index(self) -> int:
        ids = [r.draft_id for r in self.visible]
        return ids.index(self.selected) if self.selected in ids else 0

    def set_rows(self, rows: Sequence[Row]) -> None:
        previous, index = self.selected, self._index()
        self.rows = list(rows)
        if self.status_filter is not None and self.status_filter not in self.statuses:
            self.status_filter = None
        self._keep(previous, index)

    def set_query(self, query: str) -> None:
        previous, index = self.selected, self._index()
        self.query = query
        self._keep(previous, index)

    def cycle_status(self) -> None:
        choices: list[str | None] = [None, *self.statuses]
        at = choices.index(self.status_filter) if self.status_filter in choices else 0
        previous, index = self.selected, self._index()
        self.status_filter = choices[(at + 1) % len(choices)]
        self._keep(previous, index)

    def clear_filters(self) -> None:
        previous, index = self.selected, self._index()
        self.query = ""
        self.status_filter = None
        self._keep(previous, index)

    def select(self, draft_id: str) -> None:
        if draft_id in {r.draft_id for r in self.visible}:
            self.selected = draft_id

    def move(self, delta: int) -> None:
        shown = self.visible
        if not shown:
            return
        at = self._index()
        self.selected = shown[max(0, min(len(shown) - 1, at + delta))].draft_id

    def focus(self, ref: str) -> str | None:
        """Select the listed draft ``ref`` names (a full id or a prefix of 6 or more characters).

        Returns a notice when nothing or several drafts match; the selection is then unchanged.
        """
        if not _PREFIX.fullmatch(ref):
            return "not a draft id"
        hits = [r.draft_id for r in self.rows if r.draft_id.startswith(ref)]
        if not hits:
            return "no listed draft matches the focus"
        if len(hits) > 1:
            return "several listed drafts match the focus"
        if hits[0] not in {r.draft_id for r in self.visible}:
            self.query = ""
            self.status_filter = None
        self.selected = hits[0]
        return None

    def press_prune(self) -> bool:
        """True on the second press within ``PRUNE_WINDOW`` seconds (the confirmation); the first
        press, or one after the window, only arms it."""
        now = self._clock()
        armed = self._prune_armed_at
        if armed is not None and now - armed <= PRUNE_WINDOW:
            self._prune_armed_at = None
            return True
        self._prune_armed_at = now
        return False

    def cancel_prune(self) -> None:
        self._prune_armed_at = None


# --- the intent ----------------------------------------------------------------------------


def intent_document(intent: str, selected: Sequence[str]) -> dict[str, Any]:
    """``{"intent", "selected"}`` (``schemas/cli/browse.json``); ``ValueError`` otherwise."""
    if intent not in INTENTS:
        raise ValueError("unknown intent")
    chosen = list(selected)
    if not all(valid_draft_id(i) for i in chosen):
        raise ValueError("selected holds only full draft ids")
    if len(chosen) != (0 if intent == "back" else 1):
        raise ValueError(f"{intent} carries {'no draft' if intent == 'back' else 'one draft'}")
    return {"intent": intent, "selected": chosen}


@dataclass(frozen=True)
class AppOutcome:
    """How the screen ended: the intent and selection (``back`` and none by default), or the
    number of the signal that ended it, or an unexpected error's text."""

    intent: str = "back"
    selected: tuple[str, ...] = ()
    signal: int | None = None
    error: str | None = None


# --- child runners -------------------------------------------------------------------------


@dataclass(frozen=True)
class ChildResult:
    """A captured child: its exit code (``None`` when it did not run to an exit), its output as
    sanitized, bounded text and whether the time limit ended it."""

    code: int | None
    text: str
    timed_out: bool = False


def bounded(text: str) -> str:
    clean = sanitize(text)
    if len(clean) <= SHOWN_TEXT_MAX:
        return clean
    return clean[:SHOWN_TEXT_MAX] + CUT_MARKER


def run_captured(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cancel: threading.Event | None = None,
    timeout: float = CHILD_TIMEOUT,
) -> ChildResult:
    """Run a child with no terminal (stdin closed) and capture its output. Never raises."""
    done = gateway.run(argv, env=env, timeout=timeout, max_output=CHILD_MAX_OUTPUT, cancel=cancel)
    text = done.stdout + (("\n" + done.stderr) if done.stderr.strip() else "")
    return ChildResult(done.returncode, bounded(text), done.timed_out)


def run_on_terminal(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    tty: terminal.Tty | None = None,
    grace: float = DEFAULT_GRACE,
    pending: list[int] | None = None,
) -> int | None:
    """Run a child on the human's terminal and return its exit code (negative for a signal,
    ``None`` when it could not be started).

    The caller has left its own screen. The terminal is snapshotted before and restored after
    on every exit (``terminal_session``). SIGTERM and SIGHUP sent to us are forwarded to the
    child's group (SIGKILL after ``grace``) and end the call with ``SignalExit``; SIGINT is
    ignored while the child owns the terminal (a real Ctrl-C reaches the child's foreground
    group). The handlers are installed before the terminal is opened, and a signal that arrived
    before the child starts ends the call without starting it. A caller that installed
    ``forwarded_signals`` itself (before leaving its screen) passes its ``pending`` list.
    """
    with nullcontext(pending) if pending is not None else forwarded_signals() as seen:
        own = tty if tty is not None else terminal.open_tty()
        try:
            with terminal.terminal_session(own):
                if seen:
                    raise terminal.signal_exit(seen[0])
                try:
                    proc = gateway.start_interactive(argv, env=env, tty_fd=own.fd)
                except InteractiveStartError:
                    return None
                try:
                    while True:
                        exited = proc.wait(POLL)
                        if seen:
                            end_for_signal(proc, seen, grace)
                        if exited:
                            break
                finally:
                    proc.close()
                return proc.returncode
        finally:
            if tty is None:
                own.close()


# --- the command ---------------------------------------------------------------------------


def terminal_available(ctx: Context) -> bool:
    """A human is present (``/dev/tty`` opens) and stdin and stdout are terminals, which the
    screen drives."""
    try:
        std = sys.stdin.isatty() and sys.stdout.isatty()
    except (ValueError, OSError):
        std = False
    return std and ctx.human_present()


def textual_available() -> bool:
    """True when Textual (the ``tui`` extra) can be imported."""
    try:
        import textual  # noqa: F401
    except ImportError:
        return False
    return True


def check(ctx: Context, args: argparse.Namespace) -> None:
    """Exit 2 before anything is opened or written: no Textual, then no terminal."""
    if not textual_available():
        raise usage_error("tui_missing", TUI_HINT)
    if not terminal_available(ctx):
        raise usage_error("no_terminal", "browse needs a terminal on stdin and stdout")


def run(ctx: Context, args: argparse.Namespace) -> Outcome:
    from . import browse_ui

    outcome = browse_ui.run_app(ctx, focus=args.focus, record_intents=args.result_file is not None)
    if outcome.signal is not None:
        raise terminal.signal_exit(outcome.signal)
    if outcome.error is not None:
        raise CliError("internal", outcome.error)
    return Outcome(result=intent_document(outcome.intent, outcome.selected))
