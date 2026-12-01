"""The one sanitizer for every untrusted string that leaves the process.

Rules: docs/interface.md, "Output sanitizing". ``sanitize(text)`` is applied once, at the
point of output. Public API:

    sanitize(text, *, cut_lines=False)  replace, cap mark runs, optionally cut long lines
    replaces(ch)                        True when the sanitizer would replace ``ch`` (``\\n`` and
                                        ``\\t`` count as replaced here: a reader that rejects
                                        every replaceable code point keeps them by hand)
    LINE_CAP, CUT_MARKER, COMBINING_RUN_CAP

Unicode data: "unassigned" is pinned to Unicode 15.0, the data of Python 3.12. Python 3.13
ships 15.1, which assigned a few code points; ``_ASSIGNED_AFTER_15_0`` back-fills those 15.1
code points only, so 3.12 and 3.13 (the CI matrix) give one table. A Python with newer
Unicode (3.14 ships 16.0) gives a different table: the digest test fails there on purpose and
the maintainer must extend ``_ASSIGNED_AFTER_15_0`` with the newly assigned ranges.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

LINE_CAP = 200
CUT_MARKER = "<...>"
COMBINING_RUN_CAP = 8

_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_MARK_CATEGORIES = frozenset({"Mn", "Mc", "Me"})

# The extra set of the interface, plus the variation selectors (also Mn, so they must be
# replaced explicitly), which is the union with ticketctl's explicit list.
_EXPLICIT = frozenset(
    {0x034F, 0x115F, 0x1160, 0x16FE4, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, 0xFFFC}
    | set(range(0x180B, 0x1810))
    | set(range(0xFE00, 0xFE10))
    | set(range(0xE0100, 0xE01F0))
)

# Assigned in Unicode 15.1 and unassigned in 15.0: replaced on every Python (see module doc).
_ASSIGNED_AFTER_15_0 = (
    range(0x2FFC, 0x3000),
    range(0x31EF, 0x31F0),
    range(0x2EBF0, 0x2EE5E),
)

# Printable ASCII never needs a lookup; every other run goes through the table.
# (Patterns stay strings: the process-start guard test refuses any ``.compile`` attribute.)
_NON_PRINTABLE_ASCII_RUN = r"[^\x20-\x7e\n]+"
# A cut never leaves the start of a ``<U+XXXX>`` marker or of the cut marker at the end.
_PARTIAL_MARKER = r"<(?:U(?:\+[0-9A-F]{0,6})?|\.{1,3})?$"


@lru_cache(maxsize=4096)
def _kind(ch: str) -> int:
    """0 kept, 1 replaced, 2 combining mark (kept, counted)."""
    cp = ord(ch)
    if cp in _EXPLICIT or any(cp in r for r in _ASSIGNED_AFTER_15_0):
        return 1
    category = unicodedata.category(ch)
    if category in _CATEGORIES or (category == "Zs" and cp != 0x20):
        return 1
    if category in _MARK_CATEGORIES:
        return 2
    return 0


def replaces(ch: str) -> bool:
    """True when ``ch`` would be replaced by a ``<U+XXXX>`` marker (newline and tab too)."""
    if len(ch) != 1:
        raise ValueError("replaces() takes one code point")
    if ch == "\n" or ch == "\t":
        return True
    return _kind(ch) == 1 if ch != " " else False


def _replace_run(run: str) -> str:
    out: list[str] = []
    marks = 0
    for ch in run:
        if ch == "\t":
            out.append(ch)
            marks = 0
            continue
        kind = _kind(ch)
        if kind == 1:
            out.append(f"<U+{ord(ch):04X}>")
            marks = 0
        elif kind == 2:
            marks += 1
            if marks <= COMBINING_RUN_CAP:
                out.append(ch)
        else:
            out.append(ch)
            marks = 0
    return "".join(out)


def _cut(line: str) -> str:
    if len(line) <= LINE_CAP:
        return line
    head = line[:LINE_CAP]
    # Trim until stable: stacked partials ("<U+<U+0") must not leave one behind. A literal
    # "<" ending the prefix is trimmed too, on purpose: it could start a marker.
    while True:
        trimmed = re.sub(_PARTIAL_MARKER, "", head)
        if trimmed == head:
            return head + CUT_MARKER
        head = trimmed


def clip(text: str, limit: int) -> str:
    """``text`` (already sanitized) cut to at most ``limit`` characters, never inside a marker.

    A cut that would leave the start of a ``<U+XXXX>`` marker at the end drops that start too,
    so the result may be a few characters shorter than ``limit``.
    """
    if len(text) <= limit:
        return text
    head = text[:limit]
    while True:
        trimmed = re.sub(_PARTIAL_MARKER, "", head)
        if trimmed == head:
            return head
        head = trimmed


def sanitize(text: str, *, cut_lines: bool = False) -> str:
    """Replace what must not reach a terminal, a log or a payload; return the safe text.

    Newline and tab stay. Runs of combining marks are cut to ``COMBINING_RUN_CAP`` code points.
    With ``cut_lines`` (hook and log output, never the screen) each line over ``LINE_CAP``
    characters is cut and ends with ``<...>``; the length is counted after replacement.
    """
    if not isinstance(text, str):
        raise TypeError(f"sanitizer needs str, got {type(text).__name__}")
    out = re.sub(_NON_PRINTABLE_ASCII_RUN, lambda m: _replace_run(m.group()), text)
    if not cut_lines:
        return out
    if len(out) <= LINE_CAP:
        return out
    return "\n".join(_cut(line) for line in out.split("\n"))


def mark_run_too_long(text: str) -> bool:
    """True when ``text`` holds a run of more than ``COMBINING_RUN_CAP`` combining marks.

    ``sanitize`` cuts such a run, so shown text would differ from sent text; the validator
    refuses it instead.
    """
    marks = 0
    for ch in text:
        if ch != "\t" and _kind(ch) == 2:
            marks += 1
            if marks > COMBINING_RUN_CAP:
                return True
        else:
            marks = 0
    return False
