"""The reader and sanitizer attack corpus (issue #18, verified fact V-10).

The corpus is a data directory, ``tests/corpus/``. Adding a case is adding one JSON file; no code
changes. The files are hostile data: they are read as bytes or text and written to a temporary
directory or a pseudo-terminal, never executed or interpreted here.

``corpus/files/NAME.json`` describes a file to build and what the reader (and, for some cases,
the validator or the editor's title rules) must answer:

    build    kind ``text`` (``data``), ``hex`` (``hex``), ``repeat`` (``prefix``, ``unit``,
             ``count``, ``suffix``), ``symlink`` (``target`` or ``target_text`` or
             ``target_kind``), ``fifo``, ``socket``, ``directory``, ``device`` (``path``),
             ``missing``, ``under_file``, ``sparse`` (``size``)
    expect   ``{"code", "detail"}`` for a ``Failure``, ``{"accept": true}``, or, for the editor,
             ``{"abort": REASON}``
    reader   ``artifact`` (default: ``read_artifact``), ``artifact_then_validate`` (then
             ``validate_artifact``) or ``editor`` (``read_text`` then ``editor.parse``)
    cap      the size cap given to the reader (default: 4096, 262144 and the editor's cap)
    report   how the run report differs from the truth (see ``REPORTS``); ``file_name`` renames
             the file

``@DRAFT@`` and ``@TOKEN@`` in text stand for the draft id and the run token of the test;
``@SELF@`` in a symlink target is the link's own name.

``corpus/display/NAME.json`` holds ``text``: it is shown on a real pseudo-terminal as it is and
then sanitized. After sanitizing, no escape sequence, control or invisible code point may
reach the terminal.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from ticket_create import editor
from ticket_create.artifact import (
    EDITOR_FILE_CAP,
    Failure,
    JsonFile,
    TextFile,
    read_artifact,
    read_text,
)
from ticket_create.sanitize import replaces, sanitize
from ticket_create.slot import Slots, validate_artifact

from .pty_session import PtySession

CORPUS = Path(__file__).parent / "corpus"
CHILD = str(Path(__file__).parent / "pty_child.py")
DRAFT = "0123456789abcdef0123456789abcdef"
TOKEN = "fedcba9876543210fedcba9876543210"
CANARY = "CANARY"
DEFAULT_CAPS = {"artifact": 4096, "artifact_then_validate": 262144}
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
        assert spec["description"] and spec["expect"], name
    for name, spec in DISPLAY_CASES:
        assert set(spec) == {"description", "text"}, name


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
    expect = spec["expect"]
    if reader == "editor":
        result = _editor_result(path, spec.get("cap", EDITOR_FILE_CAP))
    else:
        cap = spec.get("cap", DEFAULT_CAPS[reader])
        report = run_report(spec.get("report", "match"), file_name, data)
        result = read_artifact(path, report, cap=cap)
        if isinstance(result, JsonFile) and reader == "artifact_then_validate":
            result = validate_artifact(result.value, draft_id=DRAFT, run_token=TOKEN)
    _check(name, result, expect)


def _editor_result(path: Path, cap: int) -> object:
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
        assert result.message, name
        assert CANARY not in result.message, (name, "the message echoes the file")


# --- the display cases ------------------------------------------------------------------------

_ALLOWED_CONTROLS = "\n\t"


def hostile_in(text: str) -> bool:
    return any(replaces(ch) and ch not in _ALLOWED_CONTROLS for ch in text)


def reaches_terminal_raw(text: str) -> bool:
    """True when ``text`` holds an ESC or another C0 or C1 control (newline and tab excepted)."""
    return any(
        (ord(ch) < 0x20 and ch not in _ALLOWED_CONTROLS) or 0x7F <= ord(ch) <= 0x9F for ch in text
    )


def show(pty: Pty, tmp_path: Path, name: str, text: str, label: str) -> PtySession:
    shown = tmp_path / f"{label}-{name}.bin"
    shown.write_bytes(text.encode("utf-8", errors="surrogatepass"))
    session = pty([sys.executable, "-I", CHILD, "emit", str(shown)], rows=24, cols=400)
    assert session.wait_exit() == 0
    return session


@pytest.mark.parametrize(("name", "spec"), DISPLAY_CASES, ids=[n for n, _ in DISPLAY_CASES])
def test_display_case(name: str, spec: dict[str, Any], pty: Pty, tmp_path: Path) -> None:
    raw: str = spec["text"]
    assert sanitize(raw) != raw, "a display case must hold something the sanitizer changes"
    clean = sanitize(raw)

    # Before: the raw text is a real attack, and the terminal shows something other than the text.
    before = show(pty, tmp_path, name, raw, "before")
    before.expect_unhandled = True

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
