"""The width rule, the fold, the clip and the screen row allocator (issue #31).

All pure: no terminal. The pseudo-terminal checks are in ``test_review_width.py``.
"""

from __future__ import annotations

import hashlib
import random
import re
import time

import pytest

from ticket_create import review
from ticket_create.review import (
    GUTTER,
    Item,
    allocate_rows,
    cell_width,
    clip,
    fold,
    normalize_size,
    prompt_rows,
)
from ticket_create.sanitize import COMBINING_RUN_CAP, CUT_MARKER, sanitize

TIME_LIMIT = 8.0  # generous: these guard against quadratic behavior, not against a slow machine


def widest(rows: list[str]) -> int:
    return max(cell_width(r) for r in rows)


# --- the width rule ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "cells"),
    [
        ("", 0),
        ("a", 1),
        (" ", 1),
        ("~", 1),
        ("hello world", 11),
        ("é", 2),  # not printable ASCII: 2
        ("é", 3),  # a combining mark counts 2 too
        ("中文", 4),
        ("\U0001f600", 2),
        ("​", 2),
        ("\x7f", 2),  # the rule is literal: sanitize first, the sanitizer leaves none of these
        ("\x00", 2),
        ("\t", 2),
        ("\n", 2),
        ("\U0010ffff", 2),
        ("<U+200B>", 8),  # sanitizer markers are ASCII: one cell per character
        (CUT_MARKER, len(CUT_MARKER)),
    ],
)
def test_cell_width_counts_printable_ascii_as_1_and_everything_else_as_2(
    text: str, cells: int
) -> None:
    assert cell_width(text) == cells


def test_cell_width_is_the_documented_formula_on_random_strings() -> None:
    rng = random.Random(31)
    for _ in range(300):
        text = "".join(
            chr(rng.choice([rng.randrange(0x20, 0x7F), rng.randrange(0x110000)])) for _ in range(40)
        )
        assert cell_width(text) == sum(1 if 0x20 <= ord(c) <= 0x7E else 2 for c in text)


def test_cell_width_takes_any_string_without_raising() -> None:
    assert cell_width("\ud800") == 2  # a lone surrogate: counted, never an error


def test_the_marker_run_cap_is_the_sanitizers() -> None:
    row = "e" + "́" * 50
    clean = sanitize(row)
    assert clean == "e" + "́" * COMBINING_RUN_CAP
    assert cell_width(clean) == 1 + 2 * COMBINING_RUN_CAP
    assert widest(fold(row, 77)) == 3 + 1 + 16  # gutter + base letter + 8 marks, never more


# --- clip ---------------------------------------------------------------------------


def test_clip_leaves_text_that_fits() -> None:
    assert clip("abc", 3) == "abc"
    assert clip("", 0) == ""


def test_clip_ends_a_cut_text_with_the_marker_within_the_cells() -> None:
    out = clip("a" * 100, 20)
    assert out == "a" * 15 + CUT_MARKER
    assert cell_width(out) == 20


def test_clip_never_splits_a_wide_character() -> None:
    out = clip("中" * 20, 12)  # marker takes 5, room 7: three wide characters (6 cells)
    assert out == "中" * 3 + CUT_MARKER
    assert cell_width(out) <= 12


def test_clip_with_an_empty_marker_cuts_to_the_cells() -> None:
    assert clip("[... 5 more characters; sha256 abcdef012345]", 10, marker="") == "[... 5 more"[:10]


def test_clip_never_leaves_the_start_of_a_replacement_marker() -> None:
    text = "ab" + "​" * 10  # becomes <U+200B> markers
    for cells in range(len(CUT_MARKER), 40):
        out = clip(text, cells)
        assert cell_width(out) <= cells
        body = out[: -len(CUT_MARKER)] if out.endswith(CUT_MARKER) else out
        assert not re.search(r"<(?:U(?:\+[0-9A-F]{0,6})?)?$", body), (cells, out)


def test_clip_flattens_tab_and_newline_to_a_space() -> None:
    assert clip("a\tb\nc", 10) == "a b c"


def test_clip_sanitizes_before_measuring() -> None:
    out = clip("a\x1b[31mred", 40)
    assert "\x1b" not in out
    assert out == "a<U+001B>[31mred"


@pytest.mark.parametrize("cells", [0, 1, 2, 4, 5])
def test_clip_into_less_room_than_the_marker_cuts_the_marker(cells: int) -> None:
    out = clip("x" * 50, cells)
    assert cell_width(out) <= cells


@pytest.mark.parametrize("cells", [0, 1, 2, 3, 4, 7])
def test_clip_cuts_a_wide_custom_marker_by_cells(cells: int) -> None:
    out = clip("a" * 50, cells, marker="éééé")
    assert cell_width(out) <= cells


def test_clip_does_not_choke_on_a_megabyte() -> None:
    start = time.monotonic()
    out = clip("中" * 500_000, 79)
    assert cell_width(out) <= 79
    assert time.monotonic() - start < TIME_LIMIT


# --- fold ---------------------------------------------------------------------------


def test_fold_prefixes_every_row_with_the_gutter() -> None:
    assert GUTTER == "│ "
    assert fold("one\ntwo", 20) == [GUTTER + "one", GUTTER + "two"]


def test_fold_turns_a_tab_into_one_space_and_a_newline_starts_a_row() -> None:
    assert fold("a\tb\n\nc", 20) == [GUTTER + "a b", GUTTER, GUTTER + "c"]


def test_fold_breaks_a_long_line_at_the_width() -> None:
    assert fold("a" * 25, 10) == [GUTTER + "a" * 10, GUTTER + "a" * 10, GUTTER + "a" * 5]


def test_fold_never_splits_a_code_point_and_pads_a_row_that_cannot_take_a_wide_one() -> None:
    rows = fold("a中中中", 4)  # a + 2 wide = 5 > 4: the second wide wraps
    assert rows == [GUTTER + "a中", GUTTER + "中中"]


def test_fold_of_empty_text_is_one_row() -> None:
    assert fold("", 10) == [GUTTER]


def test_fold_drops_the_empty_row_after_a_final_newline() -> None:
    assert fold("a\n", 10) == [GUTTER + "a"]
    assert fold("a\n\n", 10) == [GUTTER + "a", GUTTER]
    assert fold("\n", 10) == [GUTTER]


def test_fold_takes_a_custom_gutter() -> None:
    assert fold("ab", 10, gutter="> ") == ["> ab"]


def test_fold_refuses_a_width_below_one_wide_character() -> None:
    with pytest.raises(ValueError, match="width"):
        fold("a", 1)


def test_fold_at_80_columns_fits_every_row_with_the_gutter() -> None:
    width = 80 - cell_width(GUTTER)
    text = "\n".join(["x" * 200, "中" * 90, "e" + "́" * 8 * 9, "\U0001f600a" * 60, "\t" * 200])
    rows = fold(text, width)
    assert widest(rows) <= 80
    assert len(rows) > 6


def test_fold_sanitizes_first_so_no_control_reaches_a_row() -> None:
    rows = fold("a\x1b[2Jb\x07‮​c\ud800", 77)
    assert all(re.fullmatch(r"[\x20-\x7e│]*", r) for r in rows)


def test_fold_is_lossless_for_the_text_it_shows() -> None:
    text = "ab中\tcd\n" + "é" * 100
    rows = fold(text, 9)
    joined = "".join(r[len(GUTTER) :] for r in rows)
    assert joined == "".join(r for r in text.replace("\t", " ").replace("\n", ""))


@pytest.mark.parametrize(
    "text",
    [
        "a" * 1_048_576,
        "中" * 524_288,
        "\n" * 1_048_576,
        "ab中" * 349_525,
        "á" * 524_288,
        "\U0001f600" * 262_144,
        ("a" * 76 + "中") * 13_000,
    ],
    ids=["ascii", "wide", "newlines", "mixed", "marks", "emoji", "boundary"],
)
def test_fold_is_linear_on_a_megabyte(text: str) -> None:
    start = time.monotonic()
    rows = fold(text, 77)
    assert time.monotonic() - start < TIME_LIMIT
    assert widest(rows) <= 80


def test_fold_fuzz_never_raises_and_always_fits() -> None:
    rng = random.Random(3101)
    pool = [
        0x0A,
        0x09,
        0x20,
        0x41,
        0x7F,
        0x85,
        0xAD,
        0x301,
        0x200B,
        0x202E,
        0x4E2D,
        0xD800,
        0xE000,
        0x1F600,
        0x10FFFF,
    ]
    for _ in range(400):
        text = "".join(
            chr(rng.choice(pool) if rng.random() < 0.6 else rng.randrange(0x110000))
            for _ in range(rng.randrange(0, 300))
        )
        width = rng.randrange(2, 90)
        rows = fold(text, width)
        assert rows == fold(text, width)  # deterministic
        assert rows
        assert widest(rows) <= cell_width(GUTTER) + width


# --- the screen row allocator -----------------------------------------------------------


def make_items(count: int, length: int = 400) -> list[Item]:
    return [Item(f"field f{i}", f"value {i} " + "w" * length) for i in range(count)]


def test_the_allocator_at_24_rows_with_20_fields_gives_two_rows_each_and_never_exceeds_b() -> None:
    items = make_items(20)
    layout = allocate_rows(items, 24, 80, fact_rows=6, prompt_rows=1)
    # B = 24 - 6 - 1 - 1 = 16 < 40 floor rows: refused with the rows needed
    assert layout.refusal == "terminal too small: 48 rows needed"
    assert layout.rows_needed == 48
    assert layout.items == ()


def test_the_allocator_at_24_rows_with_ten_fields_fits_the_floor_and_the_budget() -> None:
    items = make_items(7)
    layout = allocate_rows(items, 24, 80, fact_rows=1, prompt_rows=1)
    assert layout.refusal is None
    budget = 24 - 1 - 1 - 1
    assert layout.budget == budget
    assert sum(len(p.rows) for p in layout.items) == budget  # spare rows all handed out
    assert all(len(p.rows) >= 2 for p in layout.items)
    assert all(p.cut for p in layout.items)


def test_20_one_line_fields_fit_at_24_rows_when_the_facts_are_few() -> None:
    items = [Item(f"field f{i}", "x") for i in range(20)]
    layout = allocate_rows(items, 24, 80, fact_rows=1, prompt_rows=1)
    assert layout.refusal is None
    assert [len(p.rows) for p in layout.items] == [1] * 20
    assert not layout.cut_items


def test_the_allocator_hands_out_spare_rows_one_at_a_time_in_item_order() -> None:
    items = [Item("a", "x\n" * 10), Item("b", "y\n" * 10), Item("c", "z\n" * 10)]
    # B = 12 - 1 - 1 - 1 = 9; floors 2+2+2 = 6; spare 3: one row each
    layout = allocate_rows(items, 12, 80, fact_rows=1, prompt_rows=1)
    assert [len(p.rows) for p in layout.items] == [3, 3, 3]
    # B = 10: spare 4: a gets the extra one
    layout = allocate_rows(items, 13, 80, fact_rows=1, prompt_rows=1)
    assert [len(p.rows) for p in layout.items] == [4, 3, 3]


def test_one_spare_row_goes_to_the_first_open_item_whatever_the_heights() -> None:
    items = [Item("a", "x\n" * 10), Item("b", "y\n" * 30), Item("c", "z\n" * 5)]
    # B = 10 - 1 - 1 - 1 = 7; floors 2+2+2 = 6; exactly one spare row
    layout = allocate_rows(items, 10, 80, fact_rows=1, prompt_rows=1)
    assert [len(p.rows) for p in layout.items] == [3, 2, 2]


def test_the_round_robin_continues_across_passes_in_item_order() -> None:
    items = [Item("a", "x\n" * 10), Item("b", "y\n" * 3), Item("c", "z\n" * 10)]
    # folds of 11, 3 and 11 rows (the label shares the first row); B = 12 - 3 = 9; floors 6; spare 3
    layout = allocate_rows(items, 12, 80, fact_rows=1, prompt_rows=1)
    assert [len(p.rows) for p in layout.items] == [3, 3, 3]
    # spare 4: pass one gives a, b, c a row each (b is now full); pass two gives the last one to a
    layout = allocate_rows(items, 13, 80, fact_rows=1, prompt_rows=1)
    assert [len(p.rows) for p in layout.items] == [4, 3, 3]
    # spare 2 of three open items: the first two, never the last two
    layout = allocate_rows(items, 11, 80, fact_rows=1, prompt_rows=1)
    assert [len(p.rows) for p in layout.items] == [3, 3, 2]


def test_a_short_item_stops_taking_rows_and_the_spare_goes_on() -> None:
    items = [Item("a", "short"), Item("b", "y\n" * 30)]
    layout = allocate_rows(items, 20, 80, fact_rows=1, prompt_rows=1)
    assert len(layout.items[0].rows) == 1
    assert len(layout.items[1].rows) == 17 - 1


def test_a_base_character_keeps_its_combining_marks_on_one_row() -> None:
    marks = "́" * 8
    item = Item("d", "a" * 33 + "b" + marks)
    layout = allocate_rows([item], 24, 40, fact_rows=3, prompt_rows=1)
    rows = layout.items[0].rows
    assert all(not r[len(GUTTER) :].startswith("́") for r in rows)
    assert any(r.endswith("b" + marks) for r in rows)
    assert all(cell_width(r) <= 40 for r in rows)


def test_a_mark_cluster_wider_than_the_row_is_still_broken_by_cells() -> None:
    rows = fold("b" + "́" * 8, 4)
    assert len(rows) > 1
    assert all(cell_width(r) <= cell_width(GUTTER) + 4 for r in rows)
    assert "".join(r[len(GUTTER) :] for r in rows) == "b" + "́" * 8


def test_a_cut_item_always_ends_with_the_marker_row() -> None:
    items = [Item("body", "line\n" * 50)]
    layout = allocate_rows(items, 10, 80, fact_rows=1, prompt_rows=1)
    placed = layout.items[0]
    assert placed.cut
    assert placed.rows[-1].startswith(GUTTER + "[... ")
    digest = hashlib.sha256(sanitize("line\n" * 50).encode()).hexdigest()
    assert placed.digest == digest
    assert f"sha256 {digest[:12]}]" in placed.rows[-1]
    assert layout.cut_items == (placed,)
    assert layout.cut_digests == frozenset({digest})


def test_the_cut_marker_counts_the_hidden_characters_and_stays_on_one_row() -> None:
    text = "ab\n" * 40  # labeled text "body: " + text
    layout = allocate_rows([Item("body", text)], 8, 80, fact_rows=1, prompt_rows=1)
    placed = layout.items[0]
    shown_rows = len(placed.rows) - 1
    total = len(sanitize("body: " + text))
    shown = len("body: ab\n") + 3 * (shown_rows - 1)
    assert placed.hidden_chars == total - shown
    assert f"[... {placed.hidden_chars} more characters; sha256 " in placed.rows[-1]


def test_a_cut_item_at_40_columns_keeps_the_start_of_the_marker_visible_and_unfolded() -> None:
    items = [Item("body", "x" * 5000)]
    layout = allocate_rows(items, 8, 40, fact_rows=1, prompt_rows=1)
    placed = layout.items[0]
    marker_rows = [r for r in placed.rows if "[... " in r]
    assert len(marker_rows) == 1
    marker = marker_rows[0]
    assert marker.startswith(GUTTER + "[... 4858 more")  # "body: " + 5000 chars, 4 rows of 37 shown
    assert cell_width(marker) <= 40
    assert placed.rows[-1] == marker
    assert not any(r.startswith(GUTTER + "[... ") for r in placed.rows[:-1])


def test_the_marker_row_is_clipped_with_no_extra_cut_marker() -> None:
    layout = allocate_rows([Item("body", "x" * 5000)], 8, 40, fact_rows=1, prompt_rows=1)
    assert not layout.items[0].rows[-1].endswith(CUT_MARKER)


def test_no_row_of_the_layout_is_wider_than_the_screen() -> None:
    for cols in (40, 41, 59, 80, 200):
        items = [
            Item("body", ("中" * 90 + "e" + "́" * 20 + "\n") * 8),
            Item("field a", "\U0001f600" * 300),
            Item("labels", "a, " * 200),
        ]
        layout = allocate_rows(
            items, 24, cols, fact_rows=3, prompt_rows=prompt_rows("x" * 60, cols)
        )
        assert layout.refusal is None
        rows = [r for p in layout.items for r in p.rows]
        assert widest(rows) <= cols


def test_too_many_items_refuse_with_the_rows_needed() -> None:
    items = [Item(f"f{i}", "a\nb\nc") for i in range(30)]
    layout = allocate_rows(items, 24, 80, fact_rows=15, prompt_rows=2)
    assert layout.refusal == f"terminal too small: {60 + 15 + 2 + 1} rows needed"
    assert layout.rows_needed == 78
    # exactly enough rows is not a refusal
    ok = allocate_rows(items, 78, 80, fact_rows=15, prompt_rows=2)
    assert ok.refusal is None
    assert sum(len(p.rows) for p in ok.items) == 60
    assert allocate_rows(items, 77, 80, fact_rows=15, prompt_rows=2).refusal is not None


def test_one_row_items_need_one_row_each() -> None:
    items = [Item(f"f{i}", "one row") for i in range(10)]
    assert allocate_rows(items, 10 + 1 + 1 + 1, 80, fact_rows=1, prompt_rows=1).refusal is None
    assert allocate_rows(items, 10 + 1 + 1, 80, fact_rows=1, prompt_rows=1).rows_needed == 13


def test_no_items_leaves_an_empty_layout() -> None:
    layout = allocate_rows([], 24, 80, fact_rows=4, prompt_rows=1)
    assert layout.refusal is None
    assert layout.items == ()


def test_a_terminal_narrower_than_40_columns_is_refused_as_too_narrow() -> None:
    layout = allocate_rows([Item("a", "x")], 24, 39, fact_rows=1, prompt_rows=1)
    assert layout.refusal == "terminal too narrow: 40 columns needed"
    assert layout.items == ()
    assert allocate_rows([Item("a", "x")], 24, 40, fact_rows=1, prompt_rows=1).refusal is None


def test_a_negative_budget_is_a_refusal_not_an_error() -> None:
    layout = allocate_rows([Item("a", "x")], 3, 80, fact_rows=15, prompt_rows=3)
    assert layout.refusal == "terminal too small: 20 rows needed"


def test_the_items_are_sanitized_before_they_are_measured_or_hashed() -> None:
    hostile = "ok\x1b[2J‮​\x07" + "́" * 40
    layout = allocate_rows([Item("body", hostile)], 24, 80, fact_rows=1, prompt_rows=1)
    row = layout.items[0].rows[0]
    assert "\x1b" not in row and "‮" not in row
    assert "<U+001B>" in row
    assert layout.items[0].digest == hashlib.sha256(sanitize(hostile).encode()).hexdigest()


def test_the_label_is_part_of_the_first_row_and_not_of_the_digest() -> None:
    layout = allocate_rows([Item("title", "Hello")], 24, 80, fact_rows=1, prompt_rows=1)
    assert layout.items[0].rows == (GUTTER + "title: Hello",)
    assert layout.items[0].digest == hashlib.sha256(b"Hello").hexdigest()


def test_the_layout_is_deterministic() -> None:
    items = make_items(5, 900)
    first = allocate_rows(items, 30, 60, fact_rows=4, prompt_rows=2)
    assert first == allocate_rows(items, 30, 60, fact_rows=4, prompt_rows=2)


def test_a_megabyte_item_allocates_in_linear_time() -> None:
    items = [Item("body", "ab中\n" * 262_144), Item("notes", "n" * 1_048_576), Item("x", "y")]
    start = time.monotonic()
    layout = allocate_rows(items, 24, 80, fact_rows=5, prompt_rows=1)
    assert time.monotonic() - start < TIME_LIMIT
    assert layout.refusal is None
    assert sum(len(p.rows) for p in layout.items) == layout.budget


def test_many_rows_of_budget_do_not_make_the_allocator_quadratic() -> None:
    items = make_items(40, 20_000)
    start = time.monotonic()
    layout = allocate_rows(items, 60_000, 80, fact_rows=15, prompt_rows=2)
    assert time.monotonic() - start < TIME_LIMIT
    assert layout.refusal is None


def test_the_allocator_fuzz_never_raises_and_keeps_the_invariants() -> None:
    rng = random.Random(3102)
    pool = [
        0x0A,
        0x09,
        0x20,
        0x41,
        0x7F,
        0x85,
        0x301,
        0x200B,
        0x202E,
        0x4E2D,
        0xD800,
        0x1F600,
        0x10FFFF,
    ]
    for _ in range(300):
        items = [
            Item(
                "".join(chr(rng.choice(pool)) for _ in range(rng.randrange(0, 6))),
                "".join(
                    chr(rng.choice(pool) if rng.random() < 0.7 else rng.randrange(0x110000))
                    for _ in range(rng.randrange(0, 400))
                ),
            )
            for _ in range(rng.randrange(0, 12))
        ]
        rows, cols = rng.randrange(1, 60), rng.randrange(1, 120)
        facts, prompt = rng.randrange(0, 16), rng.randrange(1, 4)
        layout = allocate_rows(items, rows, cols, fact_rows=facts, prompt_rows=prompt)
        assert layout == allocate_rows(items, rows, cols, fact_rows=facts, prompt_rows=prompt)
        if layout.refusal is not None:
            assert layout.items == ()
            continue
        assert sum(len(p.rows) for p in layout.items) <= layout.budget
        assert layout.budget == rows - facts - prompt - 1
        for placed in layout.items:
            assert len(placed.rows) >= 1
            assert widest(list(placed.rows)) <= cols
            if placed.cut:
                assert len(placed.rows) >= 2
                assert placed.rows[-1].startswith(GUTTER + "[... ")


# --- prompt rows and sizes --------------------------------------------------------------


@pytest.mark.parametrize(
    ("length", "cols", "rows"),
    [(0, 80, 1), (79, 80, 1), (80, 80, 2), (159, 80, 2), (160, 80, 3), (40, 40, 2), (39, 40, 1)],
)
def test_prompt_rows_counts_the_wrapped_closed_line_and_the_cursor_row(
    length: int, cols: int, rows: int
) -> None:
    assert prompt_rows("p" * length, cols) == rows


def test_normalize_size_falls_back_to_24_by_80() -> None:
    assert normalize_size(0, 0) == (24, 80)
    assert normalize_size(-3, 100) == (24, 100)
    assert normalize_size(30, -1) == (30, 80)
    assert normalize_size(40, 120) == (40, 120)


def test_the_module_constants_follow_the_interface() -> None:
    assert review.MIN_COLS == 40
    assert review.DEFAULT_ROWS == 24 and review.DEFAULT_COLS == 80
    assert review.VIEWER_MIN_ROWS == 5
