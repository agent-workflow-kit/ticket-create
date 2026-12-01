"""The terminal emulator used by the pseudo-terminal harness (issue #17)."""

from __future__ import annotations

import unicodedata

import pytest

from tests.terminal import Emulator, cell_width


@pytest.mark.parametrize(
    ("char", "width"),
    [
        ("a", 1),
        (" ", 1),
        ("~", 1),
        ("\x00", 0),
        ("\x1b", 0),
        ("\x7f", 0),
        ("é", 2),  # every code point that is not printable ASCII counts 2
        ("\u0301", 2),  # a combining mark too: the rule is an upper bound
        ("中", 2),
        ("\U0001f600", 2),
        ("\u200b", 2),  # zero-width space
        ("\x85", 2),
        ("\U0010ffff", 2),
    ],
)
def test_cell_width_follows_the_interface_rule(char: str, width: int) -> None:
    assert cell_width(char) == width


@pytest.mark.parametrize("char", ["a", "\u00e9", "\u4e2d", "\U0001f600", "\u0301", "\u200b"])
def test_cursor_advance_is_wired_to_cell_width(char: str) -> None:
    """Wiring only: the emulator advances by ``cell_width``; the rule itself is checked below."""
    emu = Emulator(5, 20)
    emu.feed(char)
    assert emu.cursor == (0, cell_width(char))


def _reference_width(char: str) -> int:
    """An independent width from the Unicode database: 0 zero-width or control, 2 wide, else 1."""
    if unicodedata.category(char) in ("Mn", "Me", "Cf", "Cc", "Zl", "Zp"):
        return 0
    if unicodedata.east_asian_width(char) in ("W", "F"):
        return 2
    return 1


def test_cell_width_never_undercounts_any_code_point() -> None:
    for code in range(0x110000):
        if 0xD800 <= code <= 0xDFFF:
            continue
        char = chr(code)
        reference = _reference_width(char)
        assert reference <= cell_width(char), f"U+{code:04X}"
        if reference == 2:
            assert cell_width(char) == 2, f"U+{code:04X}"


def test_plain_text_and_line_breaks() -> None:
    emu = Emulator(3, 10)
    emu.feed("ab\r\ncd")
    assert emu.lines() == ["ab", "cd", ""]
    assert emu.cursor == (1, 2)


def test_a_bare_line_feed_keeps_the_column() -> None:
    emu = Emulator(3, 10)
    emu.feed("ab\ncd")
    assert emu.lines() == ["ab", "  cd", ""]


def test_autowrap_on_defers_the_wrap_until_the_next_character() -> None:
    emu = Emulator(3, 4)
    emu.feed("abcd")
    assert emu.cursor == (0, 3)
    assert emu.pending_wrap
    emu.feed("e")
    assert emu.lines() == ["abcd", "e", ""]
    assert emu.cursor == (1, 1)


def test_autowrap_off_overwrites_the_last_cell() -> None:
    emu = Emulator(3, 4)
    emu.feed("\x1b[?7labcdefg")
    assert not emu.autowrap
    assert emu.lines() == ["abcg", "", ""]
    assert emu.cursor == (0, 3)
    emu.feed("\x1b[?7h" + "h")
    assert emu.autowrap
    assert emu.lines()[0] == "abch"


def test_a_wide_character_that_does_not_fit_wraps_with_autowrap_on() -> None:
    emu = Emulator(3, 4)
    emu.feed("abc中")
    assert emu.lines() == ["abc", "中", ""]
    assert emu.cursor == (1, 2)


def test_a_wide_character_that_does_not_fit_is_dropped_with_autowrap_off() -> None:
    emu = Emulator(3, 4)
    emu.feed("\x1b[?7labc中z")
    assert emu.lines() == ["abcz", "", ""]


def test_scrolling_keeps_the_scrolled_off_lines() -> None:
    emu = Emulator(2, 5)
    emu.feed("one\r\ntwo\r\nthree")
    assert emu.lines() == ["two", "three"]
    assert emu.scrollback == ["one"]


def test_overwriting_half_of_a_wide_character_blanks_the_other_half() -> None:
    emu = Emulator(2, 6)
    emu.feed("中\x1b[1;2Hx")
    assert emu.lines()[0] == " x"
    emu.feed("\x1b[1;1H中\x1b[1;1Hy")
    assert emu.lines()[0] == "y"
    assert emu.cell(0, 1) == " "


def test_cursor_movement_and_erase() -> None:
    emu = Emulator(3, 10)
    emu.feed("abcdef\x1b[3D")
    assert emu.cursor == (0, 3)
    emu.feed("\x1b[K")
    assert emu.lines()[0] == "abc"
    emu.feed("\x1b[2;4Hz")
    assert emu.lines()[1] == "   z"
    emu.feed("\x1b[1;1H\x1b[B\x1b[C")
    assert emu.cursor == (1, 1)
    emu.feed("\x1b[2J")
    assert emu.lines() == ["", "", ""]


def test_cursor_positions_are_clamped() -> None:
    emu = Emulator(3, 10)
    emu.feed("\x1b[99;99H")
    assert emu.cursor == (2, 9)
    emu.feed("\x1b[99A\x1b[99D")
    assert emu.cursor == (0, 0)


def test_save_and_restore_cursor() -> None:
    emu = Emulator(3, 10)
    emu.feed("ab\x1b7\x1b[3;3Hz\x1b8c")
    assert emu.lines() == ["abc", "", "  z"]


def test_bracketed_paste_and_cursor_visibility_modes_are_tracked() -> None:
    emu = Emulator(3, 10)
    assert not emu.bracketed_paste
    emu.feed("\x1b[?2004h\x1b[?25l")
    assert emu.bracketed_paste
    assert not emu.cursor_visible
    emu.feed("\x1b[?2004l\x1b[?25h")
    assert not emu.bracketed_paste
    assert emu.cursor_visible


def test_alternate_screen_and_mouse_modes_are_tracked() -> None:
    emu = Emulator(3, 10)
    emu.feed("\x1b[?1049h\x1b[?1000h\x1b[?1006h")
    assert emu.alternate_screen
    assert emu.mouse_modes == {1000, 1006}
    emu.feed("\x1b[?1049l\x1b[?1000l\x1b[?1006l")
    assert not emu.alternate_screen
    assert emu.mouse_modes == set()
    assert emu.unhandled == []


def test_the_legacy_mouse_encodings_and_focus_reporting_are_tracked() -> None:
    emu = Emulator(3, 10)
    emu.feed("\x1b[?9h\x1b[?1005h\x1b[?1015h\x1b[?1004h")
    assert emu.mouse_modes == {9, 1005, 1015, 1004}
    emu.feed("\x1b[?9l\x1b[?1005l\x1b[?1015l\x1b[?1004l")
    assert emu.mouse_modes == set()
    assert emu.unhandled == []


def test_colours_titles_and_charset_selection_are_swallowed() -> None:
    emu = Emulator(2, 20)
    emu.feed("\x1b[1;31mred\x1b[0m\x1b]0;title\x07\x1b]2;t2\x1b\\\x1b(Bok")
    assert emu.lines()[0] == "redok"
    assert emu.unhandled == []


def test_unsupported_sequences_are_recorded_not_ignored() -> None:
    emu = Emulator(2, 20)
    emu.feed("\x1b[5;10r\x1b[?9999h")
    assert emu.unhandled == ["CSI 5;10 r", "CSI ?9999 h"]


def test_a_sequence_split_across_feeds_is_parsed_whole() -> None:
    emu = Emulator(3, 10)
    emu.feed("\x1b[2")
    emu.feed(";3Hq")
    assert emu.lines() == ["", "  q", ""]


def test_utf8_split_across_byte_chunks_is_decoded_whole() -> None:
    emu = Emulator(2, 10)
    data = "中".encode()
    emu.feed(data[:1])
    emu.feed(data[1:])
    assert emu.lines()[0] == "中"
    assert emu.cursor == (0, 2)


def test_invalid_utf8_becomes_a_replacement_character() -> None:
    emu = Emulator(2, 10)
    emu.feed(b"a\xffb")
    assert emu.lines()[0] == "a�b"


def test_resize_keeps_content_and_clamps_the_cursor() -> None:
    emu = Emulator(4, 10)
    emu.feed("aaaa\r\nbbbb\r\ncccc\r\ndddd")
    emu.resize(2, 6)
    assert (emu.rows, emu.cols) == (2, 6)
    assert emu.lines() == ["cccc", "dddd"]
    assert emu.cursor == (1, 4)
    emu.resize(3, 3)
    assert emu.lines() == ["ccc", "ddd", ""]
    assert emu.cursor == (1, 2)


def test_a_custom_width_rule_can_model_a_narrower_terminal() -> None:
    emu = Emulator(2, 10, width=lambda ch: 1 if ord(ch) >= 0x20 else 0)
    emu.feed("中")
    assert emu.cursor == (0, 1)


def test_tabs_advance_to_the_next_stop_and_stop_at_the_edge() -> None:
    emu = Emulator(2, 12)
    emu.feed("a\tb\t\t")
    assert emu.cursor == (0, 11)
    assert emu.lines()[0] == "a       b"


# hardening: bounded sequences, recorded controls, cheap printing ----------------------


def test_an_overlong_csi_is_aborted_and_recorded_without_an_error() -> None:
    emu = Emulator(3, 20)
    emu.feed("\x1b[" + "1" * 5000 + "Cx")
    assert emu.lines()[0] == "x"
    assert len(emu.unhandled) == 1
    assert emu.unhandled[0].startswith("CSI")


def test_a_huge_csi_parameter_is_clamped() -> None:
    emu = Emulator(3, 20)
    emu.feed("\x1b[99999999999999999999C")
    assert emu.cursor == (0, 19)
    assert emu.unhandled == []


def test_an_unterminated_string_is_capped_recorded_and_printing_resumes() -> None:
    emu = Emulator(100, 80)
    emu.feed("\x1b]0;" + "a" * 5000 + "\r\nvisible")
    assert emu.text().endswith("visible")
    assert len(emu.unhandled) == 1
    assert "string" in emu.unhandled[0]


@pytest.mark.parametrize("terminator", ["\x18", "\x1a"])
def test_cancel_and_substitute_end_a_string(terminator: str) -> None:
    emu = Emulator(2, 20)
    emu.feed("\x1b]0;title" + terminator + "after")
    assert emu.lines()[0] == "after"
    assert emu.unhandled == []


def test_printing_does_not_rescan_the_row_for_every_character() -> None:
    calls = 0

    def counting_width(char: str) -> int:
        nonlocal calls
        calls += 1
        return cell_width(char)

    emu = Emulator(24, 80, width=counting_width)
    emu.feed("a" * 20_000)
    # About 4 width lookups per character; a whole-row rescan would take about 80.
    assert calls <= 6 * 20_000


def test_a_c1_control_stays_printed_and_is_recorded() -> None:
    emu = Emulator(2, 10)
    emu.feed("\x9b")
    assert emu.cursor == (0, 2)
    assert emu.unhandled == ["C1 U+009B"]


def test_an_ignored_c0_control_is_recorded() -> None:
    emu = Emulator(2, 10)
    emu.feed("\x07\x00a")
    assert emu.lines()[0] == "a"
    assert emu.unhandled == ["C0 U+0007", "C0 U+0000"]


def test_a_control_inside_a_csi_is_executed() -> None:
    emu = Emulator(2, 10)
    emu.feed("ab\x1b[\r2Cx")
    assert emu.lines()[0] == "abx"
    assert emu.unhandled == []


@pytest.mark.parametrize("abort", ["\x18", "\x1a"])
def test_cancel_and_substitute_abort_a_csi(abort: str) -> None:
    emu = Emulator(2, 10)
    emu.feed("\x1b[3" + abort + "C")
    assert emu.lines()[0] == "C"
    assert emu.unhandled == []


def test_a_non_ascii_character_aborts_a_csi_and_is_printed() -> None:
    emu = Emulator(2, 10)
    emu.feed("\x1b[3\u00e9")
    assert emu.lines()[0] == "\u00e9"
    assert len(emu.unhandled) == 1
    assert emu.unhandled[0].startswith("CSI")


def test_the_unhandled_list_is_capped_with_a_final_count() -> None:
    emu = Emulator(2, 10)
    emu.feed("\x1b[?9999h" * 1500)
    assert len(emu.unhandled) == 1001
    assert emu.unhandled[0] == "CSI ?9999 h"
    assert emu.unhandled[-1] == "... 500 more"


def test_an_erase_line_mode_outside_0_to_2_is_recorded() -> None:
    emu = Emulator(2, 10)
    emu.feed("abc\x1b[7K")
    assert emu.unhandled == ["CSI 7 K"]
    assert emu.lines()[0] == "abc"


def test_shrinking_drops_blank_rows_below_the_cursor_first() -> None:
    emu = Emulator(24, 80)
    emu.feed("ready 24x80\r\n")
    emu.resize(10, 40)
    assert emu.lines()[0] == "ready 24x80"[:40]
    assert emu.scrollback == []
    assert emu.cursor == (1, 0)


def test_shrinking_scrolls_the_top_only_for_the_remainder() -> None:
    emu = Emulator(5, 10)
    emu.feed("a\r\nb\r\nc\r\nd\r\ne\x1b[H")
    emu.resize(3, 10)
    assert emu.lines() == ["c", "d", "e"]
    assert emu.scrollback == ["a", "b"]
    assert emu.cursor == (0, 0)
