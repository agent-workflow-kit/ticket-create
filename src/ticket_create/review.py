"""The pure layout of the review screen: width rule, clip, fold and the row allocator.

Rules: docs/interface.md, "Review screen". Nothing here reads or writes a terminal. The
screen renderer (issue #32) and the ``v`` viewer (issue #33) build on these functions.

    cell_width(text)            cells by the width rule (printable ASCII 1, all else 2)
    clip(text, cells, marker)   cut to ``cells`` cells, never inside a code point or a marker
    fold(text, width, gutter)   rows of at most ``width`` cells, each behind the gutter
    allocate_rows(items, ...)   the one row allocator: floor of two rows per item
    prompt_rows(text, cols)     rows a closed prompt line takes at ``cols`` columns
    normalize_size(rows, cols)  unknown or non-positive sizes become 24 and 80

Every text that is measured goes through the one sanitizer first (it is idempotent, so a
caller that already sanitized loses nothing); ``cell_width`` is the bare rule and measures
the string it is given.
"""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass

from .sanitize import CUT_MARKER, sanitize
from .sanitize import clip as _clip_chars

GUTTER = "│ "
"""The prefix of every gutter row; counted by the width rule like any other text (3 cells)."""

DEFAULT_ROWS = 24
DEFAULT_COLS = 80
MIN_COLS = 40
"""Below this many columns the screen offers only cancel and ``e``."""
VIEWER_MIN_ROWS = 5
"""The ``v`` viewer refuses below this many rows (the viewer itself is issue #33)."""
DIGEST_CHARS = 12


def cell_width(text: str) -> int:
    """Cells ``text`` takes by the width rule: printable ASCII 1, every other code point 2.

    The rule is literal: a control character counts 2 here, although a terminal advances 0
    for it. That is the safe side (never smaller than the real advance), and the sanitizer
    leaves none of them in text that reaches a row (``fold`` turns tab and newline into a
    space and a row break before measuring). It assumes sanitized text: ``fold``, ``clip`` and
    ``allocate_rows`` sanitize first.
    """
    if text.isascii() and text.isprintable():
        return len(text)
    return sum(1 if 0x20 <= ord(c) <= 0x7E else 2 for c in text)


def normalize_size(rows: int, cols: int) -> tuple[int, int]:
    """``(R, C)`` with 24 and 80 for an unknown or non-positive dimension."""
    return (rows if rows > 0 else DEFAULT_ROWS, cols if cols > 0 else DEFAULT_COLS)


def prompt_rows(text: str, cols: int) -> int:
    """Rows the closed prompt line takes at ``cols`` columns, counting the answer's cursor row.

    A line that fills the last column leaves the cursor waiting to wrap, so the answer is typed
    on the next row: ``len // cols + 1``. The prompt is closed ASCII text (1 cell a character).
    """
    return len(text) // max(cols, 1) + 1


def _single_line(text: str) -> str:
    return text.replace("\t", " ").replace("\n", " ")


def _head(text: str, cells: int) -> str:
    """The longest prefix of ``text`` of at most ``cells`` cells (by accumulated width)."""
    used = 0
    for i, ch in enumerate(text):
        used += 1 if 0x20 <= ord(ch) <= 0x7E else 2
        if used > cells:
            return text[:i]
    return text


def clip(text: str, cells: int, marker: str = CUT_MARKER) -> str:
    """``text`` cut to at most ``cells`` cells; a cut text ends with ``marker``.

    The text is sanitized and its tab and newline become spaces. A code point is never split and
    the cut never leaves the start of a ``<U+XXXX>`` marker. ``marker=""`` is a plain clip (used
    for the cut marker row, which is clipped and never folded).
    """
    clean = _single_line(sanitize(text))
    if cell_width(clean) <= cells:
        return clean
    if cell_width(marker) > cells:
        marker = _head(marker, cells)
    room = cells - cell_width(marker)
    used = 0
    count = 0
    for ch in clean:
        w = 1 if 0x20 <= ord(ch) <= 0x7E else 2
        if used + w > room:
            break
        used += w
        count += 1
    return _clip_chars(clean, count) + marker


@dataclass(frozen=True)
class _Row:
    text: str
    consumed: int  # source characters this row accounts for (a final newline included)


def _is_mark(ch: str) -> bool:
    """True for a combining mark, the characters the sanitizer keeps and counts as marks."""
    return unicodedata.category(ch) in ("Mn", "Mc", "Me")


def _wrap(line: str, width: int) -> list[str]:
    """One line (no newline, no tab) as pieces of at most ``width`` cells, at least one.

    Assumes sanitized text (a run of combining marks is at most ``COMBINING_RUN_CAP`` long). A
    base character keeps its combining marks on one row: the break moves back before the base.
    A cluster wider than ``width`` is broken by cells, so the width bound and termination hold.
    """
    if cell_width(line) <= width:
        return [line]
    if line.isascii():
        return [line[i : i + width] for i in range(0, len(line), width)]
    pieces: list[str] = []
    start = 0
    used = 0
    for i, ch in enumerate(line):
        w = 1 if 0x20 <= ord(ch) <= 0x7E else 2
        if used + w > width:
            cut = i
            if _is_mark(ch):
                base = i
                while base > start and _is_mark(line[base]):
                    base -= 1
                if base > start:
                    cut = base
            pieces.append(line[start:cut])
            start = cut
            used = cell_width(line[cut:i])
            if used + w > width:  # the cluster itself is wider than a row: break by cells
                pieces.append(line[start:i])
                start = i
                used = 0
        used += w
    pieces.append(line[start:])
    return pieces


def _fold_rows(clean: str, width: int) -> list[_Row]:
    """The rows of already sanitized text (callers sanitize first); ``width`` is at least 2."""
    if width < 2:
        raise ValueError("fold width must hold one 2-cell code point")
    lines = clean.replace("\t", " ").split("\n")
    rows: list[_Row] = []
    last = len(lines) - 1
    for number, line in enumerate(lines):
        pieces = _wrap(line, width)
        for j, piece in enumerate(pieces):
            newline = 1 if (number < last and j == len(pieces) - 1) else 0
            rows.append(_Row(piece, len(piece) + newline))
    if len(rows) > 1 and clean.endswith("\n") and rows[-1].text == "":
        rows.pop()  # the newline that ended the text starts no row of its own
    return rows


def fold(text: str, width: int, gutter: str = GUTTER) -> list[str]:
    """``text`` sanitized and folded into rows of at most ``width`` cells behind ``gutter``.

    A tab is one space, a newline starts a row, a code point is never split, and empty text is
    one row. A final newline does not add an empty row. Callers guarantee ``width >= 2`` (a wide
    code point must fit; ``allocate_rows`` does so through ``MIN_COLS``): a smaller width raises
    ``ValueError``.
    """
    return [gutter + r.text for r in _fold_rows(sanitize(text), width)]


@dataclass(frozen=True)
class Item:
    """One model- or provider-written item of the gutter zone: a ``label`` and its ``text``."""

    label: str
    text: str


@dataclass(frozen=True)
class Placed:
    """An item with the rows it was given.

    ``rows`` are ready to draw (gutter included); a cut item's last row is the marker row.
    ``digest`` is the sha256 (hex) of the sanitized ``text``, the key of the viewer's ``seen``
    set; ``hidden_chars`` counts the sanitized characters (label included) the cut hides.
    """

    item: Item
    rows: tuple[str, ...]
    cut: bool
    hidden_chars: int
    digest: str


@dataclass(frozen=True)
class Layout:
    """The result of the allocator.

    ``refusal`` is the screen's refusal line (offering only ``e`` and cancel) or None; a refused
    layout has no ``items``. ``rows_needed`` is set for the too-small refusal. ``budget`` is B.
    """

    items: tuple[Placed, ...]
    budget: int
    refusal: str | None = None
    rows_needed: int | None = None

    @property
    def cut_items(self) -> tuple[Placed, ...]:
        """The items that lost rows: ``y`` is refused until the viewer has shown each."""
        return tuple(p for p in self.items if p.cut)

    @property
    def cut_digests(self) -> frozenset[str]:
        return frozenset(p.digest for p in self.items if p.cut)


def _refused(message: str, budget: int, needed: int | None = None) -> Layout:
    return Layout((), budget, message, needed)


def allocate_rows(
    items: list[Item], rows: int, cols: int, *, fact_rows: int, prompt_rows: int
) -> Layout:
    """Give every item rows: ``B = R - F - P - 1`` gutter rows, a floor of two per item.

    Items fold at ``W = C - 3``. An item whose fold has more than two rows has a floor of two (one
    text row and the marker row); spare rows go one at a time in item order. An item given fewer
    rows than its fold is cut: its last row is ``[... N more characters; sha256 HEX12]``, clipped
    to ``W`` cells and never folded. The floors not fitting is a refusal with the rows needed.
    """
    if cols < MIN_COLS:
        return _refused(f"terminal too narrow: {MIN_COLS} columns needed", 0)
    budget = rows - fact_rows - prompt_rows - 1
    width = cols - 3
    cleans = [sanitize(f"{it.label}: {it.text}") for it in items]
    folds = [_fold_rows(c, width) for c in cleans]
    full = [len(f) for f in folds]
    floor = [min(n, 2) for n in full]
    needed = sum(floor) + fact_rows + prompt_rows + 1
    if sum(floor) > budget:
        return _refused(f"terminal too small: {needed} rows needed", budget, needed)
    alloc = floor[:]
    spare = budget - sum(floor)
    open_items = [i for i in range(len(items)) if alloc[i] < full[i]]
    while spare > 0 and open_items:
        still: list[int] = []
        for i in open_items:
            if spare > 0:
                alloc[i] += 1
                spare -= 1
            if alloc[i] < full[i]:
                still.append(i)
        open_items = still
    placed: list[Placed] = []
    for it, clean, rws, a, f in zip(items, cleans, folds, alloc, full, strict=True):
        digest = hashlib.sha256(sanitize(it.text).encode("utf-8")).hexdigest()
        if a == f:
            placed.append(Placed(it, tuple(GUTTER + r.text for r in rws), False, 0, digest))
            continue
        shown = rws[: a - 1]
        hidden = len(clean) - sum(r.consumed for r in shown)
        marker = f"[... {hidden} more characters; sha256 {digest[:DIGEST_CHARS]}]"
        out = tuple(GUTTER + r.text for r in shown) + (GUTTER + clip(marker, width, marker=""),)
        placed.append(Placed(it, out, True, hidden, digest))
    return Layout(tuple(placed), budget)
