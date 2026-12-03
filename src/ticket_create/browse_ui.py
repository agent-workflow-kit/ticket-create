"""The Textual screen of ``browse``: a thin layer over ``browse`` (design D-41).

Everything that decides what runs, with which arguments and what is written lives in
``browse`` and is tested without Textual. This module only draws the model, turns keys into
calls of it and hands blocking work (the list read, a captured child) to daemon threads that
answer with messages. Every string drawn is a ``rich.text.Text`` (never markup) and has passed
the sanitizer in ``browse``.

The screen never reads a key or draws while a child owns the terminal: ``App.suspend`` leaves
raw mode and the alternate screen, ``browse.run_on_terminal`` runs the child, and the screen
comes back afterwards.
"""

from __future__ import annotations

import asyncio
import signal
import threading
import time
from collections.abc import Callable
from typing import Any, ClassVar

from rich.text import Text
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.events import Key
from textual.message import Message
from textual.widgets import DataTable, Footer, Header, Input, Static

from . import browse, terminal
from .browse import ACTIONS, AppOutcome, ChildResult, Model, Row
from .editor import forwarded_signals
from .errors import CliError
from .runtime import Context
from .sanitize import sanitize
from .terminal import SignalExit

Loader = Callable[[bool], list[Row]]
Captured = Callable[[list[str], threading.Event], ChildResult]
OnTerminal = Callable[[list[str], list[int]], int | None]
ArgvBuilder = Callable[[str, str | None], list[str]]

HELP = (
    "q quit   ? this help   r refresh   / filter   escape clear filters\n"
    "f cycle the status filter   a show or hide created drafts\n"
    "enter show the draft   b show it with its body\n"
    "c create the ticket   o continue the draft session   x discard the draft\n"
    "p prune --dry-run   P prune (press twice)\n"
    "create, continue and discard run on your terminal and ask their own questions"
)


class Loaded(Message):
    def __init__(self, seq: int, rows: list[Row] | None, error: str) -> None:
        super().__init__()
        self.seq, self.rows, self.error = seq, rows, error


class ChildDone(Message):
    def __init__(self, action: str, draft_id: str | None, result: ChildResult) -> None:
        super().__init__()
        self.action, self.draft_id, self.result = action, draft_id, result


def _cell(text: str) -> Text:
    return Text(text, no_wrap=True, overflow="ellipsis")


class BrowseApp(App[AppOutcome]):
    """The picker screen. ``load``, ``captured``, ``on_terminal`` and ``argv`` are the seams the
    tests replace; ``run_app`` fills them with the real ones."""

    TITLE = "ticket-create browse"
    ENABLE_COMMAND_PALETTE = False  # its screenshot command would write drafts' titles to disk
    CSS = """
    #table { height: 2fr; }
    #empty { height: auto; padding: 0 1; }
    #filter { display: none; }
    #detail-box { height: 1fr; border-top: solid $primary; }
    #status { height: 1; padding: 0 1; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "quit_picker", "Quit"),
        Binding("ctrl+q", "quit_picker", "Quit", show=False, priority=True),
        Binding("question_mark", "help", "Help"),
        Binding("r", "refresh", "Refresh"),
        Binding("slash", "filter", "Filter"),
        Binding("escape", "clear", "Clear", show=False),
        Binding("f", "cycle_status", "Status", show=False),
        Binding("a", "toggle_created", "Created", show=False),
        Binding("b", "show_body", "Body", show=False),
        Binding("c", "create", "Create"),
        Binding("o", "continue_draft", "Continue"),
        Binding("x", "discard", "Discard"),
        Binding("p", "prune_dry_run", "Prune?", show=False),
        Binding("P", "prune", "Prune", show=False),
        Binding("ctrl+c", "interrupt", "Interrupt", show=False, priority=True),
    ]

    def __init__(
        self,
        *,
        load: Loader,
        captured: Captured,
        on_terminal: OnTerminal,
        argv: ArgvBuilder,
        focus: str | None = None,
        record_intents: bool = False,
        handle_signals: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(ansi_color=True)  # the terminal's own colours, no opaque theme
        self.model = Model(clock)
        self._load, self._captured, self._on_terminal, self._argv = (
            load,
            captured,
            on_terminal,
            argv,
        )
        self._focus = focus
        self._record_intents = record_intents
        self._handle_signals = handle_signals
        self._include_created = False
        self._seq = 0
        self._loaded_once = False
        self._load_error = ""
        self._listed_at = ""
        self._notice = ""
        self._detail = Text("")
        self._rebuilding = False
        self._cancel = threading.Event()

    # --- layout ------------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        table: DataTable[Text] = DataTable(id="table", cursor_type="row", zebra_stripes=False)
        yield table
        yield Static(id="empty")
        yield Input(
            placeholder="filter by id or title (enter keeps it, escape clears)", id="filter"
        )
        with VerticalScroll(id="detail-box"):
            yield Static(id="detail")
        yield Static(id="status")
        yield Footer()

    async def on_mount(self) -> None:
        self.theme = "ansi-dark"  # default colours of the terminal, no opaque background
        table = self.query_one("#table", DataTable)
        table.add_columns("id", "status", "agent", "updated", "where", "title")
        table.focus()
        if self._handle_signals:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
                loop.add_signal_handler(sig, self._on_signal, sig)
        self._draw()
        self._start_load()

    def on_unmount(self) -> None:
        self._cancel.set()  # stop a captured child; a list read in flight only reads
        if self._handle_signals:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
                try:
                    loop.remove_signal_handler(sig)
                except (ValueError, RuntimeError, NotImplementedError):
                    pass

    # --- drawing -----------------------------------------------------------------------

    def _draw(self) -> None:
        table = self.query_one("#table", DataTable)
        self._rebuilding = True
        try:
            table.clear()
            for row in self.model.visible:
                table.add_row(
                    _cell(row.draft_id[:8]),
                    _cell(row.status),
                    _cell(row.agent),
                    _cell(row.updated_at),
                    _cell(row.where),
                    _cell(row.title),
                    key=row.draft_id,
                )
            if self.model.selected is not None:
                table.move_cursor(row=table.get_row_index(self.model.selected), animate=False)
        finally:
            self._rebuilding = False
        self.query_one("#empty", Static).update(Text(self._empty_text()))
        self.query_one("#detail", Static).update(self._detail)
        self.query_one("#status", Static).update(Text(self._status_text(), no_wrap=True))

    def _empty_text(self) -> str:
        if self.model.visible:
            return ""
        if not self._loaded_once:
            return self._load_error and "the drafts could not be read" or "reading drafts..."
        if self.model.rows:
            return "no draft matches the filters (escape clears them)"
        return "no drafts" + ("" if self._include_created else " (a shows created drafts)")

    def _status_text(self) -> str:
        parts = []
        if self._notice:
            parts.append(self._notice)
        if self._load_error:
            parts.append(f"LAST READ FAILED: {self._load_error}")
        if self._listed_at:
            parts.append(f"listed {self._listed_at}")
        if self.model.status_filter or self.model.query:
            filt = [
                x
                for x in (self.model.status_filter, self.model.query and f"/{self.model.query}")
                if x
            ]
            parts.append("filter " + " ".join(filt))
        return "  |  ".join(parts)

    def _say(self, text: str) -> None:
        self._notice = sanitize(" ".join(text.split()))[:200]
        self.query_one("#status", Static).update(Text(self._status_text(), no_wrap=True))

    def _set_detail(self, text: str) -> None:
        self._detail = Text(text)
        self.query_one("#detail", Static).update(self._detail)

    # --- loading -----------------------------------------------------------------------

    def _start_load(self) -> None:
        self._seq += 1
        seq, include = self._seq, self._include_created

        def work() -> None:
            try:
                rows = self._load(include)
                self.post_message(Loaded(seq, rows, ""))
            except CliError as err:
                self.post_message(Loaded(seq, None, sanitize(err.message)[:120]))
            except Exception as exc:  # noqa: BLE001 - a read problem is a state of the screen
                self.post_message(Loaded(seq, None, sanitize(type(exc).__name__)))

        threading.Thread(target=work, name="browse-load", daemon=True).start()

    def on_loaded(self, message: Loaded) -> None:
        if message.seq != self._seq:
            return  # a newer read is on its way
        if message.rows is None:
            self._load_error = message.error or "unknown error"
        else:
            self._load_error = ""
            self._loaded_once = True
            self._listed_at = time.strftime("%H:%M:%S")
            self.model.set_rows(message.rows)
            if self._focus is not None:
                ref, self._focus = self._focus, None
                notice = self.model.focus(ref)
                if notice is None:
                    self._draw()
                    self._run_captured("show")
                    return
                self._notice = notice
        self._draw()

    # --- keys --------------------------------------------------------------------------

    def _after(self) -> None:
        self.model.cancel_prune()

    def on_key(self, event: Key) -> None:
        if event.key != "P":
            self.model.cancel_prune()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        key = event.row_key.value
        if not self._rebuilding and key is not None:
            self.model.select(key)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value
        if key is not None:
            self.model.select(key)
            self._run_captured("show")

    def action_quit_picker(self) -> None:
        self._finish(AppOutcome())

    def action_interrupt(self) -> None:
        self._finish(AppOutcome(signal=int(signal.SIGINT)))

    def _on_signal(self, sig: signal.Signals) -> None:
        self._finish(AppOutcome(signal=int(sig)))

    def _finish(self, outcome: AppOutcome) -> None:
        self._cancel.set()
        self.exit(outcome)

    def action_help(self) -> None:
        self._after()
        self._set_detail(HELP)

    def action_refresh(self) -> None:
        self._after()
        self._say("refreshing")
        self._start_load()

    def action_filter(self) -> None:
        self._after()
        box = self.query_one("#filter", Input)
        box.styles.display = "block"
        box.value = self.model.query
        box.focus()

    def action_clear(self) -> None:
        self._after()
        self.model.clear_filters()
        box = self.query_one("#filter", Input)
        box.value = ""
        box.styles.display = "none"
        self.query_one("#table", DataTable).focus()
        self._draw()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.model.set_query(event.value)
        self._draw()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.query_one("#table", DataTable).focus()

    def action_cycle_status(self) -> None:
        self._after()
        self.model.cycle_status()
        self._draw()

    def action_toggle_created(self) -> None:
        self._after()
        self._include_created = not self._include_created
        self._say("created drafts " + ("shown" if self._include_created else "hidden"))
        self._start_load()

    def action_show_body(self) -> None:
        self._run_captured("show_body")

    def action_create(self) -> None:
        self._run_draft_action("create")

    def action_continue_draft(self) -> None:
        self._run_draft_action("continue")

    def action_discard(self) -> None:
        self._run_draft_action("discard")

    def action_prune_dry_run(self) -> None:
        self._after()
        self._run_captured("prune_dry_run")

    def action_prune(self) -> None:
        if self.model.press_prune():
            self._run_captured("prune")
        else:
            self._say(
                f"press P again within {browse.PRUNE_WINDOW:g} seconds to run prune; "
                "any other key cancels"
            )

    # --- running commands --------------------------------------------------------------

    def _chosen(self, name: str) -> str | None | bool:
        """The draft id for ``name``, ``None`` when it needs none, ``False`` (with a notice)
        when it needs one and nothing is selected."""
        if not ACTIONS[name].needs_draft:
            return None
        if self.model.selected is None:
            self._say("no draft selected")
            return False
        return self.model.selected

    def _run_captured(self, name: str) -> None:
        self._after()
        chosen = self._chosen(name)
        if chosen is False:
            return
        draft_id = chosen if isinstance(chosen, str) else None
        argv = self._argv(name, draft_id)
        self._say(f"running {' '.join(ACTIONS[name].command[:1])}...")

        def work() -> None:
            result = self._captured(argv, self._cancel)
            self.post_message(ChildDone(name, draft_id, result))

        threading.Thread(target=work, name="browse-child", daemon=True).start()

    def on_child_done(self, message: ChildDone) -> None:
        verb = ACTIONS[message.action].command[0]
        code = message.result.code
        outcome = (
            "timed out"
            if message.result.timed_out
            else ("did not run" if code is None else f"exited {code}")
        )
        if message.action in ("show", "show_body"):
            if message.draft_id == self.model.selected:  # else: the text is for another draft
                self._set_detail(message.result.text or f"({verb} printed nothing)")
        else:
            self._set_detail(message.result.text or f"({verb} printed nothing)")
            self._start_load()
        self._say(f"{verb} {outcome}")

    def _run_draft_action(self, name: str) -> None:
        self._after()
        chosen = self._chosen(name)
        if not isinstance(chosen, str):
            return
        spec = ACTIONS[name]
        if self._record_intents and spec.intent is not None:
            self._finish(AppOutcome(spec.intent, (chosen,)))
            return
        argv = self._argv(name, chosen)
        try:
            with forwarded_signals() as pending:
                with self.suspend():
                    code = self._on_terminal(argv, pending)
                if pending:  # a signal in the moments around the command is never lost
                    raise terminal.signal_exit(pending[0])
        except SignalExit as sig:
            self._finish(AppOutcome(signal=sig.signum or int(signal.SIGTERM)))
            return
        except SuspendNotSupported:
            self._say("this terminal cannot be handed to a command")
            return
        verb = spec.command[0]
        self._say(f"{verb} {'did not start' if code is None else f'exited {code}'}")
        self._start_load()


def run_app(ctx: Context, *, focus: str | None, record_intents: bool) -> AppOutcome:
    """Run the picker on the human's terminal and return how it ended."""
    fwd = browse.forward_from(ctx)
    env = dict(ctx.env)
    app = BrowseApp(
        load=lambda include: browse.load_rows(ctx, include_created=include),
        captured=lambda argv, cancel: browse.run_captured(argv, env=env, cancel=cancel),
        on_terminal=lambda argv, pending: browse.run_on_terminal(argv, env=env, pending=pending),
        argv=lambda name, draft_id: browse.child_argv(name, draft_id, fwd),
        focus=focus,
        record_intents=record_intents,
        handle_signals=True,
    )
    result: Any = None
    with terminal.open_tty() as tty, terminal.raise_on_signals(), terminal.terminal_session(tty):
        result = app.run()
        terminal.reinstall_raise_on_signals()  # the loop's close gave the signals back
    if isinstance(result, AppOutcome):
        return result
    return AppOutcome(error="the screen ended with an error")
