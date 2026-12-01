"""The ``v`` viewer and the seen set (issue #33).

Unit tests cover the set, the accept rule and the size guard; the pseudo-terminal tests run the
real viewer in ``pty_child.py`` (mode ``rv-viewer``), a small stand-in for the review loop
(issue #35) that draws the screen, reads a command and calls the viewer API. The child writes
what happened to a log file (the screen is cleared by every redraw, so the log is what a test
waits on and reads).
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from ticket_create.review import (
    GUTTER,
    VIEWER_MIN_ROWS,
    Item,
    Layout,
    allocate_rows,
    cell_width,
    digest_of,
)
from ticket_create.sanitize import sanitize
from ticket_create.viewer import Seen, ViewResult, may_accept, size_guard, view_pages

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
        if time.monotonic() > deadline:
            raise AssertionError(f"log lacks {text!r} x{count}:\n{log.read_text()}\n{s.dump()}")
        s.pump(0.05)


def entries(log: Path) -> list[str]:
    return log.read_text().splitlines()


def drawn(s: PtySession, log: Path, n: int = 1) -> None:
    wait_log(s, log, "drawn ", n)
    s.wait_for("item(s) are cut")


def gutter_rows(s: PtySession) -> list[str]:
    return [ln for ln in s.lines if ln.startswith(GUTTER)]


def show_all(s: PtySession, two: bool = True) -> None:
    """Press ``v`` and page through every cut item (the viewer drops keys typed ahead of a page)."""
    n = 2 if two else 1
    heads = [f"cut item 1 of {n}, page {p} of 3" for p in (1, 2, 3)]
    if two:
        heads += [f"cut item 2 of {n}, page {p} of 2" for p in (1, 2)]
    s.line("v")
    for i, head in enumerate(heads):
        if i:
            s.line("")
        s.wait_for(head)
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
    s.wait_for("page 1 of 3")
    assert "body line 21" in s.screen  # the label shares row 0; 22 rows
    assert "body line 22" not in s.screen
    s.line("")
    s.wait_for("page 2 of 3")
    assert "body line 22" in s.screen
    s.line("")
    s.wait_for("page 3 of 3")
    assert "body line 59" in s.screen
    s.line("")
    s.wait_for("cut item 2 of 2, page 1 of 2")
    s.line("q")
    wait_log(s, log, "view quit")
    assert "view quit seen=1" in log.read_text()  # the body was shown to its last page


def test_q_before_the_last_page_leaves_the_item_unseen(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("v")
    s.wait_for("page 1 of 3")
    s.line("")
    s.wait_for("page 2 of 3")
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
    s.wait_for("page 1 of")
    s.line("")  # 60 rows in pages of 38 at 40 rows
    s.wait_for("page 2 of 2")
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
    s.wait_for("page 1 of 3")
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
    if cols >= 12:
        s.wait_for("terminal too")
    s.line("")  # Enter returns (the refusal does not drop a key typed ahead)
    wait_log(s, log, "view too_small seen=0")


def test_eof_in_the_viewer_ends_it_with_the_item_unseen(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("v")
    s.wait_for("page 1 of 3")
    s.eof()
    wait_log(s, log, "view eof seen=0")


def test_ctrl_c_in_the_viewer_exits_130_and_restores_the_terminal(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("v")
    s.wait_for("page 1 of 3")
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
    s.wait_for("page 1 of")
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
    s.wait_for("page 1 of")
    s.line("q")
    wait_log(s, log, "view quit seen=0")
    s.wait_for("item(s) are cut")


def test_the_screen_is_restored_for_a_viewer_that_quits(pty: Pty, tmp_path: Path) -> None:
    s, log = start(pty, tmp_path)
    drawn(s, log)
    s.line("v")
    s.wait_for("page 1 of 3")
    s.line("q")
    wait_log(s, log, "view quit")
    wait_log(s, log, "termios-restored")
    s.wait_for("item(s) are cut")


def test_wide_text_pages_fit_at_40_columns(pty: Pty, tmp_path: Path) -> None:
    wide = "\n".join("界" * 50 for _ in range(30))
    s, log = start(pty, tmp_path, cols=40, items=[["title", "T"], ["body", wide]])
    drawn(s, log)
    s.line("v")
    s.wait_for("page 1 of")
    assert gutter_rows(s)
    s.line("q")
    wait_log(s, log, "view quit")
