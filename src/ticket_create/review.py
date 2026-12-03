"""The pure layout of the review screen: width rule, clip, fold and the row allocator.

Rules: docs/interface.md, "Review screen". Nothing here reads or writes a terminal. The
screen renderer (issue #32) and the ``v`` viewer (issue #33) build on these functions.

    cell_width(text)            cells by the width rule (printable ASCII 1, all else 2)
    clip(text, cells, marker)   cut to ``cells`` cells, never inside a code point or a marker
    fold(text, width, gutter)   rows of at most ``width`` cells, each behind the gutter
    allocate_rows(items, ...)   the one row allocator: floor of two rows per item
    prompt_rows(text, cols)     rows a closed prompt line takes at ``cols`` columns
    normalize_size(rows, cols)  unknown or non-positive sizes become 24 and 80
    build_items(...)            the items of the gutter zone, in the fixed order
    build_facts(values, cols)   the fact rows, each clipped to ``cols - 1`` cells, never folded
    render_screen(tty, ...)     draw the whole screen; the caller then asks ``Drawn.prompt``

Every text that is measured goes through the one sanitizer first (it is idempotent, so a
caller that already sanitized loses nothing); ``cell_width`` is the bare rule and measures
the string it is given.
"""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .sanitize import CUT_MARKER, sanitize
from .sanitize import clip as _clip_chars

if TYPE_CHECKING:  # terminal imports this module (normalize_size), so only the type comes in
    from .terminal import Tty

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
    """Rows the prompt line takes at ``cols`` columns, counting the answer's cursor row.

    A line that fills the last column leaves the cursor waiting to wrap, so the answer is typed
    on the next row: ``len // cols + 1`` for ASCII (1 cell a character). A 2-cell code point that
    does not fit the rest of a row starts the next one, as a terminal with autowrap on does it.
    The text is measured as given: sanitize it first (the prompt writer does).
    """
    cols = max(cols, 1)
    if text.isascii() and text.isprintable():
        return len(text) // cols + 1
    row = used = 0
    for ch in text:
        w = 1 if 0x20 <= ord(ch) <= 0x7E else 2
        if used + w > cols:
            row += 1
            used = 0
        used += w
    return row + used // cols + 1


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


def digest_of(text: str) -> str:
    """The sha256 (hex) of the sanitized ``text``: the key of the viewer's ``seen`` set.

    The label is not part of it, so two items with identical text share a digest (by design:
    showing one shows the other's text too).
    """
    return hashlib.sha256(sanitize(text).encode("utf-8")).hexdigest()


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
        digest = digest_of(it.text)
        if a == f:
            placed.append(Placed(it, tuple(GUTTER + r.text for r in rws), False, 0, digest))
            continue
        shown = rws[: a - 1]
        hidden = len(clean) - sum(r.consumed for r in shown)
        marker = f"[... {hidden} more characters; sha256 {digest[:DIGEST_CHARS]}]"
        out = tuple(GUTTER + r.text for r in shown) + (GUTTER + clip(marker, width, marker=""),)
        placed.append(Placed(it, out, True, hidden, digest))
    return Layout(tuple(placed), budget)


# --- the screen (issue #32) --------------------------------------------------------------

MAX_FACTS = 16
REFUSED_PROMPT = "e edits, anything else cancels:"
"""The closed line of a refused screen (too narrow or too small): only ``e`` and cancel."""

_MIN_REFUSAL_CELLS = 12
"""At one row the refusal is shown only when at least this many cells are left beside the prompt."""

_HOME_CLEAR = "\x1b[H\x1b[2J"
_AUTOWRAP_OFF = "\x1b[?7l"
_AUTOWRAP_ON = "\x1b[?7h"


def gutter(text: str, cols: int) -> list[str]:
    """``text`` folded behind the bar for a screen of ``cols`` columns (the viewer uses it).

    The screen's own rows come from ``allocate_rows``, which shares this fold. ``cols`` must be at
    least 5 (a 2-cell code point beside the 3-cell bar); a narrower value raises ``ValueError``.
    """
    return fold(text, cols - 3)


def _quoted(text: str) -> str:
    return '"' + _single_line(sanitize(text)).replace("\\", "\\\\").replace('"', '\\"') + '"'


def suggested_value(field: str, stored: object, fixed_labels: Sequence[str] = ()) -> str:
    """The text of a ``suggested`` item (interface: Review screen, rules).

    ``type`` and ``parent`` give the stored value or ``none``; ``ticket_labels`` gives the stored
    list joined, or, when it is None (the artifact had no labels), ``omitted`` and the fixed labels.
    """
    if field in ("type", "parent"):
        return "none" if stored is None else str(stored)
    if field == "ticket_labels":
        if stored is None:
            return "omitted " + ", ".join(fixed_labels)
        if isinstance(stored, (list, tuple)):
            return ", ".join(str(v) for v in stored)
        raise ValueError("ticket_labels is a list or None")
    raise ValueError(f"no suggestion rule for {field!r}")


LINK_GLOSSARY = "outward: the new ticket is the source; inward: the new ticket is the target"
"""The fixed last row of the first ``link`` item (interface: Review screen, rules)."""
_DIRECTION_WORDS = {
    "outward": "(the new ticket is the source)",
    "inward": "(the new ticket is the target)",
}


def link_item_text(
    link_type: str, direction: str, other: str, second: str | None, *, first: bool
) -> str:
    """The text of a ``link N`` item: ``TYPE DIRECTION KEY`` with the closed direction words,
    then the other ticket's ``OTHERTYPE: OTHERTITLE`` (provider text) or the plan's phrase, and,
    for the first link, the fixed glossary row. The parenthesis is closed text from the direction,
    never provider text."""
    rows = [f"{link_type} {direction} {other} {_DIRECTION_WORDS.get(direction, '')}".rstrip()]
    if second:
        rows.append(second)
    if first:
        rows.append(LINK_GLOSSARY)
    return "\n".join(rows)


def build_items(
    *,
    title: str,
    body: str,
    notes: str | None = None,
    fields: Sequence[tuple[str, str]] = (),
    labels: Sequence[str] = (),
    assignee: str | None = None,
    links: Sequence[str] = (),
    suggestions: Sequence[tuple[str, str]] = (),
    sprint_name: str | None = None,
    existing_ticket: str | None = None,
    reason: str | None = None,
    hint: str | None = None,
    hooks: Sequence[str] = (),
    duplicates: Sequence[str] = (),
) -> list[Item]:
    """The items of the gutter zone in the fixed order (all model or provider text)."""
    items = [Item("title", title), Item("body", body)]
    if notes:
        items.append(Item("notes", notes))
    items += [Item("field " + name, text) for name, text in fields]
    if labels:
        items.append(Item("labels", ", ".join(labels)))
    if assignee not in (None, "me", "none"):
        items.append(Item("assignee", str(assignee)))
    items += [Item(f"link {n}", text) for n, text in enumerate(links, 1)]
    items += [Item("suggested " + name, text) for name, text in suggestions]
    if sprint_name:
        items.append(Item("sprint", sprint_name))
    if existing_ticket:
        items.append(Item("existing ticket", existing_ticket))
    if reason or hint:
        items.append(Item("reason", "\n".join(part for part in (reason, hint) if part)))
    if hooks:
        items.append(Item("hooks", ", ".join(_quoted(h) for h in hooks)))
    if duplicates:
        items.append(Item("possible duplicates", "\n".join(duplicates)))
    return items


@dataclass(frozen=True)
class FactValues:
    """The values of the facts block. Optional rows are left out when their value is empty.

    ``origin`` is not optional: its row is always shown, as given.
    """

    site: str
    project: str
    repo: str
    type: str
    parent: str | None
    assignee: str
    labels: int
    fields: int
    sprint_id: int | None
    sprint_board: str | None
    origin: str
    overridden: Sequence[str]
    warnings: Sequence[tuple[str, int]]
    plan: str
    title: str
    earlier_attempts: str | None
    """The whole ``earlier attempts: N (KEYS)`` row, or None when ``generation`` is 0."""
    links: int = 0
    """The number of links; the ``links: N`` row is shown only when it is above 0."""


def _title_row(title: str, width: int) -> str:
    # Sanitize the whole title, not a raw prefix: sanitize can shorten text (runs of combining
    # marks), so a raw prefix could cut the wrong text. Each remaining character takes at least
    # one cell and an escape only adds more, so a row never shows more than ``width`` of them:
    # refit on that head.
    raw = _single_line(sanitize(title))[: max(width, 0)]
    prefix = 'title: "'
    suffix = f'" ({len(title)} chars)'
    room = width - len(prefix) - len(suffix)

    def escaped(text: str) -> str:
        return text.replace("\\", "\\\\").replace('"', '\\"')

    shown = escaped(raw)
    if cell_width(shown) > room:
        keep = max(room, 0)
        shown = escaped(clip(raw, keep))
        while keep > 0 and cell_width(shown) > room:  # escapes made the clip too long
            keep -= 1
            shown = escaped(clip(raw, keep))
    return prefix + shown + suffix


def build_facts(v: FactValues, cols: int) -> list[str]:
    """One row per fact, each at most ``cols - 1`` cells, never folded (at most ``MAX_FACTS``)."""
    width = max(cols - 1, 0)
    rows = [f"site: {v.site}", f"project: {v.project}", f"repo: {v.repo}"]
    rows.append(f"type: {_quoted(v.type)}")
    if v.parent is not None:
        rows.append(f"parent: {v.parent}")
    rows.append(f"assignee: {v.assignee}")
    rows += [f"labels: {v.labels}", f"fields: {v.fields}"]
    if v.links:
        rows.append(f"links: {v.links}")
    if v.sprint_id is not None:
        board = f" board {_quoted(v.sprint_board)}" if v.sprint_board is not None else ""
        rows.append(f"sprint: id {v.sprint_id}{board}")
    rows.append(f"origin: {v.origin}")
    if v.overridden:
        rows.append("overridden: " + ", ".join(v.overridden))
    if v.warnings:
        rows.append("warnings: " + ", ".join(f"{code} {count}" for code, count in v.warnings))
    rows.append(f"plan: {v.plan}")
    title = _title_row(v.title, width)
    rows.append(title)
    if v.earlier_attempts:
        rows.append(v.earlier_attempts)
    if len(rows) > MAX_FACTS:  # not an assert: it must hold under -O too
        raise ValueError(f"a fact is never dropped silently: {len(rows)} rows, at most {MAX_FACTS}")
    return [clip(r, width) for r in rows]


@dataclass(frozen=True)
class Drawn:
    """What ``render_screen`` drew: the layout, the question to ask and the refusal state."""

    layout: Layout
    prompt: str
    """The closed line and a space, for ``terminal.prompt`` (autowrap is on when it is written)."""

    @property
    def refused(self) -> bool:
        return self.layout.refusal is not None

    @property
    def cut(self) -> int:
        return len(self.layout.cut_items)

    @property
    def cut_digests(self) -> frozenset[str]:
        """The digests of the items that lost rows: ``y`` waits until the viewer showed each."""
        return self.layout.cut_digests

    @property
    def answers(self) -> tuple[str, ...] | None:
        """``("e",)`` when refused (no ``y``, ``accept`` or ``v``); None: ask the screen state."""
        return ("e",) if self.refused else None


def render_screen(
    tty: Tty,
    items: Sequence[Item],
    facts: Sequence[str],
    prompt_for: Callable[[int], str],
    *,
    rows: int,
    cols: int,
) -> Drawn:
    """Draw the whole screen with one write and return what to ask.

    ``prompt_for(k)`` is the state's closed line when ``k`` items are cut. The rows reserved for it
    are the larger of ``prompt_for(0)`` and ``prompt_for(len(items))``, so the allocator's budget
    holds whatever count the layout ends with. Everything model-written goes through the
    allocator; fact rows are clipped to ``cols - 1`` cells here again. Only four sequences are
    ever written: home, clear, autowrap off (items and facts) and autowrap on (before the prompt).
    A refused layout draws the refusal line, clipped, and asks ``REFUSED_PROMPT``; on a one-row
    terminal the refusal and the prompt share the row (the refusal is left out when under 12
    cells fit beside the prompt). ``prompt_for`` text is sanitized once here and measured by cells
    (what ``terminal.prompt`` writes), so ``Drawn.prompt`` is the exact text of the question.
    ``ValueError`` when ``facts`` is empty or holds more than ``MAX_FACTS`` rows. A write that is
    interrupted (a signal) turns autowrap back on before the exception goes on.
    """
    if not facts or len(facts) > MAX_FACTS:
        raise ValueError(f"a screen has 1 to {MAX_FACTS} fact rows, got {len(facts)}")
    rows, cols = normalize_size(rows, cols)
    fact_rows = [clip(f, cols - 1) for f in facts]

    def closed(cut: int) -> str:  # what terminal.prompt will write: sanitized, plus one space
        # one line: a newline or tab would move the cursor past what prompt_rows counted, and
        # sanitizing again in terminal.prompt then changes nothing (measured == written)
        return _single_line(sanitize(prompt_for(cut))) + " "

    reserved = max(prompt_rows(closed(0), cols), prompt_rows(closed(len(items)), cols))
    layout = allocate_rows(list(items), rows, cols, fact_rows=len(fact_rows), prompt_rows=reserved)
    out = [_HOME_CLEAR, _AUTOWRAP_OFF]
    if layout.refusal is not None:
        prompt = REFUSED_PROMPT + " "
        if rows >= 2:
            out.append(clip(layout.refusal, cols - 1) + "\r\n")
        else:  # one row: the refusal shares it with the prompt, or is left out when it cannot fit
            room = cols - 1 - len(prompt) - 1
            if room >= _MIN_REFUSAL_CELLS:
                out.append(clip(layout.refusal, room) + " ")
    else:
        for placed in layout.items:
            out += [row + "\r\n" for row in placed.rows]
        out += [row + "\r\n" for row in fact_rows]
        prompt = closed(len(layout.cut_items))
    out.append(_AUTOWRAP_ON)
    try:
        tty.write("".join(out))
    except BaseException:  # a signal while the write blocks: never leave autowrap off
        try:
            tty.write(_AUTOWRAP_ON)
        except OSError:
            pass
        raise
    return Drawn(layout, prompt)
