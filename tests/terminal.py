"""A small terminal emulator: the screen a real terminal would show (issue #17).

It understands what the review screen, the prompt and the editor wrapper print:
text, ``\\r \\n \\b \\t``, cursor movement and positioning, erasing, save and restore
of the cursor, autowrap on and off (``CSI ? 7 h/l``), bracketed paste mode
(``CSI ? 2004 h/l``) and cursor visibility (``CSI ? 25 h/l``). Colours, window
titles and character-set selection are swallowed. Anything else (scroll regions,
the alternate screen, insert and delete) is recorded in :attr:`Emulator.unhandled`
instead of being silently ignored, so a test can assert the program printed nothing
the emulator does not model. Every control character that has no effect (a C0 control
other than ``\\n \\r \\b \\t`` and the vertical tab and form feed) and every C1 control
(which stays printed, 2 cells) is recorded too, and so is a sequence that was cut short
or ran past a limit (a CSI of more than 64 characters, a string of more than 1024).
The record holds at most 1000 entries, then one final ``"... N more"`` entry.

Inside a CSI the controls ``\\n \\r \\b \\t`` (and the vertical tab and form feed) are
executed as xterm does, CAN and SUB abort the sequence, and a non-ASCII character aborts
it and is then printed.

Cursor advance follows the interface width rule (``docs/interface.md``, Output
sanitizing): a printable ASCII character takes 1 cell, a control character takes 0,
and every other code point takes 2. The rule is an upper bound on what a real
terminal advances, so a screen drawn with it never claims more room than exists.
Pass ``width`` to model a narrower terminal.

Wrapping follows xterm: writing in the last column sets a pending wrap that the next
printable character completes (autowrap on), or leaves the cursor in the last
column so the next character overwrites that cell (autowrap off). A width-2
character that does not fit in the cells left on its line wraps first (autowrap on)
or is dropped (autowrap off); some terminals print it in the last cell instead.
"""

from __future__ import annotations

import codecs
from collections.abc import Callable

_SCROLLBACK_LIMIT = 10_000
_CSI_LIMIT = 64
_STRING_LIMIT = 1024
_UNHANDLED_LIMIT = 1000
_MOUSE_MODES = frozenset({9, 1000, 1002, 1003, 1004, 1005, 1006, 1015})  # 1004: focus events
_PARAM_LIMIT = 99_999


def cell_width(char: str) -> int:
    """Cells one code point takes under the interface rule: 0 control, 1 ASCII, else 2."""
    code = ord(char)
    if code < 0x20 or code == 0x7F:
        return 0
    if code < 0x7F:
        return 1
    return 2


class Emulator:
    """The screen of ``rows`` by ``cols`` cells after the bytes fed so far."""

    def __init__(self, rows: int, cols: int, *, width: Callable[[str], int] = cell_width) -> None:
        if rows < 1 or cols < 1:
            raise ValueError("a screen needs at least one row and one column")
        self.rows = rows
        self.cols = cols
        self._width = width
        self._grid: list[list[str]] = [self._blank_row() for _ in range(rows)]
        self.scrollback: list[str] = []
        self.row = 0
        self.col = 0
        self.pending_wrap = False
        self.autowrap = True
        self.bracketed_paste = False
        self.cursor_visible = True
        self.alternate_screen = False
        self.mouse_modes: set[int] = set()
        self.unhandled: list[str] = []
        self._dropped = 0
        self._saved = (0, 0)
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._state = "ground"
        self._seq = ""
        self._overflow = False
        self._strlen = 0

    # reading the screen -------------------------------------------------------------

    @property
    def cursor(self) -> tuple[int, int]:
        """The zero-based ``(row, column)``; the last column while a wrap is pending."""
        return (self.row, self.col)

    def cell(self, row: int, col: int) -> str:
        """One cell: ``" "`` when blank, ``""`` for the second half of a wide character."""
        return self._grid[row][col]

    def lines(self) -> list[str]:
        """Every screen row as text, trailing blanks removed."""
        return ["".join(r).rstrip(" ") for r in self._grid]

    def text(self) -> str:
        """The screen as one string: rows joined by newlines, trailing blank rows removed."""
        return "\n".join(self.lines()).rstrip("\n")

    # feeding output -----------------------------------------------------------------

    def feed(self, data: str | bytes) -> None:
        """Interpret program output; bytes are decoded as UTF-8 (a split character is kept)."""
        text = data if isinstance(data, str) else self._decoder.decode(data)
        for ch in text:
            self._step(ch)

    def resize(self, rows: int, cols: int) -> None:
        """Change the size, no reflow.

        Shrinking drops blank rows below the cursor from the bottom first; only the
        remainder is cut at the top (those lines go to the scrollback).
        """
        if rows < 1 or cols < 1:
            raise ValueError("a screen needs at least one row and one column")
        while len(self._grid) > rows and self._grid[-1] == self._blank_row():
            if len(self._grid) - 1 <= self.row:
                break
            self._grid.pop()
        while len(self._grid) > rows:
            self._push_scrollback(self._grid.pop(0))
            self.row = max(self.row - 1, 0)
        self.cols = cols
        self._grid = [self._fit(r) for r in self._grid]
        while len(self._grid) < rows:
            self._grid.append(self._blank_row())
        for r in range(len(self._grid)):
            self._heal(r)
        self.rows = rows
        self.row = min(self.row, rows - 1)
        self.col = min(self.col, cols - 1)
        self.pending_wrap = False
        self._saved = (min(self._saved[0], rows - 1), min(self._saved[1], cols - 1))

    # internals ----------------------------------------------------------------------

    def _blank_row(self) -> list[str]:
        return [" "] * self.cols

    def _record(self, what: str) -> None:
        """Note something the emulator does not model (bounded, see the module docstring)."""
        if len(self.unhandled) < _UNHANDLED_LIMIT:
            self.unhandled.append(what)
            return
        self._dropped += 1
        entry = f"... {self._dropped} more"
        if self._dropped == 1:
            self.unhandled.append(entry)
        else:
            self.unhandled[-1] = entry

    def _fit(self, row: list[str]) -> list[str]:
        row = row[: self.cols]
        return row + [" "] * (self.cols - len(row))

    def _push_scrollback(self, row: list[str]) -> None:
        self.scrollback.append("".join(row).rstrip(" "))
        del self.scrollback[:-_SCROLLBACK_LIMIT]

    def _step(self, ch: str) -> None:
        state = self._state
        if state == "ground":
            self._ground(ch)
        elif state == "esc":
            self._escape(ch)
        elif state == "esc_skip":  # one more byte follows (charset selection and the like)
            self._state = "ground"
        elif state == "csi":
            self._csi(ch)
        else:  # "string": OSC, DCS, APC, PM and SOS run to BEL or ST
            self._string(ch)

    def _execute(self, ch: str) -> bool:
        """Run a control character that moves the cursor; False when it is not one of those."""
        if ch in "\n\x0b\x0c":
            self._line_feed()
        elif ch == "\r":
            self.col = 0
            self.pending_wrap = False
        elif ch == "\b":
            self.col = max(self.col - 1, 0)
            self.pending_wrap = False
        elif ch == "\t":
            self.col = min((self.col // 8 + 1) * 8, self.cols - 1)
            self.pending_wrap = False
        else:
            return False
        return True

    def _ignored_control(self, ch: str) -> None:
        self._record(f"C0 U+{ord(ch):04X}")

    def _ground(self, ch: str) -> None:
        if ch == "\x1b":
            self._state = "esc"
            return
        if self._execute(ch):
            return
        code = ord(ch)
        if code < 0x20 or code == 0x7F:
            self._ignored_control(ch)  # no effect, but visible to a test
            return
        if 0x80 <= code <= 0x9F:
            self._record(f"C1 U+{code:04X}")  # printed at the upper-bound width
        if self._width(ch) > 0:
            self._print(ch)

    def _escape(self, ch: str) -> None:
        self._state = "ground"
        if ch == "[":
            self._state, self._seq, self._overflow = "csi", "", False
        elif ch in "]PX^_":
            self._state = "string"
            self._seq = ""
            self._strlen = 0
        elif ch in " #()*+-./%":
            self._state = "esc_skip"
        elif ch == "7":
            self._saved = (self.row, self.col)
        elif ch == "8":
            self.row, self.col = self._saved
            self.pending_wrap = False
        elif ch == "D":
            self._line_feed()
        elif ch == "E":
            self._line_feed()
            self.col = 0
        elif ch in "=>":
            pass
        elif ch == "\x1b":
            self._state = "esc"
        else:
            self._record(f"ESC {ch}")

    def _string(self, ch: str) -> None:
        if ch in "\x18\x1a":  # CAN and SUB end the string
            self._state = "ground"
            return
        self._strlen += 1
        if self._strlen > _STRING_LIMIT:
            self._record(f"string longer than {_STRING_LIMIT} characters")
            self._state = "ground"
        elif ch == "\x07":
            self._state = "ground"
        elif ch == "\x1b":
            self._seq = "\x1b"
        elif self._seq == "\x1b":
            self._seq = ""
            self._state = "ground"
            if ch != "\\":  # not a string terminator: it starts a new escape sequence
                self._escape(ch)

    def _csi(self, ch: str) -> None:
        code = ord(ch)
        if ch == "\x1b":
            self._state = "esc"
        elif ch in "\x18\x1a":  # CAN and SUB abort the sequence
            self._state = "ground"
        elif code >= 0x80:  # not part of a sequence: abort it and print the character
            self._record(f"CSI {self._seq} aborted by U+{code:04X}")
            self._state = "ground"
            self._ground(ch)
        elif code < 0x20 or code == 0x7F:
            if not self._execute(ch):
                self._ignored_control(ch)
        elif code <= 0x3F:
            if len(self._seq) < _CSI_LIMIT:
                self._seq += ch
            elif not self._overflow:
                self._overflow = True
                self._record(f"CSI longer than {_CSI_LIMIT} characters")
        else:
            self._state = "ground"
            if not self._overflow:
                self._dispatch(self._seq, ch)

    def _dispatch(self, params: str, final: str) -> None:
        private = params.startswith("?")
        parts = params.lstrip("?").split(";")
        numbers = [min(int(p[:6]), _PARAM_LIMIT) if p.isdigit() else 0 for p in parts]
        first = numbers[0]
        count = first or 1
        if private and final in "hl":
            on = final == "h"
            for mode in numbers:
                if mode == 7:
                    self.autowrap = on
                    if not on:
                        self.pending_wrap = False
                elif mode == 2004:
                    self.bracketed_paste = on
                elif mode == 25:
                    self.cursor_visible = on
                elif mode == 1049:
                    self.alternate_screen = on
                elif mode in _MOUSE_MODES:
                    if on:
                        self.mouse_modes.add(mode)
                    else:
                        self.mouse_modes.discard(mode)
                else:
                    self._record(f"CSI ?{mode} {final}")
            return
        if private or any(c in params for c in " !\"$'<=>"):
            self._record(f"CSI {params} {final}")
            return
        if final == "A":
            self._move(self.row - count, self.col)
        elif final == "B":
            self._move(self.row + count, self.col)
        elif final == "C":
            self._move(self.row, self.col + count)
        elif final == "D":
            self._move(self.row, self.col - count)
        elif final == "E":
            self._move(self.row + count, 0)
        elif final == "F":
            self._move(self.row - count, 0)
        elif final == "G":
            self._move(self.row, count - 1)
        elif final == "d":
            self._move(count - 1, self.col)
        elif final in "Hf":
            self._move(count - 1, (numbers[1] or 1) - 1 if len(numbers) > 1 else 0)
        elif final == "J":
            self._erase_display(first)
        elif final == "K":
            if first in (0, 1, 2):
                self._erase_line(first)
            else:
                self._record(f"CSI {params} K")
        elif final == "m":
            pass
        elif final == "s":
            self._saved = (self.row, self.col)
        elif final == "u":
            self.row, self.col = self._saved
            self.pending_wrap = False
        else:
            self._record(f"CSI {params} {final}")

    def _move(self, row: int, col: int) -> None:
        self.row = min(max(row, 0), self.rows - 1)
        self.col = min(max(col, 0), self.cols - 1)
        self.pending_wrap = False

    def _erase_display(self, mode: int) -> None:
        if mode == 0:
            self._erase_line(0)
            for r in range(self.row + 1, self.rows):
                self._grid[r] = self._blank_row()
        elif mode == 1:
            self._erase_line(1)
            for r in range(self.row):
                self._grid[r] = self._blank_row()
        elif mode in (2, 3):
            self._grid = [self._blank_row() for _ in range(self.rows)]
        else:
            self._record(f"CSI {mode} J")

    def _erase_line(self, mode: int) -> None:
        line = self._grid[self.row]
        start, end = {0: (self.col, self.cols), 1: (0, self.col + 1), 2: (0, self.cols)}.get(
            mode, (0, 0)
        )
        for c in range(start, end):
            line[c] = " "
        self._heal(self.row, start - 1, end)

    def _heal(self, row: int, first: int = 0, last: int | None = None) -> None:
        """Blank the half of a wide character whose other half was erased or overwritten.

        Only the cells from ``first`` to ``last`` (inclusive, default the whole row) are
        looked at, so a write costs the width of the write, not the width of the screen.
        """
        line = self._grid[row]
        stop = self.cols if last is None else min(last + 1, self.cols)
        for c in range(max(first, 0), stop):
            cell = line[c]
            if cell == "" and (c == 0 or line[c - 1] in ("", " ") or self._width(line[c - 1]) != 2):
                line[c] = " "
            elif cell not in ("", " ") and self._width(cell) == 2:
                if c + 1 >= self.cols or line[c + 1] != "":
                    line[c] = " "

    def _line_feed(self) -> None:
        self.pending_wrap = False
        if self.row == self.rows - 1:
            self._push_scrollback(self._grid.pop(0))
            self._grid.append(self._blank_row())
        else:
            self.row += 1

    def _print(self, ch: str) -> None:
        width = max(self._width(ch), 1)
        if self.pending_wrap:
            self.pending_wrap = False
            if self.autowrap:
                self.col = 0
                self._line_feed()
        if self.col + width > self.cols:
            if not self.autowrap or width > self.cols:
                return
            self.col = 0
            self._line_feed()
        line = self._grid[self.row]
        line[self.col] = ch
        for extra in range(1, width):
            line[self.col + extra] = ""
        self._heal(self.row, self.col - 1, self.col + width)
        self.col += width
        if self.col >= self.cols:
            self.col = self.cols - 1
            self.pending_wrap = self.autowrap
