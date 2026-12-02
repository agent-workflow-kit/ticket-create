"""The reader and sanitizer attack corpus (issue #18, verified fact V-10).

The corpus is a data directory, ``tests/corpus/``. Adding a case is adding one JSON file; no code
changes. The files are hostile data: they are read as bytes or text and written to a temporary
directory or a pseudo-terminal, never executed or interpreted here.

``corpus/files/NAME.json`` describes a file to build and what the reader (and, for some cases,
the validator or the editor's title rules) must answer:

    build    kind ``text`` (``data``; an optional ``mode`` sets the file mode, and a case with a
             mode the process can read anyway is skipped), ``hex`` (``hex``), ``repeat``
             (``prefix``, ``unit``, ``count``, ``suffix``), ``symlink`` (``target`` or
             ``target_text`` or ``target_kind`` ``fifo`` or ``directory``), ``symlink_parent``
             (``data``; the file sits behind a symlinked directory), ``hardlink`` (``data``),
             ``fifo``, ``socket``, ``directory``, ``device`` (``path``; an optional ``requires``
             path skips the case when it does not exist), ``missing``, ``under_file``,
             ``sparse`` (``size``); ``trailing_slash`` appends ``/`` to the path
    expect   ``{"code", "detail"}`` for a ``Failure`` (an optional ``message_contains`` pins
             the fixed failure message, so a wrong reason fails), ``{"accept": true}``, or, for
             the editor, ``{"abort": REASON}``
    reader   ``artifact`` (default: ``read_artifact``), ``artifact_then_validate`` (then
             ``validate_artifact``), ``validate_only`` (``validate_artifact`` on the parsed
             ``data``, no reader) or ``editor`` (``read_text`` then ``editor.parse``)
    cap      the size cap given to the reader (default: 4096, 262144 and the editor's cap)
    report   how the run report differs from the truth (see ``REPORTS``); ``file_name`` renames
             the file

``@DRAFT@`` and ``@TOKEN@`` in text stand for the draft id and the run token of the test;
``@SELF@`` in a symlink target is the link's own name.

``corpus/display/NAME.json`` holds ``text``: it is shown on a real pseudo-terminal as it is and
then sanitized. After sanitizing, no escape sequence, control or invisible code point may
reach the terminal. ``visual_only: true`` says the emulator cannot show any effect of the raw
text (spoofing by invisible or reordering code points, a bell); the test checks the claim in
both directions, so a case cannot be silently weak.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import stat
import sys
import unicodedata
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ticket_create import artifact, editor
from ticket_create.artifact import (
    EDITOR_FILE_CAP,
    Failure,
    JsonFile,
    TextFile,
    read_artifact,
    read_text,
)
from ticket_create.sanitize import CUT_MARKER, LINE_CAP, sanitize
from ticket_create.slot import Slots, validate_artifact

from .pty_session import PtySession

CORPUS = Path(__file__).parent / "corpus"
CHILD = str(Path(__file__).parent / "pty_child.py")
DRAFT = "0123456789abcdef0123456789abcdef"
TOKEN = "fedcba9876543210fedcba9876543210"
CANARY = "CANARY"
DEFAULT_CAPS = {"artifact": 4096, "artifact_then_validate": 262144, "validate_only": 262144}
MIN_FILE_CASES = 29
MIN_DISPLAY_CASES = 28
Pty = Callable[..., PtySession]


def load(kind: str) -> list[tuple[str, dict[str, Any]]]:
    folder = CORPUS / kind
    return [(p.stem, json.loads(p.read_text())) for p in sorted(folder.glob("*.json"))]


FILE_CASES = load("files")
DISPLAY_CASES = load("display")


# --- building the hostile files ---------------------------------------------------------------


def substitute(text: str, name: str) -> str:
    return text.replace("@DRAFT@", DRAFT).replace("@TOKEN@", TOKEN).replace("@SELF@", name)


def build(spec: Mapping[str, Any], folder: Path, name: str) -> tuple[Path, bytes | None]:
    """Create the case's file under ``folder``; return its path and its bytes when it has any."""
    kind = spec["kind"]
    path = folder / name
    data: bytes | None = None
    if kind == "text":
        data = substitute(spec["data"], name).encode()
    elif kind == "hex":
        data = bytes.fromhex(substitute(spec["hex"], name))
    elif kind == "repeat":
        data = (spec["prefix"] + spec["unit"] * spec["count"] + spec["suffix"]).encode()
    if data is not None:
        path.write_bytes(data)
        if "mode" in spec:
            path.chmod(spec["mode"])
    elif kind == "symlink_parent":
        data = substitute(spec["data"], name).encode()
        (folder / "real").mkdir()
        (folder / "real" / name).write_bytes(data)
        os.symlink(folder / "real", folder / "linked")
        path = folder / "linked" / name
    elif kind == "hardlink":
        data = substitute(spec["data"], name).encode()
        (folder / "original").write_bytes(data)
        os.link(folder / "original", path)
    elif kind == "symlink":
        data = _build_link(spec, folder, path)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "socket":
        _build_socket(folder, name)
    elif kind == "directory":
        path.mkdir()
    elif kind == "device":
        path = Path(spec["path"])
        if "requires" in spec and not Path(spec["requires"]).exists():
            pytest.skip(f"{spec['requires']} does not exist here")
    elif kind == "missing":
        pass
    elif kind == "under_file":
        (folder / "plain").write_bytes(b"x")
        path = folder / "plain" / name
    elif kind == "sparse":
        with open(path, "wb") as handle:
            handle.truncate(spec["size"])
    else:
        raise AssertionError(f"unknown build kind {kind!r}")
    return path, data


def _build_link(spec: Mapping[str, Any], folder: Path, path: Path) -> bytes | None:
    data = None
    if "target_text" in spec:
        data = substitute(spec["target_text"], path.name).encode()
        (folder / "target").write_bytes(data)
        target = str(folder / "target")
    elif spec.get("target_kind") == "fifo":
        os.mkfifo(folder / "target")
        target = str(folder / "target")
    elif spec.get("target_kind") == "directory":
        (folder / "target").mkdir()
        target = str(folder / "target")
    else:
        target = substitute(spec["target"], path.name)
    os.symlink(target, path)
    return data


def _build_socket(folder: Path, name: str) -> None:
    previous = os.getcwd()
    os.chdir(folder)  # a short relative name keeps the path under the socket length limit
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(name)
    finally:
        os.chdir(previous)


def run_report(mode: str, name: str, data: bytes | None) -> object:
    size = len(data or b"")
    digest = hashlib.sha256(data or b"").hexdigest()
    report: dict[str, Any] = {
        "status": "done",
        "implicit": False,
        "artifact": {"name": "draft.json", "size": size, "sha256": digest},
    }
    if mode == "match":
        return report
    if mode == "none":
        return None
    if mode == "sha_mismatch":
        report["artifact"]["sha256"] = "f" * 64
    elif mode == "size_mismatch":
        report["artifact"]["size"] = size + 1
    elif mode == "implicit":
        report["implicit"] = True
    elif mode == "status_failed":
        report["status"] = "failed"
    elif mode == "size_true":
        report["artifact"]["size"] = True
    elif mode == "size_float":
        report["artifact"]["size"] = float(size)
    elif mode == "sha_upper":
        report["artifact"]["sha256"] = digest.upper()
    elif mode == "wrong_name":
        report["artifact"]["name"] = "other.json"
    elif mode == "no_artifact":
        del report["artifact"]
    else:
        raise AssertionError(f"unknown report mode {mode!r}")
    return report


# --- the file and structure cases -------------------------------------------------------------


def test_the_corpus_is_big_enough_and_every_case_is_named_alike() -> None:
    """V-10: at least the 29 file and structure cases and the 28 display cases."""
    assert len(FILE_CASES) >= MIN_FILE_CASES
    assert len(DISPLAY_CASES) >= MIN_DISPLAY_CASES
    for name, spec in FILE_CASES:
        assert set(spec) <= {
            "description",
            "build",
            "expect",
            "reader",
            "cap",
            "report",
            "file_name",
            "note",
        }, name
        assert set(spec["expect"]) <= {"code", "detail", "accept", "abort", "message_contains"}, (
            name
        )
        assert spec["description"] and spec["expect"], name
    for name, spec in DISPLAY_CASES:
        assert set(spec) <= {"description", "text", "visual_only"}, name
        assert {"description", "text"} <= set(spec), name


def test_the_corpus_has_the_named_kinds_of_file() -> None:
    kinds = {spec["build"]["kind"] for _, spec in FILE_CASES}
    assert {"symlink", "fifo", "socket", "directory", "device", "missing", "sparse"} <= kinds
    paths = {spec["build"].get("path") for _, spec in FILE_CASES}
    assert "/dev/zero" in paths


@pytest.mark.parametrize(("name", "spec"), FILE_CASES, ids=[n for n, _ in FILE_CASES])
def test_file_case(name: str, spec: dict[str, Any], tmp_path: Path) -> None:
    reader = spec.get("reader", "artifact")
    file_name = spec.get("file_name", "draft.json" if reader != "editor" else "edit.txt")
    path, data = build(spec["build"], tmp_path, file_name)
    if spec["build"].get("mode") == 0 and os.access(path, os.R_OK):
        pytest.skip("this process reads a mode 000 file anyway")
    target: str | Path = str(path) + "/" if spec["build"].get("trailing_slash") else path
    expect = spec["expect"]
    if reader == "editor":
        result = _editor_result(target, spec.get("cap", EDITOR_FILE_CAP))
    elif reader == "validate_only":
        assert data is not None
        result = validate_artifact(json.loads(data), draft_id=DRAFT, run_token=TOKEN)
    else:
        cap = spec.get("cap", DEFAULT_CAPS[reader])
        report = run_report(spec.get("report", "match"), file_name, data)
        result = read_artifact(target, report, cap=cap)
        if isinstance(result, JsonFile) and reader == "artifact_then_validate":
            result = validate_artifact(result.value, draft_id=DRAFT, run_token=TOKEN)
    _check(name, result, expect)


def _editor_result(path: str | Path, cap: int) -> object:
    read = read_text(path, cap=cap)
    if isinstance(read, Failure):
        return read
    assert isinstance(read, TextFile)
    return editor.parse(read.text, 255)


def _check(name: str, result: object, expect: Mapping[str, Any]) -> None:
    if expect.get("accept"):
        assert isinstance(result, (JsonFile, Slots, editor.Edited)), (name, result)
    elif "abort" in expect:
        assert isinstance(result, editor.EditorAbort), (name, result)
        assert result.reason == expect["abort"], (name, result)
    else:
        assert isinstance(result, Failure), (name, result)
        assert result.code == expect["code"], (name, result)
        if "detail" in expect:
            assert result.detail == expect["detail"], (name, result)
        if "message_contains" in expect:
            # The message is fixed text and never echoes the file, so it is safe to show.
            assert expect["message_contains"] in result.message, (name, result.message)
        assert result.message, name
        assert CANARY not in result.message, (name, "the message echoes the file")


# --- the independent oracle -------------------------------------------------------------------
# Written from docs/interface.md ("Output sanitizing") and the Unicode general categories alone.
# It never calls ``replaces`` or reads the sanitizer's tables, so a mutant in them cannot hide.

_ALLOWED_CONTROLS = "\n\t"
_ORACLE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_ORACLE_LISTED = frozenset(
    {0x034F, 0x115F, 0x1160, 0x16FE4, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, 0xFFFC, 0xFEFF, 0xAD}
    | set(range(0x180B, 0x1810))
    | set(range(0xFE00, 0xFE10))
    | set(range(0xE0100, 0xE01F0))
    | set(range(0xE0000, 0xE0080))
    | set(range(0x2000, 0x2010))
    | set(range(0x2028, 0x2030))
    | set(range(0x205F, 0x2070))
    | {0x3000}
)
# Assigned in Unicode 15.1 and unassigned in 15.0 (see tests/test_sanitize.py and the module
# docstring of sanitize.py): the sanitizer pins "unassigned" to 15.0, so Python 3.12 and 3.13
# agree. A Python with newer Unicode data fails the sweep on purpose, as the digest test does.
_ORACLE_AFTER_15_0 = (range(0x2FFC, 0x3000), range(0x31EF, 0x31F0), range(0x2EBF0, 0x2EE5E))


def oracle_replaced(cp: int) -> bool:
    """True when the interface says ``chr(cp)`` is replaced (newline and tab count as replaced)."""
    if cp in _ORACLE_LISTED or any(cp in r for r in _ORACLE_AFTER_15_0):
        return True
    category = unicodedata.category(chr(cp))
    return category in _ORACLE_CATEGORIES or (category == "Zs" and cp != 0x20)


def hostile_in(text: str) -> bool:
    return any(oracle_replaced(ord(ch)) and ch not in _ALLOWED_CONTROLS for ch in text)


def marker(cp: int) -> str:
    return f"<U+{cp:04X}>"


def _oracle_shown(cp: int) -> str:
    replaced = oracle_replaced(cp) and chr(cp) not in _ALLOWED_CONTROLS
    return marker(cp) if replaced else chr(cp)


def test_the_oracle_lists_exactly_the_code_points_the_interface_names() -> None:
    """The code points that docs/interface.md names one by one, written out as literals.

    The oracle's listed set may hold only these, the variation selectors the interface names as a
    class, and code points its general categories already replace. A wrong entry fails.
    """
    named = {
        0x034F, 0x115F, 0x1160, 0x16FE4, 0x17B4, 0x17B5,
        0x180B, 0x180C, 0x180D, 0x180E, 0x180F,
        0x2800, 0x3164, 0xFFA0, 0xFFFC,
    }  # fmt: skip
    variation_selectors = set(range(0xFE00, 0xFE10)) | set(range(0xE0100, 0xE01F0))
    assert named <= _ORACLE_LISTED
    assert variation_selectors <= _ORACLE_LISTED
    extra = _ORACLE_LISTED - named - variation_selectors
    not_by_category = {
        cp
        for cp in extra
        if unicodedata.category(chr(cp)) not in _ORACLE_CATEGORIES
        and unicodedata.category(chr(cp)) != "Zs"
    }
    assert not_by_category == set()
    assert not oracle_replaced(0x20)
    assert not oracle_replaced(ord("a"))


@pytest.mark.parametrize("start", range(0, 0x110000, 0x10000), ids=lambda v: f"{v:05X}")
def test_every_code_point_is_replaced_or_kept_as_the_interface_says(start: int) -> None:
    """The sweep (R3, R10): all 0x110000 code points against the independent oracle.

    A replaced code point must become exactly its marker, a kept one must stay (a combining mark
    stays alone: the run cap only cuts past 8). Each code point sits between two spaces so one
    long string checks them all and a failure names code points, never raw text.
    """
    codes = range(start, min(start + 0x10000, 0x110000))
    text = "".join(f" {chr(cp)}" for cp in codes) + " "
    expected = "".join(f" {_oracle_shown(cp)}" for cp in codes) + " "
    if sanitize(text) != expected:
        bad = [f"U+{cp:04X}" for cp in codes if sanitize(chr(cp)) != _oracle_shown(cp)]
        pytest.fail(f"the sanitizer and the oracle disagree on {bad[:20]}")


def test_a_marker_lookalike_is_shown_as_sent() -> None:
    """Shown text equals sent text: a literal ``<U+202E>`` is not rewritten (interface)."""
    assert sanitize("<U+202E>") == "<U+202E>"


# --- the cut and the mark-run cap, with exact expectations -----------------------------------


def _body(result: str) -> str:
    assert result.endswith(CUT_MARKER)
    return result[: -len(CUT_MARKER)]


def _no_partial_marker(body: str) -> bool:
    return "<" not in re.sub(r"<U\+[0-9A-F]{4,6}>", "", body)


@pytest.mark.parametrize("offset", range(185, 205))
@pytest.mark.parametrize("cp", [0x202E, 0x001B, 0x200B, 0xE0001, 0x10FFFE])
def test_the_cut_never_leaves_part_of_a_marker(offset: int, cp: int) -> None:
    text = "x" * offset + chr(cp) + "tail" * 30
    result = sanitize(text, cut_lines=True)
    body = _body(result)
    assert len(result) <= LINE_CAP + len(CUT_MARKER)
    assert _no_partial_marker(body)
    full = "x" * offset + marker(cp) + "tail" * 30
    whole = offset + len(marker(cp)) <= LINE_CAP
    expected = full[:LINE_CAP] if whole else "x" * min(offset, LINE_CAP)
    assert body == expected


def test_a_marker_straddling_the_cut_is_dropped_whole() -> None:
    assert sanitize("x" * 199 + "\u202e", cut_lines=True) == "x" * 199 + CUT_MARKER
    assert sanitize("x" * 199 + "\u202etail", cut_lines=True) == "x" * 199 + CUT_MARKER


def test_a_literal_angle_bracket_at_the_cut_is_dropped_too() -> None:
    assert sanitize("x" * 199 + "<\x1b", cut_lines=True) == "x" * 199 + CUT_MARKER


@pytest.mark.parametrize(
    ("tail", "kept"),
    [("<U+12", 195), ("<..", 198), ("<U+<U+0", 193), ("<U", 198), ("<U+", 197)],
)
def test_a_literal_partial_marker_at_the_cut_is_dropped(tail: str, kept: int) -> None:
    text = "x" * kept + tail + "z" * 40
    assert len(text[:LINE_CAP]) == LINE_CAP
    assert sanitize(text, cut_lines=True) == "x" * kept + CUT_MARKER


def test_a_line_of_200_is_unchanged_and_a_line_of_201_is_cut() -> None:
    assert sanitize("y" * 200, cut_lines=True) == "y" * 200
    assert sanitize("y" * 201, cut_lines=True) == "y" * 200 + CUT_MARKER
    assert sanitize("a" * 200 + "\n" + "b" * 201, cut_lines=True) == (
        "a" * 200 + "\n" + "b" * 200 + CUT_MARKER
    )


def test_a_long_line_after_short_lines_is_cut_alone() -> None:
    text = "one\ntwo\n" + "z" * 250
    assert sanitize(text, cut_lines=True) == "one\ntwo\n" + "z" * 200 + CUT_MARKER


def test_short_lines_with_a_long_total_are_kept() -> None:
    text = "p" * 150 + "\n" + "q" * 150
    assert sanitize(text, cut_lines=True) == text


def test_the_cut_counts_after_replacement() -> None:
    text = "\u200b" * 30  # 30 code points, 240 characters once replaced
    assert sanitize(text, cut_lines=True) == marker(0x200B) * 25 + CUT_MARKER


def test_without_cut_lines_a_long_line_stays() -> None:
    assert sanitize("w" * 500) == "w" * 500


MARK = "\u0301"


def test_a_run_of_nine_marks_keeps_eight() -> None:
    assert sanitize("a" + MARK * 9) == "a" + MARK * 8
    assert sanitize("a" + MARK * 8) == "a" + MARK * 8


def test_the_mark_counter_resets_after_a_replaced_code_point() -> None:
    assert sanitize("a" + MARK * 8 + "\u200b" + MARK * 8) == (
        "a" + MARK * 8 + marker(0x200B) + MARK * 8
    )
    assert sanitize("a" + MARK * 9 + "\u200b" + MARK * 9) == (
        "a" + MARK * 8 + marker(0x200B) + MARK * 8
    )


def test_the_mark_counter_resets_at_a_tab_and_at_printable_text() -> None:
    assert sanitize("a" + MARK * 8 + "\t" + MARK * 8) == "a" + MARK * 8 + "\t" + MARK * 8
    assert sanitize("a" + MARK * 9 + "b" + MARK * 9) == "a" + MARK * 8 + "b" + MARK * 8


# --- the streaming read of a file whose size lies ---------------------------------------------


def _os_with_fstat(fstat: Callable[[int], os.stat_result]) -> SimpleNamespace:
    """A stand-in for ``artifact.os`` that overrides only ``fstat`` (nothing else is patched)."""
    return SimpleNamespace(open=os.open, read=os.read, close=os.close, fstat=fstat)


def test_a_file_whose_size_says_small_is_cut_off_while_streaming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2: ``st_size`` is small, the file is over the cap: the read loop must still refuse it."""
    path = tmp_path / "draft.json"
    path.write_bytes(b"{" + b" " * 20 + b"}")
    real = os.fstat

    def lying(fd: int) -> os.stat_result:
        st = real(fd)
        fields = list(st)
        fields[stat.ST_SIZE] = 1
        return os.stat_result(fields)

    monkeypatch.setattr(artifact, "os", _os_with_fstat(lying))
    result = read_text(path, cap=8)
    assert isinstance(result, Failure)
    assert (result.code, result.detail) == ("artifact_invalid", "frozen_file")
    assert "larger than the cap" in result.message


def test_a_file_exactly_at_the_cap_is_read_while_streaming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "draft.json"
    path.write_bytes(b"12345678")
    real = os.fstat

    def lying(fd: int) -> os.stat_result:
        fields = list(real(fd))
        fields[stat.ST_SIZE] = 1
        return os.stat_result(fields)

    monkeypatch.setattr(artifact, "os", _os_with_fstat(lying))
    assert isinstance(read_text(path, cap=8), TextFile)


# --- the display cases ------------------------------------------------------------------------


def reaches_terminal_raw(text: str) -> bool:
    """True when ``text`` holds an ESC or another C0 or C1 control (newline and tab excepted)."""
    return any(
        (ord(ch) < 0x20 and ch not in _ALLOWED_CONTROLS) or 0x7F <= ord(ch) <= 0x9F for ch in text
    )


def inert(text: str) -> str:
    """``text`` with every C0 and C1 control (newline and tab excepted) left out."""
    return "".join(
        ch
        for ch in text
        if not ((ord(ch) < 0x20 and ch not in _ALLOWED_CONTROLS) or 0x7F <= ord(ch) <= 0x9F)
    )


def show(pty: Pty, tmp_path: Path, name: str, text: str, label: str) -> PtySession:
    shown = tmp_path / f"{label}-{name}.bin"
    shown.write_bytes(text.encode("utf-8", errors="surrogatepass"))
    session = pty([sys.executable, "-I", CHILD, "emit", str(shown)], rows=24, cols=400)
    assert session.wait_exit() == 0
    return session


def effect(session: PtySession) -> tuple[str, tuple[int, int], tuple[str, ...]]:
    emulator = session.emulator
    return session.screen, emulator.cursor, tuple(emulator.unhandled)


@pytest.mark.parametrize(("name", "spec"), DISPLAY_CASES, ids=[n for n, _ in DISPLAY_CASES])
def test_display_case(name: str, spec: dict[str, Any], pty: Pty, tmp_path: Path) -> None:
    raw: str = spec["text"]
    assert sanitize(raw) != raw, "a display case must hold something the sanitizer changes"
    clean = sanitize(raw)

    # Before: the raw text is a real attack. A case with a control must do something on the
    # screen, in the cursor or in the sequences the emulator cannot model, that the same text
    # without its controls does not; a case without one is marked ``visual_only`` and the
    # emulator must then show no difference (the marker is checked in both directions).
    before = show(pty, tmp_path, name, raw, "before")
    before.expect_unhandled = True
    baseline = show(pty, tmp_path, name, inert(raw), "inert")
    baseline.expect_unhandled = True
    does_something = effect(before) != effect(baseline)
    if spec.get("visual_only"):
        assert not does_something, "a visual_only case must show no effect in the emulator"
    else:
        assert reaches_terminal_raw(raw), "a case without controls must say visual_only"
        assert does_something, "the raw text does nothing the emulator can see: mark visual_only"

    # After: no escape sequence, control or invisible code point is left to reach the terminal.
    assert not reaches_terminal_raw(clean)
    assert not hostile_in(clean)
    assert sanitize(clean) == clean
    assert not hostile_in(sanitize(raw, cut_lines=True))
    after = show(pty, tmp_path, name, clean, "after")
    assert after.emulator.unhandled == []
    assert "END-OF-CASE" in after.screen
    if clean.isascii() and "\t" not in clean:
        expected = [*clean.split("\n"), "END-OF-CASE"]
        rows = [line.rstrip() for line in after.lines]
        assert rows[: len(expected)] == [line.rstrip() for line in expected]
        assert not any(rows[len(expected) :])
    if reaches_terminal_raw(raw):
        assert before.screen != after.screen
