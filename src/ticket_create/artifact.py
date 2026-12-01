"""The one reader for every untrusted file (docs/interface.md, "Artifact reader").

It reads the frozen artifact, the template, an idea file, the editor's file and a
``--set NAME=@FILE`` file. Public API (every function returns a result, none raises):

    read_text(path, *, cap)             strict UTF-8 text      -> TextFile | Failure
    decode_text(data, *, what=)         strict UTF-8 of bytes  -> TextFile | Failure
    read_json(path, *, cap)             strict JSON            -> JsonFile | Failure
    read_artifact(path, report, *, cap) frozen draft.json      -> JsonFile | Failure

The slot-contract grammars (key set, patterns, reserved field names, echo checks) belong to the
validator and are applied to ``JsonFile.value``; this module only guarantees that the bytes were a
regular file inside the cap, strict UTF-8 without a byte order mark, strict JSON, and that the
text fields hold no code point the sanitizer would replace.

A ``Failure`` has a ``code`` (``artifact_missing`` or ``artifact_invalid``), a ``detail``
(``frozen_file``, ``json``, ``schema`` or ``field``) and a fixed ``message`` that never echoes the
file's content.

Numbers come back as ``int`` or ``Decimal``. A consumer renders a ``Decimal`` with
``format(d, "f")``, never ``str(d)``: ``0.0000001`` reads as ``Decimal("1E-7")``, whose ``str`` has
an exponent and fails the slot grammar. ``-0`` reads as the integer 0; ``-0.0`` keeps its sign in
the reader; ``slot.canonical_number`` renders either zero without a sign.

Only the final path component is protected by ``O_NOFOLLOW``. Parent directories are trusted, and
the sha256 check binds the frozen content.

The text check covers only string title, body, notes, field names and field values. Shapes,
grammars and the combining-mark run cap belong to ``slot.validate_artifact``.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from .sanitize import replaces

IDEA_FILE_CAP = 1024 * 1024
TEMPLATE_CAP = 256 * 1024
EDITOR_FILE_CAP = 4 * 29257 + 1
MAX_JSON_DEPTH = 8
# Containers plus separators: far above a legal artifact (about 1100), far below a memory risk.
MAX_JSON_NODES = 20_000
MAX_NUMBER_DIGITS = 400
ARTIFACT_NAME = "draft.json"

_CHUNK = 64 * 1024
_BOM = b"\xef\xbb\xbf"
_SURROGATE = "[\ud800-\udfff]"
_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY
_MISSING_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR})


@dataclass(frozen=True)
class Failure:
    code: str
    detail: str
    message: str


@dataclass(frozen=True)
class TextFile:
    text: str
    size: int
    sha256: str


@dataclass(frozen=True)
class JsonFile:
    value: object
    size: int
    sha256: str


class _Reject(Exception):
    """Raised inside the JSON hooks; carries a fixed message."""


def _bad(detail: str, message: str) -> Failure:
    return Failure("artifact_invalid", detail, message)


def _internal(exc: Exception) -> Failure:
    return _bad("frozen_file", f"the reader hit an internal error ({type(exc).__name__})")


def _open_failure(exc: OSError) -> Failure:
    name = errno.errorcode.get(exc.errno or 0, "error")
    if exc.errno in _MISSING_ERRNOS:
        return Failure("artifact_missing", "frozen_file", "the file does not exist")
    return _bad("frozen_file", f"the file cannot be opened safely ({name})")


def _load(path: str | os.PathLike[str], cap: int) -> tuple[bytes, str] | Failure:
    """Open without following links, check the open fd, read at most ``cap`` bytes, decode."""
    if type(cap) is not int or cap < 1:
        return _bad("frozen_file", "the size cap is not a positive integer")
    try:
        fd = os.open(path, _OPEN_FLAGS)
    except OSError as exc:
        return _open_failure(exc)
    except (ValueError, TypeError):
        return _bad("frozen_file", "the path is not valid")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return _bad("frozen_file", "the file is not a regular file")
        if st.st_size > cap:
            return _bad("frozen_file", f"the file is larger than the cap of {cap} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(_CHUNK, cap + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                return _bad("frozen_file", f"the file is larger than the cap of {cap} bytes")
            chunks.append(chunk)
    except OSError as exc:
        return _open_failure(exc)
    finally:
        os.close(fd)
    return _decode(b"".join(chunks))


def _decode(data: bytes, what: str = "the file") -> tuple[bytes, str] | Failure:
    """Strict UTF-8 without a byte order mark; ``what`` names the source in the message."""
    if data.startswith(_BOM):
        return _bad("frozen_file", f"{what} starts with a byte order mark")
    try:
        return data, data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return _bad("frozen_file", f"{what} is not valid UTF-8")


def _scan(text: str) -> str | None:
    """Reject nesting and element counts before the parser can recurse or allocate."""
    depth = 0
    nodes = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "[" or ch == "{":
            depth += 1
            nodes += 1
            if depth > MAX_JSON_DEPTH:
                return f"nesting is deeper than {MAX_JSON_DEPTH}"
        elif ch == "]" or ch == "}":
            depth -= 1
        elif ch == ",":
            nodes += 1
        if nodes > MAX_JSON_NODES:
            return f"more than {MAX_JSON_NODES} elements"
    return None


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _Reject("an object has a duplicate key")
        result[key] = value
    return result


def _constant(_name: str) -> object:
    raise _Reject("NaN and Infinity are not allowed")


def _integer(literal: str) -> int:
    if len(literal.lstrip("-")) > MAX_NUMBER_DIGITS:
        raise _Reject(f"a number has more than {MAX_NUMBER_DIGITS} digits")
    return int(literal)


def _decimal(literal: str) -> Decimal:
    if "e" in literal or "E" in literal:
        raise _Reject("a number has an exponent")
    if sum(c.isdigit() for c in literal) > MAX_NUMBER_DIGITS:
        raise _Reject(f"a number has more than {MAX_NUMBER_DIGITS} digits")
    return Decimal(literal)


def _has_surrogate(value: object) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if re.search(_SURROGATE, item):
                return True
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            for key, child in item.items():
                stack.append(key)
                stack.append(child)
    return False


def _parse(text: str) -> object | Failure:
    problem = _scan(text)
    if problem is not None:
        return _bad("json", problem)
    try:
        value = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_constant=_constant,
            parse_int=_integer,
            parse_float=_decimal,
        )
    except _Reject as exc:
        return _bad("json", str(exc))
    except (ValueError, RecursionError):
        return _bad("json", "the file is not valid JSON")
    if _has_surrogate(value):
        return _bad("json", "a string holds a lone surrogate")
    return value


def _first_replaced(text: str, keep: str) -> str | None:
    for ch in text:
        if ch not in keep and replaces(ch):
            return f"U+{ord(ch):04X}"
    return None


def _check_text_fields(value: object) -> Failure | None:
    """Reject, in title, body, notes and fields, every code point the sanitizer would replace."""
    # Shapes, grammars and combining-mark runs are checked by ``slot.validate_artifact``.
    if not isinstance(value, dict):
        return _bad("schema", "the artifact is not a JSON object")
    for key, keep in (("title", ""), ("body_md", "\n\t"), ("notes", "\n\t")):
        text = value.get(key)
        if isinstance(text, str) and (bad := _first_replaced(text, keep)) is not None:
            return _bad("schema", f"{key} contains a forbidden code point ({bad})")
    fields = value.get("fields")
    if isinstance(fields, dict):
        for name, item in fields.items():
            texts = [name]
            if isinstance(item, str):
                texts.append(item)
            elif isinstance(item, list):
                texts.extend(i for i in item if isinstance(i, str))
            for text in texts:
                if (bad := _first_replaced(text, "")) is not None:
                    return _bad(
                        "field", f"a field name or value contains a forbidden code point ({bad})"
                    )
    return None


def read_text(path: str | os.PathLike[str], *, cap: int) -> TextFile | Failure:
    """Read a regular file of at most ``cap`` bytes as strict UTF-8 text."""
    try:
        loaded = _load(path, cap)
        if isinstance(loaded, Failure):
            return loaded
        data, text = loaded
        return TextFile(text, len(data), hashlib.sha256(data).hexdigest())
    except Exception as exc:
        return _internal(exc)


def decode_text(data: bytes, *, what: str = "the file") -> TextFile | Failure:
    """Bytes the caller read (stdin, within its own cap) under the reader's UTF-8 rules.

    ``what`` is the subject of the failure message (``"stdin"`` for stdin).
    """
    decoded = _decode(data, what)
    if isinstance(decoded, Failure):
        return decoded
    return TextFile(decoded[1], len(data), hashlib.sha256(data).hexdigest())


def read_json(path: str | os.PathLike[str], *, cap: int) -> JsonFile | Failure:
    """Read a regular file of at most ``cap`` bytes as strict JSON (see the module doc)."""
    try:
        return _read_json(path, cap)
    except Exception as exc:
        return _internal(exc)


def _read_json(path: str | os.PathLike[str], cap: int) -> JsonFile | Failure:
    loaded = _load(path, cap)
    if isinstance(loaded, Failure):
        return loaded
    data, text = loaded
    value = _parse(text)
    if isinstance(value, Failure):
        return value
    return JsonFile(value, len(data), hashlib.sha256(data).hexdigest())


def _check_report(path: str | os.PathLike[str], report: object) -> Mapping[str, object] | Failure:
    """The frozen-file checks that need no file access; returns the reported artifact."""
    if not isinstance(report, Mapping):
        return _bad("frozen_file", "the run report is missing")
    if report.get("status") != "done" or not isinstance(report.get("status"), str):
        return _bad("frozen_file", "the report status is not done")
    if report.get("implicit") is not False:
        return _bad("frozen_file", "the report is implicit or does not say so")
    reported = report.get("artifact")
    if not isinstance(reported, Mapping):
        return _bad("frozen_file", "the report names no artifact")
    if reported.get("name") != ARTIFACT_NAME:
        return _bad("frozen_file", f"the reported artifact is not named {ARTIFACT_NAME}")
    if os.path.basename(os.fspath(path)) != ARTIFACT_NAME:
        return _bad("frozen_file", f"the artifact file is not named {ARTIFACT_NAME}")
    size = reported.get("size")
    digest = reported.get("sha256")
    if type(size) is not int or not isinstance(digest, str):
        return _bad("frozen_file", "the reported size or sha256 is malformed")
    return reported


def read_artifact(path: str | os.PathLike[str], report: object, *, cap: int) -> JsonFile | Failure:
    """Read the frozen ``draft.json`` of a run whose ``report`` is agent-spawn's ``run.report``.

    ``report`` needs ``status`` (``done``), ``implicit`` (false) and ``artifact`` with ``name``
    (``draft.json``), ``size`` and ``sha256``; the file read through the fd must match both.
    """
    try:
        reported = _check_report(path, report)
        if isinstance(reported, Failure):
            return reported
        result = _read_json(path, cap)
        if isinstance(result, Failure):
            return result
        if result.size != reported["size"] or result.sha256 != reported["sha256"]:
            return _bad("frozen_file", "the file differs from the size or sha256 in the report")
        failure = _check_text_fields(result.value)
        return failure if failure is not None else result
    except Exception as exc:
        return _internal(exc)
