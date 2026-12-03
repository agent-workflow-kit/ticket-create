"""The Textual screen of ``browse``, driven by Textual's headless pilot with fake services.

Needs the ``tui`` extra (also in the development group, so CI has it); the logic the screen calls
is tested without Textual in ``test_browse.py``. Nothing here starts a process or opens a
terminal: the list, the captured children and the on-terminal runner are fakes that record what
they were asked to run.
"""

from __future__ import annotations

import asyncio
import signal
import threading
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from rich.text import Text  # noqa: E402
from textual.widgets import DataTable, Static  # noqa: E402

from ticket_create import browse  # noqa: E402
from ticket_create.browse import AppOutcome, ChildResult, Row  # noqa: E402
from ticket_create.browse_ui import BrowseApp  # noqa: E402
from ticket_create.errors import CliError  # noqa: E402
from ticket_create.terminal import SignalExit  # noqa: E402

SIZE = (110, 30)


def ident(n: int) -> str:
    return f"{n:02x}" * 16


def mkrow(n: int, status: str = "ready", title: str = "title") -> Row:
    return Row(ident(n), status, "none", "2026-01-01T00:00:00Z", "s/P", title)


@dataclass
class Fakes:
    rows: list[Row] = field(default_factory=list)
    created_rows: list[Row] = field(default_factory=list)
    fail: str | None = None
    fail_exc: Exception | None = None
    loads: list[bool] = field(default_factory=list)
    captured_argv: list[list[str]] = field(default_factory=list)
    terminal_argv: list[list[str]] = field(default_factory=list)
    captured_text: str = "detail text"
    captured_code: int | None = 0
    terminal_code: int | None = 0
    terminal_raises: BaseException | None = None
    terminal_signal: int | None = None
    release: threading.Event | None = None

    def load(self, include_created: bool) -> list[Row]:
        self.loads.append(include_created)
        if self.fail_exc is not None:
            raise self.fail_exc
        if self.fail is not None:
            raise CliError("internal", self.fail)
        return self.rows + (self.created_rows if include_created else [])

    def captured(self, argv: list[str], cancel: threading.Event) -> ChildResult:
        self.captured_argv.append(argv)
        if self.release is not None:
            self.release.wait(5)
        return ChildResult(self.captured_code, self.captured_text)

    def on_terminal(self, argv: list[str], pending: list[int]) -> int | None:
        self.terminal_argv.append(argv)
        if self.terminal_signal is not None:
            pending.append(self.terminal_signal)  # as the signal handler of the real run would
        if self.terminal_raises is not None:
            raise self.terminal_raises
        return self.terminal_code

    def app(self, **kw: Any) -> BrowseApp:
        return BrowseApp(
            load=self.load,
            captured=self.captured,
            on_terminal=self.on_terminal,
            argv=lambda name, draft_id: browse.child_argv(name, draft_id, browse.Forward()),
            **kw,
        )


def drive(app: BrowseApp, script: Callable[[Any], Awaitable[None]]) -> AppOutcome | None:
    """Run ``script(pilot)`` against the app and return its result (``None``: it is still open)."""

    async def main() -> AppOutcome | None:
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot, lambda: app._loaded_once or bool(app._load_error))
            await script(pilot)
            await pilot.pause()
        return app.return_value

    return asyncio.run(main())


async def settle(pilot: Any, condition: Callable[[], bool]) -> None:
    for _ in range(200):
        if condition():
            return
        await pilot.pause(0.02)
    raise AssertionError("the screen did not reach the expected state")


def shown_ids(app: BrowseApp) -> list[str]:
    table = app.query_one("#table", DataTable)
    return [k.value or "" for k in table.rows]


@pytest.fixture(autouse=True)
def _suspend_works(monkeypatch: pytest.MonkeyPatch) -> None:
    """The headless driver cannot hand the terminal over; the real hand-over is tested on a
    pseudo-terminal (``test_browse_pty.py``)."""
    monkeypatch.setattr(BrowseApp, "suspend", lambda self: nullcontext())


# --- the list ------------------------------------------------------------------------------


def test_the_rows_are_drawn_with_the_first_selected_and_the_age_of_the_data() -> None:
    fakes = Fakes(rows=[mkrow(1, title="first"), mkrow(2, title="second")])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        assert shown_ids(app) == [ident(1), ident(2)]
        assert app.model.selected == ident(1)
        assert "listed" in app._status_text()
        assert app.title == "ticket-create browse"

    drive(app, script)


def test_an_empty_list_has_its_own_text() -> None:
    app = Fakes().app()

    async def script(pilot: Any) -> None:
        assert "no drafts" in app._empty_text()

    drive(app, script)


def test_a_failed_first_read_is_an_error_state_not_a_blank_screen() -> None:
    fakes = Fakes(fail="state directory is not readable")
    app = fakes.app()

    async def script(pilot: Any) -> None:
        assert "could not be read" in app._empty_text()
        assert "LAST READ FAILED" in app._status_text()
        assert "state directory is not readable" in app._status_text()

    drive(app, script)


def test_a_failed_refresh_keeps_the_old_rows_and_says_so() -> None:
    fakes = Fakes(rows=[mkrow(1)])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        fakes.fail = "boom"
        await pilot.press("r")
        await settle(pilot, lambda: bool(app._load_error))
        assert shown_ids(app) == [ident(1)]
        assert "LAST READ FAILED" in app._status_text()
        fakes.fail = None
        await pilot.press("r")
        await settle(pilot, lambda: not app._load_error)

    drive(app, script)


def test_the_selection_stays_on_the_same_draft_across_a_refresh() -> None:
    fakes = Fakes(rows=[mkrow(1), mkrow(2), mkrow(3)])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("down")
        assert app.model.selected == ident(2)
        fakes.rows = [mkrow(9), mkrow(2), mkrow(1), mkrow(3)]
        before = len(fakes.loads)
        await pilot.press("r")
        await settle(pilot, lambda: len(fakes.loads) > before and shown_ids(app)[0] == ident(9))
        assert app.model.selected == ident(2)

    drive(app, script)


def test_the_statuses_offered_by_the_filter_are_the_ones_listed() -> None:
    fakes = Fakes(rows=[mkrow(1, "ready"), mkrow(2, "links_failed"), mkrow(3, "future_status")])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        seen = []
        for _ in range(4):
            await pilot.press("f")
            seen.append((app.model.status_filter, len(shown_ids(app))))
        assert seen == [("ready", 1), ("links_failed", 1), ("future_status", 1), (None, 3)]

    drive(app, script)


def test_a_toggles_created_drafts_through_the_list() -> None:
    fakes = Fakes(rows=[mkrow(1)], created_rows=[mkrow(2, "created")])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("a")
        await settle(pilot, lambda: shown_ids(app) == [ident(1), ident(2)])
        assert fakes.loads == [False, True]
        await pilot.press("a")
        await settle(pilot, lambda: shown_ids(app) == [ident(1)])

    drive(app, script)


def test_the_text_filter_narrows_the_rows_and_escape_clears_it() -> None:
    fakes = Fakes(rows=[mkrow(1, title="fix login"), mkrow(2, title="other")])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("slash", *"login")
        await pilot.pause()
        assert shown_ids(app) == [ident(1)]
        await pilot.press("escape")
        await pilot.pause()
        assert shown_ids(app) == [ident(1), ident(2)] and app.model.query == ""

    drive(app, script)


def test_keys_typed_in_the_filter_are_text_not_actions() -> None:
    fakes = Fakes(rows=[mkrow(1)])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("slash", "q", "c", "x")
        await pilot.pause()
        assert app.model.query == "qcx" and fakes.terminal_argv == []

    assert drive(app, script) is None


# --- focus ---------------------------------------------------------------------------------


def test_focus_selects_the_draft_and_loads_its_detail() -> None:
    fakes = Fakes(rows=[mkrow(1), mkrow(2)])
    app = fakes.app(focus=ident(2)[:8])

    async def script(pilot: Any) -> None:
        await settle(pilot, lambda: bool(fakes.captured_argv))
        assert app.model.selected == ident(2)
        assert fakes.captured_argv[0][-2:] == ["show", ident(2)]

    drive(app, script)


def test_an_unknown_focus_is_a_notice_and_changes_nothing() -> None:
    fakes = Fakes(rows=[mkrow(1), mkrow(2)])
    app = fakes.app(focus="ffffff")

    async def script(pilot: Any) -> None:
        assert app.model.selected == ident(1)
        assert "no listed draft" in app._notice
        assert fakes.captured_argv == []

    assert drive(app, script) is None


# --- the detail pane and the commands run as children --------------------------------------


def test_enter_runs_show_and_b_runs_show_with_the_body() -> None:
    fakes = Fakes(rows=[mkrow(1)])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("enter")
        await settle(pilot, lambda: len(fakes.captured_argv) == 1)
        await settle(pilot, lambda: app._detail.plain == "detail text")
        await pilot.press("b")
        await settle(pilot, lambda: len(fakes.captured_argv) == 2)

    drive(app, script)
    assert [a[-2:] for a in fakes.captured_argv[:1]] == [["show", ident(1)]]
    assert fakes.captured_argv[1][-3:] == ["show", ident(1), "--body"]


def test_child_text_is_drawn_as_plain_text_never_as_markup() -> None:
    hostile = "[red]not red[/red] [link=https://x]click[/link] \\[escaped]"
    fakes = Fakes(rows=[mkrow(1)], captured_text=hostile)
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("b")
        await settle(pilot, lambda: app._detail.plain == hostile)
        content = app.query_one("#detail", Static).content
        assert isinstance(content, Text) and content.plain == hostile

    drive(app, script)


def test_a_slow_show_for_another_draft_does_not_replace_the_detail() -> None:
    fakes = Fakes(rows=[mkrow(1), mkrow(2)])
    fakes.release = threading.Event()
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("enter")
        await settle(pilot, lambda: len(fakes.captured_argv) == 1)
        await pilot.press("down")
        assert fakes.release is not None
        fakes.release.set()
        await settle(pilot, lambda: "show exited 0" in app._status_text())
        assert app._detail.plain == ""  # nothing was shown: the text was for the other draft
        assert "running" not in app._status_text()

    drive(app, script)


def test_prune_needs_the_key_twice_and_any_other_command_key_cancels() -> None:
    fakes = Fakes(rows=[mkrow(1)])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("P")
        assert fakes.captured_argv == [] and "press P again" in app._status_text()
        await pilot.press("r")  # cancels
        await pilot.press("P")
        assert fakes.captured_argv == []
        await pilot.press("P")
        await settle(pilot, lambda: len(fakes.captured_argv) == 1)
        assert (
            fakes.captured_argv[0][-1:] == ["prune"] and "--dry-run" not in fakes.captured_argv[0]
        )
        await pilot.press("p")
        await settle(pilot, lambda: len(fakes.captured_argv) == 2)
        assert fakes.captured_argv[1][-2:] == ["prune", "--dry-run"]

    drive(app, script)


def test_a_command_with_nothing_selected_runs_nothing() -> None:
    fakes = Fakes()
    app = fakes.app()

    async def script(pilot: Any) -> None:
        for key in ("c", "o", "x", "enter", "b"):
            await pilot.press(key)
        assert "no draft selected" in app._status_text()
        assert fakes.captured_argv == [] and fakes.terminal_argv == []

    assert drive(app, script) is None


# --- the commands that need the human's terminal -------------------------------------------


@pytest.mark.parametrize(
    ("key", "tail"),
    [
        ("c", ["create", ident(1)]),
        ("o", ["draft", "--continue", ident(1)]),
        ("x", ["discard", ident(1)]),
    ],
)
def test_terminal_keys_run_the_cli_command_on_the_terminal_and_read_the_list_again(
    key: str, tail: list[str]
) -> None:
    fakes = Fakes(rows=[mkrow(1)], terminal_code=20)
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press(key)
        await settle(pilot, lambda: len(fakes.loads) == 2)

    assert drive(app, script) is None
    (argv,) = fakes.terminal_argv
    assert argv[len(browse.child_program()) :] == tail
    assert "--yes" not in argv
    assert "exited 20" in app._status_text()
    assert fakes.captured_argv == []


def test_a_command_that_could_not_start_is_reported() -> None:
    fakes = Fakes(rows=[mkrow(1)], terminal_code=None)
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("c")
        await settle(pilot, lambda: "did not start" in app._status_text())

    drive(app, script)


def test_a_terminal_that_cannot_be_handed_over_runs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from textual.app import SuspendNotSupported

    def refuse(self: BrowseApp) -> Any:
        raise SuspendNotSupported("no")

    monkeypatch.setattr(BrowseApp, "suspend", refuse)
    fakes = Fakes(rows=[mkrow(1)])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("c")
        assert "cannot be handed" in app._status_text() and fakes.terminal_argv == []

    assert drive(app, script) is None


def test_a_signal_during_a_terminal_command_ends_the_picker_with_that_signal() -> None:
    fakes = Fakes(rows=[mkrow(1)], terminal_raises=SignalExit(143, int(signal.SIGTERM)))
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("c")
        await pilot.pause()

    assert drive(app, script) == AppOutcome(signal=int(signal.SIGTERM))


# --- result file mode: the keys only record the intent -------------------------------------


@pytest.mark.parametrize(("key", "intent"), [("c", "create"), ("o", "continue")])
def test_with_a_result_file_create_and_continue_only_record_the_intent(
    key: str, intent: str
) -> None:
    fakes = Fakes(rows=[mkrow(1), mkrow(2)])
    app = fakes.app(record_intents=True)

    async def script(pilot: Any) -> None:
        await pilot.press("down", key)
        await pilot.pause()

    assert drive(app, script) == AppOutcome(intent, (ident(2),))
    assert fakes.terminal_argv == [] and fakes.captured_argv == []


def test_with_a_result_file_discard_still_runs_inside_the_picker() -> None:
    fakes = Fakes(rows=[mkrow(1)])
    app = fakes.app(record_intents=True)

    async def script(pilot: Any) -> None:
        await pilot.press("x")
        await settle(pilot, lambda: len(fakes.terminal_argv) == 1)

    assert drive(app, script) is None


# --- leaving -------------------------------------------------------------------------------


def test_q_leaves_with_back() -> None:
    app = Fakes(rows=[mkrow(1)]).app()

    async def script(pilot: Any) -> None:
        await pilot.press("q")

    assert drive(app, script) == AppOutcome("back", ())


def test_ctrl_c_is_the_sigint_exit() -> None:
    app = Fakes(rows=[mkrow(1)]).app()

    async def script(pilot: Any) -> None:
        await pilot.press("ctrl+c")

    assert drive(app, script) == AppOutcome(signal=int(signal.SIGINT))


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_a_signal_leaves_with_its_number_and_stops_the_children(sig: signal.Signals) -> None:
    app = Fakes(rows=[mkrow(1)]).app()

    async def script(pilot: Any) -> None:
        app._on_signal(sig)

    assert drive(app, script) == AppOutcome(signal=int(sig))
    assert app._cancel.is_set()


def test_help_lists_the_keys() -> None:
    app = Fakes(rows=[mkrow(1)]).app()

    async def script(pilot: Any) -> None:
        await pilot.press("question_mark")
        assert "q quit" in app._detail.plain and "press twice" in app._detail.plain

    drive(app, script)


# --- review round 1 ------------------------------------------------------------------------

HOSTILE = "\x1b[2J\x1b]0;pwned\x07evil\nnext [red]x[/red]"


def test_ctrl_q_is_the_same_quit_as_q() -> None:
    app = Fakes(rows=[mkrow(1)]).app()

    async def script(pilot: Any) -> None:
        await pilot.press("ctrl+q")

    assert drive(app, script) == AppOutcome("back", ())


def test_the_command_palette_is_off_so_ctrl_p_does_nothing_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "private-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(home)
    app = Fakes(rows=[mkrow(1)]).app()

    async def script(pilot: Any) -> None:
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert len(app.screen_stack) == 1
        assert app.use_command_palette is False

    assert drive(app, script) is None
    assert list(home.iterdir()) == []


def test_the_screen_uses_the_terminal_colours() -> None:
    app = Fakes(rows=[mkrow(1)]).app()

    async def script(pilot: Any) -> None:
        assert app.ansi_color is True and app.native_ansi_color
        assert app.theme == "ansi-dark"

    drive(app, script)


@pytest.mark.parametrize("title", ["[red]x[/red]", "[link=http://x]y[/link]", "\\[escaped]"])
def test_a_markup_like_title_is_a_plain_text_cell_with_no_spans(title: str) -> None:
    app = Fakes(rows=[mkrow(1, title=title)]).app()

    async def script(pilot: Any) -> None:
        table = app.query_one("#table", DataTable)
        cell = table.get_cell(ident(1), table.ordered_columns[-1].key)
        assert isinstance(cell, Text)
        assert cell.plain == title and cell.spans == []

    drive(app, script)


def test_every_cell_is_a_text_with_no_spans() -> None:
    app = Fakes(rows=[mkrow(1, title="[b]t[/b]")]).app()

    async def script(pilot: Any) -> None:
        table = app.query_one("#table", DataTable)
        cells = table.get_row(ident(1))
        assert len(cells) == 6
        assert all(isinstance(c, Text) and c.spans == [] for c in cells)

    drive(app, script)


def test_a_hostile_load_error_is_sanitized_everywhere_it_is_shown() -> None:
    app = Fakes(fail=HOSTILE).app()

    async def script(pilot: Any) -> None:
        shown = app._status_text()
        assert "\x1b" not in app._load_error and "\x07" not in app._load_error
        assert "\x1b" not in shown and "\x07" not in shown
        assert "<U+001B>" in app._load_error
        status = app.query_one("#status", Static).content
        assert isinstance(status, Text) and "\x1b" not in status.plain

    drive(app, script)


def test_a_hostile_exception_name_is_sanitized_too() -> None:
    name = "Bad\x1b[2JError"
    app = Fakes(fail_exc=type(name, (Exception,), {})("x")).app()

    async def script(pilot: Any) -> None:
        assert app._load_error == "Bad<U+001B>[2JError"

    drive(app, script)


def test_a_hostile_notice_is_sanitized_on_one_line_and_bounded() -> None:
    app = Fakes(rows=[mkrow(1)]).app()

    async def script(pilot: Any) -> None:
        app._say(HOSTILE + "z" * 500)
        assert "\x1b" not in app._notice and "\x07" not in app._notice and "\n" not in app._notice
        assert "<U+001B>" in app._notice and len(app._notice) <= 200
        status = app.query_one("#status", Static).content
        assert isinstance(status, Text) and "\x1b" not in status.plain and "\n" not in status.plain

    drive(app, script)


def test_a_notice_from_a_child_failure_has_no_child_text() -> None:
    fakes = Fakes(rows=[mkrow(1)], captured_text=HOSTILE, captured_code=7)
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("enter")
        await settle(pilot, lambda: "show exited 7" in app._status_text())
        assert "\x1b" not in app._status_text() and "pwned" not in app._status_text()

    drive(app, script)


def test_the_running_notice_is_replaced_even_when_the_selection_moved() -> None:
    fakes = Fakes(rows=[mkrow(1), mkrow(2)])
    fakes.release = threading.Event()
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("enter")
        await settle(pilot, lambda: "running show" in app._status_text())
        await pilot.press("down")
        assert fakes.release is not None
        fakes.release.set()
        await settle(pilot, lambda: "running" not in app._status_text())
        assert "show exited 0" in app._status_text()

    drive(app, script)


def test_the_first_prune_press_expires() -> None:
    now = [10.0]
    fakes = Fakes(rows=[mkrow(1)])
    app = fakes.app(clock=lambda: now[0])

    async def script(pilot: Any) -> None:
        await pilot.press("P")
        now[0] += browse.PRUNE_WINDOW + 1
        await pilot.press("P")  # late: a first press again
        assert fakes.captured_argv == []
        await pilot.press("P")
        await settle(pilot, lambda: len(fakes.captured_argv) == 1)

    drive(app, script)


@pytest.mark.parametrize("other", ["down", "up", "end", "tab"])
def test_a_cursor_or_other_key_disarms_prune(other: str) -> None:
    fakes = Fakes(rows=[mkrow(1), mkrow(2)])
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("P", other, "P")
        assert fakes.captured_argv == []  # the second P is a first press
        await pilot.press("P")
        await settle(pilot, lambda: len(fakes.captured_argv) == 1)

    drive(app, script)


def test_a_signal_that_arrives_while_a_command_runs_ends_the_picker_after_it() -> None:
    fakes = Fakes(rows=[mkrow(1)], terminal_signal=int(signal.SIGTERM))
    app = fakes.app()

    async def script(pilot: Any) -> None:
        await pilot.press("c")
        await pilot.pause()

    assert drive(app, script) == AppOutcome(signal=int(signal.SIGTERM))


def test_the_raise_handlers_are_back_right_after_the_screen_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    from tests.test_browse import context
    from ticket_create import browse_ui, terminal

    seen: dict[signal.Signals, Any] = {}

    def fake_run(self: BrowseApp, *a: Any, **k: Any) -> AppOutcome:
        # the event loop's close gives the signals back to the defaults
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        return AppOutcome()

    @contextmanager
    def fake_session(tty: Any) -> Any:
        yield
        # this is the rest of the block run_app holds open after the screen returned
        seen.update(
            {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)}
        )

    class FakeTty:
        fd = -1

        def __enter__(self) -> FakeTty:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)}
    monkeypatch.setattr(BrowseApp, "run", fake_run)
    monkeypatch.setattr(terminal, "open_tty", lambda: FakeTty())
    monkeypatch.setattr(terminal, "terminal_session", fake_session)
    assert browse_ui.run_app(context(), focus=None, record_intents=False) == AppOutcome()
    for sig, handler in seen.items():
        assert callable(handler) and handler not in (signal.default_int_handler,), sig
        with pytest.raises(SignalExit):
            handler(int(sig), None)
    assert {s: signal.getsignal(s) for s in seen} == before  # and the old ones come back
