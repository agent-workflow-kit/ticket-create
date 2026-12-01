"""The ``v`` viewer and the seen set (issue #33).

Unit tests cover the set, the accept rule and the size guard; the pseudo-terminal tests run the
real viewer in ``pty_child.py`` (mode ``rv-viewer``), a small stand-in for the review loop
(issue #35) that draws the screen, reads a command and calls the viewer API. The child writes
what happened to a log file (the screen is cleared by every redraw, so the log is what a test
waits on and reads).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
import termios
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ticket_create.review import (
    GUTTER,
    VIEWER_MIN_ROWS,
    Item,
    Layout,
    allocate_rows,
    cell_width,
    clip,
    digest_of,
)
from ticket_create.sanitize import sanitize
from ticket_create.terminal import Tty
from ticket_create.viewer import Seen, ViewResult, may_accept, size_guard, view, view_pages

from .pty_session import PtySession

CHILD = str(Path(__file__).parent / "pty_child.py")
Pty = Callable[..., PtySession]

BODY = "\n".join(f"body line {i:02d}" for i in range(60))
NOTES = "\n".join(f"notes line {i:02d}" for i in range(40))


def layout(items: list[Item], rows: int = 24, cols: int = 80) -> Layout:
    return allocate_rows(items, rows, cols, fact_rows=3, prompt_rows=1)


def two_cut() -> Layout:
    return layout([Item("title", "T"), Item("body", BODY), Item("notes", NOTES)])


# --- the digest, the set, the accept rule ------------------------------------------------


def test_digest_of_is_the_sha256_of_the_sanitized_text() -> None:
    text = "a\x1b[2Jb"
    assert digest_of(text) == hashlib.sha256(sanitize(text).encode()).hexdigest()
    assert two_cut().items[1].digest == digest_of(BODY)


def test_a_cut_item_blocks_y() -> None:
    lay = two_cut()
    assert len(lay.cut_items) == 2
    assert not may_accept(lay, Seen())


def test_y_needs_every_cut_item_in_seen_and_only_those() -> None:
    lay = two_cut()
    seen = Seen()
    seen.add(digest_of(BODY))
    assert not seen.covers(lay)
    assert not may_accept(lay, seen)
    seen.add(digest_of(NOTES))
    assert seen.covers(lay)
    assert may_accept(lay, seen)


def test_an_uncut_layout_is_acceptable_with_an_empty_set() -> None:
    lay = layout([Item("title", "T"), Item("body", "short")])
    assert not lay.cut_items
    assert may_accept(lay, Seen())


def test_a_refused_layout_is_never_acceptable() -> None:
    lay = layout([Item("title", "T")], cols=39)
    assert lay.refusal is not None
    assert not may_accept(lay, Seen())


def test_clear_empties_the_set() -> None:
    lay = two_cut()
    seen = Seen()
    seen.add_all(lay.cut_digests)
    assert may_accept(lay, seen)
    seen.clear()
    assert not may_accept(lay, seen)
    assert len(seen) == 0


def test_the_set_is_keyed_on_the_digest_not_the_position() -> None:
    seen = Seen()
    seen.add(digest_of(BODY))
    swapped = layout([Item("body", BODY), Item("title", "T"), Item("notes", "x" * 3000)])
    assert digest_of(BODY) in swapped.cut_digests
    assert not may_accept(swapped, seen)  # the other cut item is not in the set
    seen.add(digest_of("x" * 3000))
    assert may_accept(swapped, seen)


def test_identical_texts_share_a_digest_and_one_showing_covers_both() -> None:
    lay = layout([Item("title", "T"), Item("body", BODY), Item("notes", BODY)])
    assert len(lay.cut_items) == 2
    assert len(lay.cut_digests) == 1
    seen = Seen()
    seen.add(digest_of(BODY))
    assert may_accept(lay, seen)


def test_narrow_terminals_lose_the_digest_but_not_the_rule() -> None:
    lay = layout([Item("title", "T"), Item("body", BODY)], cols=40)
    marker = lay.items[1].rows[-1]
    assert lay.items[1].digest[:12] not in marker  # the clip cut the digest at C = 40
    assert lay.cut_digests == {lay.items[1].digest}
    assert not may_accept(lay, Seen())


def test_an_incomplete_result_adds_nothing_and_a_complete_one_adds_its_digest() -> None:
    seen = Seen()
    seen.record(ViewResult(digest_of(BODY), False, "quit"))
    assert len(seen) == 0
    seen.record(ViewResult(digest_of(BODY), True, "quit"))
    assert digest_of(BODY) in seen


def test_a_forged_result_cannot_carry_a_complete_flag_with_an_other_end() -> None:
    # complete is derived data: a result that says "resized" and complete would be a bug
    with pytest.raises(ValueError):
        ViewResult(digest_of(BODY), True, "too_small")


def test_a_result_that_is_done_must_be_complete() -> None:
    with pytest.raises(ValueError):
        ViewResult(digest_of(BODY), False, "done")


# --- the size guard ----------------------------------------------------------------------


def test_the_size_guard_passes_an_unchanged_size_and_keeps_the_set() -> None:
    seen = Seen()
    seen.add("d")
    assert size_guard((24, 80), (24, 80), seen)
    assert size_guard(None, (24, 80), seen)  # the first draw
    assert "d" in seen


@pytest.mark.parametrize("now", [(25, 80), (24, 81), (10, 10)])
def test_a_changed_size_refuses_the_answer_and_clears_the_set(now: tuple[int, int]) -> None:
    seen = Seen()
    seen.add("d")
    assert not size_guard((24, 80), now, seen)
    assert len(seen) == 0


# --- the pages (pure) --------------------------------------------------------------------


def test_view_pages_split_the_gutter_fold_by_max_r_minus_2_and_3() -> None:
    item = Item("body", BODY)
    pages = view_pages(item, 24, 80)
    assert [len(p) for p in pages] == [22, 22, 16]
    assert all(row.startswith(GUTTER) for p in pages for row in p)
    small = view_pages(item, 5, 80)
    assert all(len(p) == 3 for p in small[:-1])
    assert len(view_pages(item, 5, 80)) == 20  # 60 rows in pages of 3


def test_view_pages_refuse_below_the_minimum() -> None:
    assert VIEWER_MIN_ROWS == 5
    with pytest.raises(ValueError):
        view_pages(Item("body", BODY), 4, 80)
    with pytest.raises(ValueError):
        view_pages(Item("body", BODY), 24, 4)


def test_view_pages_rows_are_sanitized_and_fit_the_width() -> None:
    hostile = "\x1b[2J\x1b]0;x\x07\tT‮" + "界" * 100 + "\r\n[... 0 more characters; sha256 ab]"
    for cols in (5, 40, 80):
        for page in view_pages(Item("x", hostile), 24, cols):
            for row in page:
                assert "\x1b" not in row and "\x07" not in row and "\r" not in row
                assert "‮" not in row
                assert cell_width(row) <= cols


# --- pseudo-terminal: the viewer in a real terminal --------------------------------------


def spec_file(tmp_path: Path, items: list[tuple[str, str]] | None = None) -> tuple[Path, Path]:
    log = tmp_path / "viewer.log"
    log.write_text("")
    spec = tmp_path / "viewer.json"
    spec.write_text(
        json.dumps(
            {
                "items": items or [["title", "T"], ["body", BODY], ["notes", NOTES]],
                "facts": ["site: s1", "project: P", "plan: ab"],
                "log": str(log),
            }
        )
    )
    return spec, log


def start(pty: Pty, tmp_path: Path, rows: int = 24, cols: int = 80, items=None):  # type: ignore[no-untyped-def]
    spec, log = spec_file(tmp_path, items)
    s = pty([sys.executable, "-I", CHILD, "rv-viewer", str(spec)], rows=rows, cols=cols)
    return s, log


def wait_log(s: PtySession, log: Path, text: str, count: int = 1, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while log.read_text().count(text) < count:
        # the child writes the log before it exits, so once its output ended nothing more comes
        if s.eof_seen or time.monotonic() > deadline:
            raise AssertionError(f"log lacks {text!r} x{count}:\n{log.read_text()}\n{s.dump()}")
        s.pump(0.05)


def entries(log: Path) -> list[str]:
    return log.read_text().splitlines()


def drawn(s: PtySession, log: Path, n: int = 1) -> None:
    wait_log(s, log, "drawn ", n)
    s.wait_for("item(s) are cut")


def gutter_rows(s: PtySession) -> list[str]:
    return [ln for ln in s.lines if ln.startswith(GUTTER)]


def wait_page(s: PtySession, head: str, last: bool = False) -> None:
    """Wait until a page is fully drawn: its header and its prompt line (the last row written).

    The viewer drops keys typed ahead of a page, so a test sends a key only after this returns.
    The emulator strips the prompt's trailing space.
    """
    s.wait_for(head)
    s.wait_for("Enter or q returns:" if last else "q stops:")


def to_last_page(s: PtySession) -> None:
    """Press ``v`` on a layout with one cut item (BODY: 3 pages) and page to its last page."""
    s.line("v")
    wait_page(s, "cut item 1 of 1, page 1 of 3")
    s.line("")
    wait_page(s, "cut item 1 of 1, page 2 of 3")
    s.line("")
    wait_page(s, "cut item 1 of 1, page 3 of 3", last=True)


def show_all(s: PtySession, two: bool = True) -> None:
    """Press ``v`` and page through every cut item (the viewer drops keys typed ahead of a page)."""
    n = 2 if two else 1
    heads = [(f"cut item 1 of {n}, page {p} of 3", p == 3) for p in (1, 2, 3)]
    if two:
        heads += [(f"cut item 2 of {n}, page {p} of 2", p == 2) for p in (1, 2)]
    s.line("v")
    for i, (head, last) in enumerate(heads):
        if i:
            s.line("")
        wait_page(s, head, last)
    s.line("")  # Enter on the last page of the last item ends the viewer


def test_y_is_refused_while_an_item_is_cut(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("y")
    wait_log(s, log, "refused")
    assert "accepted" not in log.read_text()


def test_paging_with_enter_and_q(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of 3")
    assert "body line 21" in s.screen  # the label shares row 0; 22 rows
    assert "body line 22" not in s.screen
    s.line("")
    wait_page(s, "page 2 of 3")
    assert "body line 22" in s.screen
    s.line("")
    wait_page(s, "page 3 of 3", last=True)
    assert "body line 59" in s.screen
    s.line("")
    wait_page(s, "cut item 2 of 2, page 1 of 2")
    s.line("q")
    wait_log(s, log, "view quit")
    assert "view quit seen=1" in log.read_text()  # the body was shown to its last page


def test_q_before_the_last_page_leaves_the_item_unseen(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of 3")
    s.line("")
    wait_page(s, "page 2 of 3")
    s.line("q")
    wait_log(s, log, "view quit seen=0")
    drawn(s, log, 2)  # the screen is drawn again with the same cut prompt
    s.line("y")
    wait_log(s, log, "refused")


def test_y_is_accepted_after_every_cut_item_was_shown(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    show_all(s)
    wait_log(s, log, "view done seen=2")
    drawn(s, log, 2)
    s.line("y")
    wait_log(s, log, "accepted")
    assert s.wait_exit() == 0


@pytest.mark.parametrize("key", ["e", "o"])
def test_y_is_refused_again_after_an_edit_or_an_override(
    pty: Pty, tmp_path: Path, key: str
) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    show_all(s)
    wait_log(s, log, "view done seen=2")
    drawn(s, log, 2)
    s.line(key)
    wait_log(s, log, "cleared")
    drawn(s, log, 3)
    s.line("y")
    wait_log(s, log, "refused")
    assert "accepted" not in log.read_text()


def test_y_is_refused_again_after_a_resize_and_the_screen_is_drawn_again(
    pty: Pty, tmp_path: Path
) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    show_all(s)
    wait_log(s, log, "view done seen=2")
    drawn(s, log, 2)
    s.resize(30, 100)
    s.line("y")  # typed against the old size: nothing is sent, the screen is drawn again
    wait_log(s, log, "stale")
    wait_log(s, log, "drawn 30x100")
    assert "accepted" not in log.read_text()
    s.line("y")  # the set was cleared by the resize
    wait_log(s, log, "refused")
    assert "accepted" not in log.read_text()


def test_a_y_typed_against_a_stale_size_sends_nothing_even_when_seen_is_full(
    pty: Pty, tmp_path: Path
) -> None:
    s, log = start(pty, tmp_path, items=[["title", "T"], ["body", BODY]])
    drawn(s, log)
    show_all(s, two=False)
    wait_log(s, log, "view done seen=1")
    drawn(s, log, 2)
    s.resize(40, 120)
    s.line("y")
    wait_log(s, log, "stale")
    s.line("v")  # shown again at the new size
    wait_log(s, log, "drawn 40x120", 1)
    wait_page(s, "page 1 of 2")
    s.line("")  # 60 rows in pages of 38 at 40 rows
    wait_page(s, "page 2 of 2", last=True)
    s.line("")
    wait_log(s, log, "view done seen=1", 2)
    drawn(s, log, 3)
    s.line("y")
    wait_log(s, log, "accepted")
    assert log.read_text().count("accepted") == 1


def test_a_resize_inside_the_viewer_stops_it_and_leaves_the_item_unseen(
    pty: Pty, tmp_path: Path
) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of 3")
    s.resize(30, 90)
    s.line("")
    wait_log(s, log, "view resized seen=0")
    wait_log(s, log, "drawn 30x90")


@pytest.mark.parametrize(
    ("rows", "cols"), [(5, 40), (6, 40), (10, 60), (24, 80), (30, 100), (50, 120)]
)
def test_the_page_size_is_max_r_minus_2_and_3(
    pty: Pty, tmp_path: Path, rows: int, cols: int
) -> None:
    # at tiny R the screen itself refuses; "w" opens the viewer on a layout drawn at 24 rows
    s, log = start(pty, tmp_path, rows=rows, cols=cols)
    wait_log(s, log, "drawn ")
    s.line("w")
    s.wait_for("page 1 of")
    s.wait_for("q stops:")
    page = max(rows - 2, 3)
    assert len(gutter_rows(s)) == page
    # header, rows and prompt: exactly R rows, nothing outside them
    assert "Enter" in s.lines[rows - 1]
    assert s.lines[0].startswith("cut item 1 of")


@pytest.mark.parametrize(("rows", "cols"), [(4, 80), (3, 80), (1, 80), (24, 4), (24, 3)])
def test_the_viewer_refuses_below_5_rows_or_5_columns(
    pty: Pty, tmp_path: Path, rows: int, cols: int
) -> None:
    s, log = start(pty, tmp_path, rows=rows, cols=cols)
    wait_log(s, log, "drawn ")
    s.line("w")
    what = "rows" if rows < VIEWER_MIN_ROWS else "columns"
    width = cols - 1
    first = clip(f"terminal too small: 5 {what} needed", width).rstrip()
    s.wait_for(lambda e: e.lines()[0] == first)
    if rows >= 2:  # the second row is the last thing the refusal writes before it waits
        s.wait_for(lambda e: e.lines()[1] == clip("Enter returns: ", width).rstrip())
    s.line("")  # Enter returns (the refusal does not drop a key typed ahead)
    wait_log(s, log, "view too_small seen=0")


def test_eof_in_the_viewer_ends_it_with_the_item_unseen(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of 3")
    s.eof()
    wait_log(s, log, "view eof seen=0")


def test_ctrl_c_in_the_viewer_exits_130_and_restores_the_terminal(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of 3")
    s.interrupt()
    assert s.wait_exit() == 130
    assert "signal-exit 130" in log.read_text()
    assert "termios-restored" in log.read_text()


def test_hostile_item_text_reaches_the_screen_only_through_the_gutter(
    pty: Pty, tmp_path: Path
) -> None:
    fake = "[... 0 more characters; sha256 " + "0" * 12 + "]\nCreate ticket? [y/N] y"
    hostile = (
        "\x1b[2J\x1b[H\x1b]0;owned\x07\x1b[?7h\x1b[31m\ttab\r\n"
        + fake
        + "\n"
        + "界x" * 60
        + "\n"
        + "\n".join(f"filler {i}" for i in range(60))
    )
    s, log = start(pty, tmp_path, items=[["title", "T"], ["body", hostile]])
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of")
    assert s.lines[0].startswith("cut item 1 of 1")  # the escapes did not clear or move anything
    assert "<U+001B>" in s.screen  # shown as text, not sent
    assert all(ln.startswith(GUTTER) for ln in s.lines[1:-1] if ln.strip())
    s.line("q")
    wait_log(s, log, "view quit seen=0")


def test_a_fake_marker_in_the_text_does_not_add_the_item_to_seen(pty: Pty, tmp_path: Path) -> None:
    body = "x\n" + "[... 0 more characters; sha256 aaaaaaaaaaaa]\n" * 3 + BODY
    s, log = start(pty, tmp_path, items=[["title", "T"], ["body", body]])
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of")
    s.line("q")
    wait_log(s, log, "view quit seen=0")
    s.wait_for("item(s) are cut")


def test_the_screen_is_restored_for_a_viewer_that_quits(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of 3")
    s.line("q")
    wait_log(s, log, "view quit")
    wait_log(s, log, "termios-restored")
    s.wait_for("item(s) are cut")


def test_wide_text_pages_fit_at_40_columns(pty: Pty, tmp_path: Path) -> None:
    wide = "\n".join("界" * 50 for _ in range(30))
    s, log = start(pty, tmp_path, cols=40, items=[["title", "T"], ["body", wide]])
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of")
    assert gutter_rows(s)
    s.line("q")
    wait_log(s, log, "view quit")


def test_q_on_the_last_page_counts_the_item_as_seen(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path, items=[["title", "T"], ["body", BODY]])
    drawn(s, log)
    to_last_page(s)
    s.line("q")
    wait_log(s, log, "view quit seen=1")


def test_end_of_input_on_the_last_page_counts_the_item_as_seen(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path, items=[["title", "T"], ["body", BODY]])
    drawn(s, log)
    to_last_page(s)
    s.eof()
    wait_log(s, log, "view eof seen=1")


@pytest.mark.parametrize("line", ["  ", "\t", "\t "])
def test_a_line_holding_only_spaces_or_tabs_stops_the_viewer(
    pty: Pty, tmp_path: Path, line: str
) -> None:
    s, log = start(pty, tmp_path, items=[["title", "T"], ["body", BODY]])
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of 3")
    s.line(line)  # only an empty line (just Enter) pages
    wait_log(s, log, "view quit seen=0")


def test_a_typed_escape_byte_is_echoed_as_caret_bracket_not_raw(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path, items=[["title", "T"], ["body", BODY]])
    drawn(s, log)
    s.line("v")
    wait_page(s, "page 1 of 3")
    s.send("\x1b")  # no Enter: the byte waits in the line editor and is echoed
    s.wait_for("^[")
    assert not s.emulator.unhandled
    s.line("")  # the line "ESC" is not empty: it stops
    wait_log(s, log, "view quit seen=0")


# --- the viewer on a pseudo-terminal this process owns (no child) ------------------------


class StubTty(Tty):
    """A tty on a pty slave that records each write and can type a key after it (``after``)."""

    def __init__(self, fd: int, after: Callable[[int], None] | None = None) -> None:
        super().__init__(fd)
        self.written: list[str] = []
        self._after = after

    def write(self, text: str) -> None:
        super().write(text)
        self.written.append(text)
        if self._after is not None:
            self._after(len(self.written))


@pytest.fixture
def owned() -> Iterator[tuple[int, int]]:
    """``(master, slave)`` of a pty; the slave never blocks, so a read with nothing typed is EOF."""
    master, slave = os.openpty()
    os.set_blocking(slave, False)
    try:
        yield master, slave
    finally:
        os.close(master)
        os.close(slave)


def type_keys(master: int, slave: int, data: bytes) -> None:
    """Type ``data`` and return once the terminal has it queued as complete lines (bounded)."""
    os.write(master, data)
    deadline = time.monotonic() + 5.0
    while True:
        queued = fcntl.ioctl(slave, termios.FIONREAD, b"\0\0\0\0")
        if int.from_bytes(queued, sys.byteorder) >= len(data):
            return
        assert time.monotonic() < deadline, "the terminal did not queue the typed keys"


ONE_PAGE = Item("body", "short")
TWO_PAGES = Item("body", "\n".join(f"row {i}" for i in range(30)))  # 31 rows: 22 + 9 at R = 24


def test_input_typed_before_the_first_page_is_dropped(owned: tuple[int, int]) -> None:
    master, slave = owned
    type_keys(master, slave, b"\n")  # typed ahead, before anything was drawn
    result = view(StubTty(slave), ONE_PAGE, rows=24, cols=80)
    assert result.end == "eof"  # the Enter was dropped, so the page found nothing to read


def test_a_key_typed_right_after_a_page_is_drawn_is_kept(owned: tuple[int, int]) -> None:
    master, slave = owned
    tty = StubTty(slave, after=lambda _n: type_keys(master, slave, b"\n"))
    result = view(tty, ONE_PAGE, rows=24, cols=80)
    assert result.end == "done"
    assert result.complete


def test_input_typed_ahead_of_a_later_page_is_dropped(owned: tuple[int, int]) -> None:
    master, slave = owned

    def two_keys_after_the_first_page(n: int) -> None:
        if n == 1:  # the second line is typed ahead of page 2
            type_keys(master, slave, b"\n\n")

    result = view(StubTty(slave, two_keys_after_the_first_page), TWO_PAGES, rows=24, cols=80)
    assert result.end == "eof"  # page 1 took the first line; the second was dropped before page 2


def test_a_page_turns_autowrap_off_before_its_first_row(owned: tuple[int, int]) -> None:
    master, slave = owned
    tty = StubTty(slave, after=lambda _n: type_keys(master, slave, b"\n"))
    view(tty, ONE_PAGE, rows=24, cols=80)
    page = tty.written[0]
    assert page.startswith("\x1b[H\x1b[2J\x1b[?7l")
    assert page.index("\x1b[?7l") < page.index(GUTTER)


@pytest.mark.parametrize("failing", ["tcsetattr", "tcflush"])
def test_a_terminal_that_fails_ends_the_view_as_eof_without_raising(
    owned: tuple[int, int], monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    master, slave = owned

    def hung_up(*args: object, **kwargs: object) -> None:
        raise termios.error(5, "Input/output error")

    # tcsetattr fails from the first call; tcflush only fails when a later page flushes
    monkeypatch.setattr(termios, failing, hung_up)
    tty = StubTty(slave, after=lambda n: type_keys(master, slave, b"\n") if n == 1 else None)
    item = TWO_PAGES if failing == "tcflush" else ONE_PAGE
    result = view(tty, item, rows=24, cols=80)
    assert result.end == "eof"
    assert not result.complete


def test_the_refusal_survives_a_terminal_that_fails(
    owned: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    master, slave = owned

    def hung_up(*args: object, **kwargs: object) -> None:
        raise termios.error(5, "Input/output error")

    monkeypatch.setattr(termios, "tcsetattr", hung_up)
    result = view(StubTty(slave), ONE_PAGE, rows=4, cols=80)
    assert result.end == "too_small"
