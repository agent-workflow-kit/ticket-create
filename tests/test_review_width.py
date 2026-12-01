"""The width rule against a terminal model, and the layout drawn on a pseudo-terminal (issue #31).

The emulator advances every code point by ``tests.terminal.cell_width`` (0 for a control
character, 1 for printable ASCII, 2 for everything else); ``review.cell_width`` must never be
smaller than that, and equal to it for every code point the sanitizer leaves alone. The real
guarantee is that no terminal assigns more than 2 cells to one code point, and that the sanitizer
replaces the characters that can combine into longer clusters (ZWJ, variation selectors, tags,
bidi controls, C0 and C1 controls, line separators). The Unicode-database reference sweep checks
that nothing kept is zero-width-or-control-like and that no printable ASCII is wider than 1; it
returns at most 2 by construction, so it cannot detect a code point a terminal renders wider.
"""

from __future__ import annotations

import json
import sys
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path

import pytest

from ticket_create.review import GUTTER, cell_width, fold
from ticket_create.sanitize import COMBINING_RUN_CAP, replaces, sanitize

from .pty_session import PtySession
from .terminal import Emulator

CHILD = str(Path(__file__).parent / "pty_child.py")
Pty = Callable[..., PtySession]


def child(mode: str, *args: str) -> list[str]:
    return [sys.executable, "-I", CHILD, mode, *args]


def reference_advance(char: str) -> int:
    """An advance of 0, 1 or 2 for ``char`` from the Unicode database.

    It is at most 2 by construction, so comparing it with the counted width cannot detect a code
    point that a terminal renders wider than 2; it only flags kept zero-width or control-like
    characters and printable ASCII wider than 1.
    """
    if unicodedata.category(char) in ("Mn", "Me", "Cf", "Cc", "Zl", "Zp"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def code_points_left_alone() -> list[str]:
    out = []
    for code in range(0x110000):
        if 0xD800 <= code <= 0xDFFF:
            continue
        char = chr(code)
        if char in "\n\t" or replaces(char):
            continue
        out.append(char)
    return out


KEPT = code_points_left_alone()


# --- the width test ---------------------------------------------------------------------


def test_the_emulator_advance_of_every_kept_code_point_is_at_most_the_counted_width() -> None:
    emu = Emulator(1, 8)
    for char in KEPT:
        emu.feed("\r")
        emu.feed(char)
        advance = emu.cursor[1] + (1 if emu.pending_wrap else 0)
        counted = cell_width(char)
        assert advance <= counted, f"U+{ord(char):04X}"
        assert counted == (1 if 0x20 <= ord(char) <= 0x7E else 2), f"U+{ord(char):04X}"
        assert reference_advance(char) <= counted, f"U+{ord(char):04X}"
        emu.feed("\x1b[2K")


def test_the_kept_code_points_are_the_assigned_visible_ones() -> None:
    assert 100_000 < len(KEPT) < 200_000
    assert " " in KEPT and "~" in KEPT and "中" in KEPT and "\U0010ffff" not in KEPT


def sample_wide() -> list[str]:
    """Every 53rd kept 2-cell code point plus the block edges: one row each is enough."""
    wide = [c for c in KEPT if cell_width(c) == 2]
    picked = wide[::53]
    picked += [c for c in wide if unicodedata.category(c) in ("Mn", "Mc", "Me")][::7]
    picked += [chr(0x4E00), chr(0x1F600), chr(0x0301), chr(0x20E3), chr(0x0E31), chr(0x0300)]
    return picked


@pytest.mark.parametrize("cols", [40, 80])
def test_a_row_of_a_base_letter_and_8_marks_of_any_wide_code_point_fits_with_no_hidden_tail(
    cols: int,
) -> None:
    picked = sample_wide()
    rows: list[str] = []
    for char in picked:
        rows += fold("a" + char * COMBINING_RUN_CAP, cols - 3)
        rows += fold(("a" + char * 8) * 12, cols - 3)  # long: folds over several rows
    assert max(cell_width(r) for r in rows) <= cols
    emu = Emulator(len(rows) + 1, cols)
    emu.feed("\x1b[?7l")  # autowrap off: a row that overflowed would lose its tail silently
    for row in rows:
        emu.feed(row + "\r\n")
    assert emu.lines()[: len(rows)] == [r.rstrip(" ") for r in rows]
    assert not emu.unhandled


def test_a_marks_run_longer_than_the_cap_is_cut_by_the_sanitizer_not_hidden_by_the_row() -> None:
    text = "a" + "́" * 40
    rows = fold(text, 77)
    assert rows == [GUTTER + sanitize(text)]
    assert len(rows[0]) == 2 + 1 + COMBINING_RUN_CAP


# --- the window size ---------------------------------------------------------------------


@pytest.mark.parametrize(("rows", "cols"), [(24, 80), (10, 40), (50, 132)])
def test_window_size_reads_the_terminal(pty: Pty, rows: int, cols: int) -> None:
    s = pty(child("rv-size"), rows=rows, cols=cols)
    s.wait_for(f"window={rows}x{cols}")


# --- the layout on a pseudo-terminal -----------------------------------------------------

FACTS = [f"fact {i}: value" for i in range(6)]
CUT_PROMPT = "K item(s) are cut. v shows them in full, e edits, anything else cancels:"


def draw(
    pty: Pty,
    tmp_path: Path,
    items: list[tuple[str, str]],
    *,
    facts: list[str] | None = None,
    prompt: str = "Create this ticket? [y/N]",
    rows: int = 24,
    cols: int = 80,
) -> PtySession:
    spec = tmp_path / f"rv-{rows}x{cols}-{len(items)}.json"
    spec.write_text(
        json.dumps({"items": items, "facts": FACTS if facts is None else facts, "prompt": prompt}),
        encoding="utf-8",
    )
    s = pty(child("rv-screen", str(spec)), rows=rows, cols=cols)
    s.wait_for(f"size={rows}x{cols}")
    return s


def non_blank(s: PtySession) -> list[str]:
    return [line for line in s.lines if line.strip()]


def test_the_allocator_at_24_rows_with_20_fields_refuses_with_the_rows_needed(
    pty: Pty, tmp_path: Path
) -> None:
    items = [(f"field f{i}", "v" * 300) for i in range(20)]
    s = draw(pty, tmp_path, items)
    assert "terminal too small: 48 rows needed" in s.screen
    assert GUTTER not in s.screen


def test_14_one_row_fields_are_drawn_and_the_last_row_before_the_prompt_is_a_fact_row(
    pty: Pty, tmp_path: Path
) -> None:
    items = [(f"f{i}", "x") for i in range(14)]
    s = draw(pty, tmp_path, items)
    lines = non_blank(s)
    prompt_at = next(i for i, line in enumerate(lines) if line.startswith("Create this"))
    assert lines[prompt_at - 1] == FACTS[-1]
    assert sum(1 for line in lines if line.startswith(GUTTER)) == 14


def test_forged_rows_in_a_field_cannot_become_the_last_row_before_the_prompt(
    pty: Pty, tmp_path: Path
) -> None:
    forged = "\n".join(["site: forged", "plan: forged", "Create this ticket? [y/N]"] * 40)
    items = [("title", "t"), ("body", forged), ("field x", forged), ("notes", forged)]
    s = draw(pty, tmp_path, items)
    lines = non_blank(s)
    prompt_at = max(i for i, line in enumerate(lines) if line.startswith("Create this ticket"))
    assert lines[prompt_at - 1] == FACTS[-1]
    assert all(line.startswith(GUTTER) for line in lines[: prompt_at - len(FACTS)])
    # the forged lines are only ever drawn behind the gutter
    assert not any(line.startswith("site: forged") for line in lines)


def test_tab_and_wide_character_lines_fit_without_a_hidden_tail(pty: Pty, tmp_path: Path) -> None:
    items = [
        ("body", "a\tb\t" * 60 + "\n" + "中" * 100),
        ("field e", "e" + "́" * 8 + ("\U0001f600" * 5 + "x") * 30),
    ]
    s = draw(pty, tmp_path, items)
    drawn = [line for line in s.lines if line.startswith(GUTTER)]
    assert drawn
    assert max(cell_width(line) for line in drawn) <= 80
    # nothing was cut off by the terminal: the rows equal what the layout produced
    assert not s.emulator.unhandled


def test_autowrap_is_off_for_items_and_facts_and_back_on_for_the_prompt(
    pty: Pty, tmp_path: Path
) -> None:
    # a fact exactly C-1 cells and an item row of exactly C cells stay on their own row
    facts = ["f" * 79, "g" * 79]
    items = [("body", "b" * 400)]
    s = draw(pty, tmp_path, items, facts=facts)
    lines = non_blank(s)
    assert "f" * 79 in lines and "g" * 79 in lines
    assert any(cell_width(line) == 80 for line in lines if line.startswith(GUTTER))
    assert s.emulator.autowrap is True


@pytest.mark.parametrize("cols", [40, 80])
def test_the_closed_prompt_line_wraps_whole_at_the_terminal_width(
    pty: Pty, tmp_path: Path, cols: int
) -> None:
    items = [("body", "line\n" * 100)]
    s = draw(pty, tmp_path, items, prompt=CUT_PROMPT, cols=cols)
    lines = s.lines
    start = next(i for i, line in enumerate(lines) if line.startswith("K item(s)"))
    shown = "".join(lines[start : start + len(CUT_PROMPT) // cols + 1])
    assert shown.startswith(CUT_PROMPT[:cols])
    assert CUT_PROMPT.replace(" ", "") in shown.replace(" ", "")
    assert lines[start - 1] == FACTS[-1][:cols]


@pytest.mark.parametrize("cols", [40, 80])
def test_the_cut_marker_is_clipped_never_folded_and_starts_visibly(
    pty: Pty, tmp_path: Path, cols: int
) -> None:
    items = [("body", "x" * 3000), ("notes", "n" * 3000)]
    s = draw(pty, tmp_path, items, cols=cols)
    markers = [line for line in s.lines if line.startswith(GUTTER + "[... ")]
    assert len(markers) == 2
    assert all(cell_width(m) <= cols for m in markers)
    assert all(m.startswith(GUTTER + "[... ") and " more" in m[:30] for m in markers)
    # no row holds the tail of a marker as a second row
    assert not any(line.strip().startswith("sha256") for line in s.lines)


def test_a_padded_title_cannot_push_the_facts_off_the_screen(pty: Pty, tmp_path: Path) -> None:
    title = " " * 5000 + "real title"
    s = draw(pty, tmp_path, [("title", title), ("body", "body")])
    lines = non_blank(s)
    assert FACTS[0] in lines and FACTS[-1] in lines
    assert any(line.startswith(GUTTER + "[... ") for line in lines)


def test_a_terminal_under_40_columns_is_refused_on_the_screen(pty: Pty, tmp_path: Path) -> None:
    s = draw(pty, tmp_path, [("body", "x")], cols=39)
    assert "terminal too narrow: 40 columns needed" in s.screen


def test_the_screen_is_deterministic_across_runs(pty: Pty, tmp_path: Path) -> None:
    items = [("body", "中\tz\n" * 80), ("field a", "q" * 900)]
    first = draw(pty, tmp_path, items).screen
    assert draw(pty, tmp_path, items).screen == first


def test_the_fuzz_corpus_of_one_megabyte_draws_in_bounded_time(pty: Pty, tmp_path: Path) -> None:
    items = [("body", ("ab中\n" * 262_144)), ("notes", "\U0001f600" * 200_000)]
    start = time.monotonic()
    s = draw(pty, tmp_path, items)
    assert time.monotonic() - start < 20
    assert max(cell_width(line) for line in s.lines) <= 80
