"""The terminal emulator used by the pseudo-terminal harness (issue #17)."""

from __future__ import annotations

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
        ("́", 2),  # a combining mark too: the rule is an upper bound
        ("中", 2),
        ("\U0001f600", 2),
        ("​", 2),
        ("\x85", 2),
        ("\U0010ffff", 2),
    ],
)
def test_cell_width_follows_the_interface_rule(char: str, width: int) -> None:
    assert cell_width(char) == width


@pytest.mark.parametrize("char", ["a", "é", "中", "\U0001f600", "́", "​"])
def test_cursor_advance_matches_the_width_of_any_code_point(char: str) -> None:
    emu = Emulator(5, 20)
    emu.feed(char)
    assert emu.cursor == (0, cell_width(char))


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


def test_colours_titles_and_charset_selection_are_swallowed() -> None:
    emu = Emulator(2, 20)
    emu.feed("\x1b[1;31mred\x1b[0m\x1b]0;title\x07\x1b]2;t2\x1b\\\x1b(Bok")
    assert emu.lines()[0] == "redok"
    assert emu.unhandled == []


def test_unsupported_sequences_are_recorded_not_ignored() -> None:
    emu = Emulator(2, 20)
    emu.feed("\x1b[5;10r\x1b[?1049h")
    assert emu.unhandled == ["CSI 5;10 r", "CSI ?1049 h"]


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
