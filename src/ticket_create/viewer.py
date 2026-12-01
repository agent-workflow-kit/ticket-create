"""The ``v`` viewer and the seen set (issue #33; interface: Review screen, rules).

    Seen                      the digests of the cut items whose last row was printed
    may_accept(layout, seen)  ``y`` is offered only when every cut item is in ``seen``
    size_guard(...)           an answer typed against a stale size is dropped, ``seen`` cleared
    view_pages(item, R, C)    the rows of one item in full, in pages of ``max(R - 2, 3)``
    view(tty, item, ...)      show one item page by page; the result says if its last row was shown
    view_cut(tty, layout, ..) the ``v`` key: show every cut item, recording each fully shown one

The screen loop (issue #35) calls ``view_cut`` for ``v``, redraws afterwards (``render_screen``
clears the screen), clears ``seen`` on ``e`` and on an override, and calls ``size_guard`` with
the size drawn and the size read before the answer counts.

Everything drawn is a row of ``gutter`` (sanitized, folded, at most C cells) with autowrap off,
plus one header row and one prompt row, so a page takes at most R rows and the cursor never leaves
them. Every exit path (``q``, end of input, a resize, Ctrl-C through ``SignalExit``, any
exception) runs ``terminal_session``, which restores termios and autowrap.
"""

from __future__ import annotations

import os
import signal
import termios
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from .review import VIEWER_MIN_ROWS, Item, Layout, clip, digest_of, gutter
from .terminal import SignalExit, Tty, terminal_session, window_size

VIEWER_MIN_COLS = 5
"""``gutter`` needs a 2-cell code point beside the 3-cell bar."""

ViewEnd = Literal["done", "quit", "eof", "resized", "too_small"]
"""``done``: Enter on the last page. ``quit``: ``q`` or any other line. ``eof``: end of input or a
partial line. ``resized``: R or C changed before a page. ``too_small``: refused (R or C)."""

_HOME_CLEAR = "\x1b[H\x1b[2J"
_AUTOWRAP_OFF = "\x1b[?7l"


class Seen:
    """The digests (``Placed.digest``) of the cut items the viewer showed to their last row.

    Keyed on the sha256 of the item's sanitized text, never on a position or a label: items with
    identical text share a digest, so showing one counts for both (the text is identical).
    """

    def __init__(self) -> None:
        self._digests: set[str] = set()

    def add(self, digest: str) -> None:
        self._digests.add(digest)

    def add_all(self, digests: Iterable[str]) -> None:
        self._digests.update(digests)

    def record(self, result: ViewResult) -> None:
        """Add the digest of ``result`` when, and only when, its last row was printed."""
        if result.complete:
            self._digests.add(result.digest)

    def covers(self, layout: Layout) -> bool:
        """True when every item cut in ``layout`` is in the set."""
        return layout.cut_digests <= self._digests

    def clear(self) -> None:
        self._digests.clear()

    def __contains__(self, digest: object) -> bool:
        return digest in self._digests

    def __len__(self) -> int:
        return len(self._digests)


@dataclass(frozen=True)
class ViewResult:
    """What ``view`` did with one item.

    ``digest`` is computed by the viewer from the item text it was given (a caller cannot name a
    different one); ``complete`` is True only when the item's last row was printed.
    """

    digest: str
    complete: bool
    end: ViewEnd

    def __post_init__(self) -> None:
        if self.complete and self.end in ("too_small", "resized"):
            raise ValueError(f"a {self.end} view cannot have shown the last page")
        if self.end == "done" and not self.complete:
            raise ValueError("a view that is done showed its last page")


def may_accept(layout: Layout, seen: Seen) -> bool:
    """True when ``y`` may be offered: the layout is not refused and every cut item was shown."""
    return layout.refusal is None and seen.covers(layout)


def size_guard(drawn: tuple[int, int] | None, current: tuple[int, int], seen: Seen) -> bool:
    """True when ``current`` (R, C) equals the size the screen was ``drawn`` at.

    On a change it clears ``seen`` (a screen at another size shows other rows) and returns False:
    the caller drops the answer it just read and draws again. ``drawn=None`` is the first draw.
    Call it with the new size before each draw too, so a change between draws clears the set.
    """
    if drawn is None or drawn == current:
        return True
    seen.clear()
    return False


def view_pages(item: Item, rows: int, cols: int) -> list[list[str]]:
    """The whole item (``label: text``) as gutter rows in pages of ``max(R - 2, 3)``.

    ``ValueError`` below ``VIEWER_MIN_ROWS`` rows or ``VIEWER_MIN_COLS`` columns.
    """
    if rows < VIEWER_MIN_ROWS or cols < VIEWER_MIN_COLS:
        raise ValueError("terminal too small for the viewer")
    lines = gutter(f"{item.label}: {item.text}", cols)
    size = max(rows - 2, 3)
    return [lines[i : i + size] for i in range(0, len(lines), size)]


def _cooked(tty: Tty, *, flush: bool) -> None:
    """Canonical mode with echo and signals; ``flush`` drops input typed ahead."""
    attrs = termios.tcgetattr(tty.fd)
    attrs[0] |= termios.ICRNL
    attrs[3] |= termios.ICANON | termios.ECHO | termios.ISIG | termios.ECHOE | termios.ECHOCTL
    termios.tcsetattr(tty.fd, termios.TCSAFLUSH if flush else termios.TCSADRAIN, attrs)


def _read_key(tty: Tty) -> Literal["enter", "quit", "eof"]:
    """One line: an empty line (just Enter) pages, any other complete line stops, else end of input.

    A line holding spaces or tabs is not empty: it stops. Typed-ahead input is dropped by the
    caller before the page is drawn (never here, after the draw: a key typed once the page is on
    the screen must be kept).
    """
    try:
        data = os.read(tty.fd, 4096)
    except KeyboardInterrupt:
        raise SignalExit(130, signal.SIGINT) from None
    except OSError:
        return "eof"
    if not data.endswith(b"\n"):
        return "eof"
    if data in (b"\n", b"\r\n"):
        return "enter"
    return "quit"


def _refuse(tty: Tty, rows: int, cols: int) -> None:
    what = "rows" if rows < VIEWER_MIN_ROWS else "columns"
    need = VIEWER_MIN_ROWS if what == "rows" else VIEWER_MIN_COLS
    width = max(cols - 1, 0)
    out = [_HOME_CLEAR, _AUTOWRAP_OFF, clip(f"terminal too small: {need} {what} needed", width)]
    if rows >= 2:
        out.append("\r\n" + clip("Enter returns: ", width))
    try:
        _cooked(tty, flush=False)
        tty.write("".join(out))
        _read_key(tty)
    except (OSError, termios.error):  # a hung-up terminal: nothing to wait for
        pass


def _view(tty: Tty, item: Item, rows: int, cols: int, heading: str) -> ViewResult:
    digest = digest_of(item.text)
    if rows < VIEWER_MIN_ROWS or cols < VIEWER_MIN_COLS:
        _refuse(tty, rows, cols)
        return ViewResult(digest, False, "too_small")
    pages = view_pages(item, rows, cols)
    width = cols - 1
    try:
        _cooked(tty, flush=True)  # drops what was typed before page 1
    except (OSError, termios.error):
        return ViewResult(digest, False, "eof")
    for number, page in enumerate(pages, 1):
        if window_size(tty) != (rows, cols):
            return ViewResult(digest, False, "resized")
        last = number == len(pages)
        head = clip(f"{heading}, page {number} of {len(pages)}", width)
        ask = "Enter or q returns: " if last else "Enter for the next page, q stops: "
        screen = _HOME_CLEAR + _AUTOWRAP_OFF + head + "\r\n"
        screen += "".join(row + "\r\n" for row in page) + clip(ask, width)
        try:
            if number > 1:  # the keys typed ahead of this page go before it is drawn, not after
                termios.tcflush(tty.fd, termios.TCIFLUSH)
            tty.write(screen)
        except (OSError, termios.error):
            return ViewResult(digest, False, "eof")
        key = _read_key(tty)
        if key == "enter" and not last:
            continue
        if key == "enter":
            return ViewResult(digest, True, "done")
        return ViewResult(digest, last, key)
    raise AssertionError("an item has at least one page")  # pragma: no cover


def view(tty: Tty, item: Item, *, rows: int, cols: int, heading: str = "item") -> ViewResult:
    """Show ``item`` in full, page by page; Enter pages, ``q`` stops.

    ``rows`` and ``cols`` are the size read before the call; a change before any page ends the view
    as ``resized``. The result's ``complete`` is True only when the last page was printed (``q`` on
    that page still counts: its last row was shown). Use ``Seen.record`` to apply it.
    """
    with terminal_session(tty):
        return _view(tty, item, rows, cols, heading)


def view_cut(tty: Tty, layout: Layout, seen: Seen, *, rows: int, cols: int) -> ViewEnd:
    """The ``v`` key: show every cut item of ``layout`` in turn and record the fully shown ones.

    Stops at the first item that does not end ``done`` (``q``, end of input, a resize, a refusal)
    and returns why; the caller draws the screen again either way. With nothing cut it returns
    ``done`` and draws nothing.
    """
    cut = layout.cut_items
    with terminal_session(tty):
        for number, placed in enumerate(cut, 1):
            result = _view(tty, placed.item, rows, cols, f"cut item {number} of {len(cut)}")
            seen.record(result)
            if result.end != "done":
                return result.end
    return "done"
