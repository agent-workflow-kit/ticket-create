"""The strict reader: file kinds, caps, strict UTF-8, strict JSON, text rules, frozen checks.

Every test builds its files under ``tmp_path``. A signal alarm bounds each test, so a reader
bug that blocks on a FIFO or a device fails the test instead of hanging the suite. The alarm
raises ``AlarmTimeout``, a ``BaseException`` the reader's ``except Exception`` cannot swallow
(a ``TimeoutError`` is an ``OSError``, which the reader turns into a ``Failure``).
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import time
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest

from ticket_create import artifact
from ticket_create.artifact import (
    EDITOR_FILE_CAP,
    IDEA_FILE_CAP,
    MAX_JSON_DEPTH,
    TEMPLATE_CAP,
    Failure,
    JsonFile,
    TextFile,
    read_artifact,
    read_json,
    read_text,
)

CAP = 4096


class AlarmTimeout(BaseException):
    """Raised by the test alarm; not an ``Exception``, so the reader cannot swallow it."""


ALARM_SECONDS = 20


@pytest.fixture(autouse=True)
def _bounded() -> Iterator[None]:
    def on_alarm(signum: int, frame: object) -> None:
        raise AlarmTimeout("reader blocked")

    old = signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, ALARM_SECONDS)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def put(tmp_path: Path, data: bytes | str, name: str = "f") -> Path:
    path = tmp_path / name
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return path


def fail(result: object) -> Failure:
    assert isinstance(result, Failure), result
    return result


def ok_json(result: object) -> object:
    assert isinstance(result, JsonFile), result
    return result.value


# --- caps are the interface's numbers ---------------------------------------------------------


def test_cap_constants() -> None:
    assert IDEA_FILE_CAP == 1024 * 1024
    assert TEMPLATE_CAP == 256 * 1024
    assert EDITOR_FILE_CAP == 4 * 29257 + 1
    assert MAX_JSON_DEPTH == 8


def test_the_alarm_is_not_swallowed_by_the_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blocked read must fail the test: the reader's blanket handler must not catch the alarm."""
    path = put(tmp_path, "x")

    def slow_open(*_a: object, **_k: object) -> int:
        time.sleep(5)
        return -1

    monkeypatch.setattr(artifact.os, "open", slow_open)
    signal.setitimer(signal.ITIMER_REAL, 0.2)
    with pytest.raises(AlarmTimeout):
        read_text(path, cap=CAP)


# --- file kinds -------------------------------------------------------------------------------


def test_regular_file_is_read(tmp_path: Path) -> None:
    result = read_text(put(tmp_path, "hello é\n"), cap=CAP)
    assert isinstance(result, TextFile)
    assert result.text == "hello é\n"
    assert result.size == len("hello é\n".encode())
    assert result.sha256 == hashlib.sha256("hello é\n".encode()).hexdigest()


def test_string_and_path_arguments_both_work(tmp_path: Path) -> None:
    path = put(tmp_path, "x")
    assert isinstance(read_text(str(path), cap=CAP), TextFile)


def test_missing_file_is_artifact_missing(tmp_path: Path) -> None:
    f = fail(read_text(tmp_path / "nope", cap=CAP))
    assert f.code == "artifact_missing"


def test_symlink_to_file_is_refused(tmp_path: Path) -> None:
    target = put(tmp_path, "secret", "target")
    link = tmp_path / "link"
    link.symlink_to(target)
    f = fail(read_text(link, cap=CAP))
    assert (f.code, f.detail) == ("artifact_invalid", "frozen_file")


def test_symlink_to_directory_is_refused(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "d")
    assert fail(read_text(link, cap=CAP)).detail == "frozen_file"


def test_dangling_symlink_is_refused_not_missing(tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "gone")
    assert fail(read_text(link, cap=CAP)).code == "artifact_invalid"


def test_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    f = fail(read_text(fifo, cap=CAP))
    assert (f.code, f.detail) == ("artifact_invalid", "frozen_file")


def test_fifo_with_a_writer_is_refused(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    keep = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(writer, b"data")
        assert fail(read_text(fifo, cap=CAP)).detail == "frozen_file"
    finally:
        os.close(writer)
        os.close(keep)


@pytest.mark.skipif(not os.path.exists("/dev/zero"), reason="no /dev/zero")
def test_dev_zero_is_refused(tmp_path: Path) -> None:
    assert fail(read_text("/dev/zero", cap=CAP)).detail == "frozen_file"


@pytest.mark.skipif(not os.path.exists("/dev/null"), reason="no /dev/null")
def test_dev_null_is_refused() -> None:
    assert fail(read_text("/dev/null", cap=CAP)).detail == "frozen_file"


def test_directory_is_refused(tmp_path: Path) -> None:
    assert fail(read_text(tmp_path, cap=CAP)).detail == "frozen_file"


def test_socket_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # a short relative name keeps the path under the socket limit
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.bind("sock")
        assert fail(read_text(tmp_path / "sock", cap=CAP)).code == "artifact_invalid"


@pytest.mark.parametrize("path", ["a\x00b", "/tmp/secret\x00name", None, 5])
def test_an_invalid_path_is_a_frozen_file_failure_that_does_not_echo_it(path: object) -> None:
    f = fail(read_text(path, cap=CAP))  # type: ignore[arg-type]
    assert (f.code, f.detail) == ("artifact_invalid", "frozen_file")
    assert f.message == "the path is not valid"


def test_unreadable_file_is_a_failure(tmp_path: Path) -> None:
    path = put(tmp_path, "x")
    path.chmod(0)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("permissions are not enforced for this user")
        assert isinstance(read_text(path, cap=CAP), Failure)
    finally:
        path.chmod(0o600)


# --- size cap ---------------------------------------------------------------------------------


def test_file_at_the_cap_is_read(tmp_path: Path) -> None:
    assert isinstance(read_text(put(tmp_path, b"a" * CAP), cap=CAP), TextFile)


def test_file_over_the_cap_is_refused_before_any_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = put(tmp_path, b"a" * (CAP + 1))
    reads: list[int] = []
    real_read = os.read

    def spy(fd: int, n: int) -> bytes:
        reads.append(n)
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", spy)
    f = fail(read_text(path, cap=CAP))
    assert (f.code, f.detail) == ("artifact_invalid", "frozen_file")
    assert reads == []


def test_a_file_that_outgrows_its_reported_size_is_cut_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """st_size is never trusted: the read itself is capped."""
    path = put(tmp_path, b"a" * (CAP * 4))
    real_fstat = os.fstat

    def lying_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        return os.stat_result((st.st_mode, *st[1:6], 10, *st[7:]))

    monkeypatch.setattr(os, "fstat", lying_fstat)
    f = fail(read_text(path, cap=CAP))
    assert f.detail == "frozen_file"


def test_read_never_asks_for_more_than_the_cap_plus_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = put(tmp_path, b"a" * CAP)
    asked: list[int] = []
    real_read = os.read

    def spy(fd: int, n: int) -> bytes:
        asked.append(n)
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", spy)
    read_text(path, cap=CAP)
    assert asked and max(asked) <= CAP + 1


def test_empty_file_is_empty_text(tmp_path: Path) -> None:
    result = read_text(put(tmp_path, b""), cap=CAP)
    assert isinstance(result, TextFile) and result.text == ""


def test_a_cap_below_one_is_a_failure(tmp_path: Path) -> None:
    assert isinstance(read_text(put(tmp_path, b"x"), cap=0), Failure)


def test_set_file_over_the_artifact_cap_is_refused(tmp_path: Path) -> None:
    path = put(tmp_path, b"v" * 4097)
    assert fail(read_text(path, cap=4096)).detail == "frozen_file"


# --- strict UTF-8 -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        b"\xff",
        b"abc\xfe",
        b"\xc0\xaf",  # overlong slash
        b"\xed\xa0\x80",  # an encoded lone surrogate
        b"\xe2\x82",  # truncated multibyte
        b"\xf4\x90\x80\x80",  # beyond U+10FFFF
    ],
)
def test_bad_utf8_is_refused(tmp_path: Path, data: bytes) -> None:
    f = fail(read_text(put(tmp_path, data), cap=CAP))
    assert (f.code, f.detail) == ("artifact_invalid", "frozen_file")


def test_bom_is_refused(tmp_path: Path) -> None:
    f = fail(read_text(put(tmp_path, b"\xef\xbb\xbfhello"), cap=CAP))
    assert (f.code, f.detail) == ("artifact_invalid", "frozen_file")


def test_bom_before_json_is_refused(tmp_path: Path) -> None:
    f = fail(read_json(put(tmp_path, b"\xef\xbb\xbf{}"), cap=CAP))
    assert f.code == "artifact_invalid"


def test_a_feff_inside_the_text_is_kept_by_the_text_reader(tmp_path: Path) -> None:
    result = read_text(put(tmp_path, "a﻿b"), cap=CAP)
    assert isinstance(result, TextFile) and result.text == "a﻿b"


def test_crlf_is_kept_by_the_text_reader(tmp_path: Path) -> None:
    result = read_text(put(tmp_path, b"a\r\nb"), cap=CAP)
    assert isinstance(result, TextFile) and result.text == "a\r\nb"


# --- strict JSON ------------------------------------------------------------------------------


def j(tmp_path: Path, text: str | bytes) -> Failure | JsonFile:
    return read_json(put(tmp_path, text), cap=1 << 20)


def json_fail(tmp_path: Path, text: str | bytes) -> Failure:
    f = fail(j(tmp_path, text))
    assert (f.code, f.detail) == ("artifact_invalid", "json"), f
    return f


def test_plain_object_parses(tmp_path: Path) -> None:
    assert ok_json(j(tmp_path, '{"a": [1, "x", null, true]}')) == {"a": [1, "x", None, True]}


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1, "a": 2}',
        '{"a": {"b": 1, "b": 1}}',
        '{"a": [{"x": 1, "x": 2}]}',
        '{"a": 1, "\\u0061": 2}',  # the same key spelled with an escape
    ],
)
def test_duplicate_keys_are_refused(tmp_path: Path, text: str) -> None:
    json_fail(tmp_path, text)


def test_keys_that_differ_in_case_are_not_duplicates(tmp_path: Path) -> None:
    assert ok_json(j(tmp_path, '{"a": 1, "A": 2}')) == {"a": 1, "A": 2}


@pytest.mark.parametrize("text", ["NaN", "Infinity", "-Infinity", '{"a": NaN}', "[Infinity]"])
def test_non_finite_constants_are_refused(tmp_path: Path, text: str) -> None:
    json_fail(tmp_path, text)


def test_depth_eight_is_accepted(tmp_path: Path) -> None:
    text = "[" * 8 + "]" * 8
    assert ok_json(j(tmp_path, text)) == [[[[[[[[]]]]]]]]


def test_depth_nine_is_refused(tmp_path: Path) -> None:
    json_fail(tmp_path, "[" * 9 + "]" * 9)


def test_depth_nine_in_an_object_is_refused(tmp_path: Path) -> None:
    text = '{"a":' * 9 + "1" + "}" * 9
    json_fail(tmp_path, text)


def test_brackets_inside_strings_do_not_count_toward_depth(tmp_path: Path) -> None:
    assert ok_json(j(tmp_path, '["' + "[" * 50 + '", "\\"[[[[[["]')) == ["[" * 50, '"[[[[[[']


def test_very_deep_nesting_is_refused_without_a_recursion_error(tmp_path: Path) -> None:
    json_fail(tmp_path, "[" * 200_000)


def test_element_count_is_capped(tmp_path: Path) -> None:
    n = artifact.MAX_JSON_NODES + 1
    f = json_fail(tmp_path, "[" + ",".join(["0"] * n) + "]")
    assert "element" in f.message


def test_element_count_at_the_cap_is_accepted(tmp_path: Path) -> None:
    n = artifact.MAX_JSON_NODES - 1
    value = ok_json(j(tmp_path, "[" + ",".join(["0"] * n) + "]"))
    assert isinstance(value, list) and len(value) == n


def test_element_count_exactly_at_the_cap_is_accepted_and_one_more_is_refused(
    tmp_path: Path,
) -> None:
    # One container plus (n - 1) commas count n nodes.
    n = artifact.MAX_JSON_NODES
    value = ok_json(j(tmp_path, "[" + ",".join(["0"] * n) + "]"))
    assert isinstance(value, list) and len(value) == n
    json_fail(tmp_path, "[" + ",".join(["0"] * (n + 1)) + "]")


def test_containers_count_toward_the_element_cap(tmp_path: Path) -> None:
    n = artifact.MAX_JSON_NODES
    # "[" + n - 1 one-element "[]" children: 1 + (n - 1) containers + (n - 2) commas = 2n - 2.
    half = n // 2 + 1
    text = "[" + ",".join(["[]"] * half) + "]"  # 1 + half containers + (half - 1) commas
    assert 1 + half + (half - 1) > n
    json_fail(tmp_path, text)


def test_lone_surrogate_escape_is_refused(tmp_path: Path) -> None:
    json_fail(tmp_path, '{"a": "\\ud800"}')


def test_lone_low_surrogate_escape_in_a_key_is_refused(tmp_path: Path) -> None:
    json_fail(tmp_path, '{"\\udc00": 1}')


def test_surrogate_pair_escape_is_one_valid_code_point(tmp_path: Path) -> None:
    assert ok_json(j(tmp_path, '"\\ud83d\\ude00"')) == "\U0001f600"


@pytest.mark.parametrize(
    "text", ["", " ", "{", '{"a": }', "[1,]", "{'a': 1}", "{} {}", "{}x", "nul"]
)
def test_malformed_json_is_refused(tmp_path: Path, text: str) -> None:
    json_fail(tmp_path, text)


def test_raw_control_character_in_a_string_is_refused(tmp_path: Path) -> None:
    json_fail(tmp_path, b'{"a": "x\x01y"}')


@pytest.mark.parametrize("literal", ["1e3", "1E3", "1.5e3", "2e-2", "1e400", "-1E+2"])
def test_exponent_numbers_are_refused(tmp_path: Path, literal: str) -> None:
    json_fail(tmp_path, f'{{"n": {literal}}}')


def test_numbers_keep_their_decimal_form(tmp_path: Path) -> None:
    value = ok_json(j(tmp_path, '{"i": 12, "n": -3, "d": 1.50, "z": 0.0}'))
    assert value == {"i": 12, "n": -3, "d": Decimal("1.50"), "z": Decimal("0.0")}
    assert isinstance(value, dict)
    assert str(value["d"]) == "1.50"
    assert type(value["i"]) is int


def test_a_small_decimal_renders_with_format_f_not_str(tmp_path: Path) -> None:
    value = ok_json(j(tmp_path, "0.0000001"))
    assert value == Decimal("0.0000001")
    assert isinstance(value, Decimal)
    assert format(value, "f") == "0.0000001"


def test_negative_zero_integer_reads_as_zero(tmp_path: Path) -> None:
    value = ok_json(j(tmp_path, "-0"))
    assert value == 0 and type(value) is int


def test_negative_zero_decimal_keeps_its_sign(tmp_path: Path) -> None:
    value = ok_json(j(tmp_path, "-0.0"))
    assert isinstance(value, Decimal) and value == Decimal("-0.0") and value.is_signed()


def test_booleans_are_not_numbers(tmp_path: Path) -> None:
    value = ok_json(j(tmp_path, '{"b": true}'))
    assert isinstance(value, dict) and value["b"] is True


def test_400_digits_are_accepted_and_401_are_refused(tmp_path: Path) -> None:
    assert isinstance(ok_json(j(tmp_path, "9" * 400)), int)
    json_fail(tmp_path, "9" * 401)
    assert isinstance(ok_json(j(tmp_path, "1." + "9" * 399)), Decimal)  # 400 digits
    json_fail(tmp_path, "1." + "9" * 400)  # 401 digits
    json_fail(tmp_path, "-" + "9" * 401)


def test_huge_integer_does_not_reach_the_interpreter_digit_limit(tmp_path: Path) -> None:
    f = json_fail(tmp_path, "9" * 5000)
    assert "digit" in f.message


def test_large_but_legal_file_parses_quickly(tmp_path: Path) -> None:
    text = json.dumps({"k": "x" * 500_000})
    assert isinstance(j(tmp_path, text), JsonFile)


def test_json_reader_reports_size_and_hash(tmp_path: Path) -> None:
    data = b'{"a": 1}'
    result = j(tmp_path, data)
    assert isinstance(result, JsonFile)
    assert (result.size, result.sha256) == (len(data), hashlib.sha256(data).hexdigest())


def test_json_file_over_cap_is_refused(tmp_path: Path) -> None:
    path = put(tmp_path, b'["' + b"a" * CAP + b'"]')
    assert fail(read_json(path, cap=CAP)).detail == "frozen_file"


def test_json_failure_messages_do_not_echo_file_content(tmp_path: Path) -> None:
    f = json_fail(
        tmp_path, '{"\x1b[31mevil-key": 1, "\x1b[31mevil-key": 2}'.replace("\x1b", "\\u001b")
    )
    assert "evil" not in f.message and "evil" not in f.detail


# --- never raises -----------------------------------------------------------------------------


def test_any_exception_becomes_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = put(tmp_path, "x")

    def boom(*_a: object, **_k: object) -> int:
        raise RuntimeError("secret internals")

    monkeypatch.setattr(os, "open", boom)
    f = fail(read_text(path, cap=CAP))
    assert (f.code, f.detail) == ("artifact_invalid", "frozen_file")
    assert "secret" not in f.message


def test_an_exception_in_the_parser_becomes_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> object:
        raise MemoryError

    monkeypatch.setattr(json, "loads", boom)
    assert isinstance(j(tmp_path, "{}"), Failure)


def test_a_non_path_argument_is_a_failure() -> None:
    assert isinstance(read_text(None, cap=CAP), Failure)  # type: ignore[arg-type]


# --- code points the sanitizer would replace (artifact fields) --------------------------------

HASH = "a" * 64
DOC = '{"schema_version": 1, "title": "T", "body_md": "b"}'


def frozen(
    tmp_path: Path, doc: object, *, name: str = "draft.json"
) -> tuple[Path, dict[str, object]]:
    text = doc if isinstance(doc, str) else json.dumps(doc)
    data = text.encode()
    path = tmp_path / name
    path.write_bytes(data)
    report: dict[str, object] = {
        "status": "done",
        "implicit": False,
        "artifact": {
            "name": name,
            "path": str(path),
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        },
    }
    return path, report


def art(tmp_path: Path, doc: object) -> Failure | JsonFile:
    path, report = frozen(tmp_path, doc)
    return read_artifact(path, report, cap=1 << 20)


def art_fail(tmp_path: Path, doc: object) -> Failure:
    f = fail(art(tmp_path, doc))
    assert f.code == "artifact_invalid", f
    return f


def base(**over: object) -> dict[str, object]:
    doc: dict[str, object] = {"schema_version": 1, "title": "T", "body_md": "b"}
    doc.update(over)
    return doc


def test_artifact_happy_path(tmp_path: Path) -> None:
    value = ok_json(art(tmp_path, base(notes="n\n\tm", fields={"Team": "x", "N": 1.5, "L": ["a"]})))
    assert isinstance(value, dict) and value["title"] == "T"


@pytest.mark.parametrize(
    "title",
    [
        "a\tb",
        "a\nb",
        "a\rb",
        "a\x00b",
        "a\x1bb",
        "a\x7fb",
        "a​b",
        "a‮b",
        "a b",
        "a﻿b",
        "a b",  # a non-ASCII space
        "a͸b",  # unassigned
        "ab",  # private use
    ],
)
def test_title_rejects_every_replaced_code_point(tmp_path: Path, title: str) -> None:
    f = art_fail(tmp_path, base(title=title))
    assert f.detail == "schema"
    assert "U+" in f.message


def test_title_keeps_unicode_letters_and_symbols(tmp_path: Path) -> None:
    title = "Fix é中文 \U0001f600 café (v2)"
    assert isinstance(art(tmp_path, base(title=title)), JsonFile)


@pytest.mark.parametrize("body", ["a\rb", "a\x00b", "a‮b", "a​b", "a\x1bb"])
def test_body_and_notes_reject_replaced_code_points(tmp_path: Path, body: str) -> None:
    assert art_fail(tmp_path, base(body_md=body)).detail == "schema"
    assert art_fail(tmp_path, base(notes=body)).detail == "schema"


def test_body_and_notes_keep_newline_and_tab(tmp_path: Path) -> None:
    assert isinstance(art(tmp_path, base(body_md="a\n\tb\n", notes="x\ty\nz")), JsonFile)


def test_field_name_with_a_tab_or_control_is_refused(tmp_path: Path) -> None:
    for name in ("a\tb", "a\nb", "a\x00b", "a‮b"):
        assert art_fail(tmp_path, base(fields={name: "v"})).detail == "field"


@pytest.mark.parametrize("value", ["a\nb", "a\tb", "a\rb", "a\x00b", "a‮b"])
def test_field_string_value_rejects_every_replaced_code_point(tmp_path: Path, value: str) -> None:
    assert art_fail(tmp_path, base(fields={"F": value})).detail == "field"


def test_field_array_items_are_checked(tmp_path: Path) -> None:
    assert art_fail(tmp_path, base(fields={"F": ["ok", "a\nb"]})).detail == "field"


def test_pins_current_behavior_a_long_combining_run_is_accepted_pending_16(
    tmp_path: Path,
) -> None:
    """The sanitizer truncates the run rather than replacing a code point; todo(#16) decides."""
    assert isinstance(art(tmp_path, base(title="a" + "́" * 20)), JsonFile)


def test_non_string_title_is_left_to_the_validator(tmp_path: Path) -> None:
    assert isinstance(art(tmp_path, base(title=5)), JsonFile)


def test_non_object_fields_are_left_to_the_validator(tmp_path: Path) -> None:
    assert isinstance(art(tmp_path, base(fields=[1, 2])), JsonFile)


def test_top_level_array_is_refused(tmp_path: Path) -> None:
    assert art_fail(tmp_path, "[]").detail == "schema"


def test_top_level_scalar_is_refused(tmp_path: Path) -> None:
    assert art_fail(tmp_path, '"x"').detail == "schema"


# --- the frozen artifact checks ---------------------------------------------------------------


def test_reported_name_must_be_draft_json(tmp_path: Path) -> None:
    path, report = frozen(tmp_path, base())
    assert isinstance(report["artifact"], dict)
    report["artifact"]["name"] = "other.json"
    f = fail(read_artifact(path, report, cap=CAP))
    assert (f.code, f.detail) == ("artifact_invalid", "frozen_file")


def test_file_name_must_be_draft_json(tmp_path: Path) -> None:
    path, report = frozen(tmp_path, base(), name="evil.json")
    assert isinstance(report["artifact"], dict)
    report["artifact"]["name"] = "draft.json"
    assert fail(read_artifact(path, report, cap=CAP)).detail == "frozen_file"


@pytest.mark.parametrize("status", ["needs-input", "failed", "", None, 1, ["done"]])
def test_report_status_must_be_done(tmp_path: Path, status: object) -> None:
    path, report = frozen(tmp_path, base())
    report["status"] = status
    assert fail(read_artifact(path, report, cap=CAP)).detail == "frozen_file"


@pytest.mark.parametrize("implicit", [True, None, 0, "false", [], 1])
def test_report_must_not_be_implicit(tmp_path: Path, implicit: object) -> None:
    path, report = frozen(tmp_path, base())
    report["implicit"] = implicit
    assert fail(read_artifact(path, report, cap=CAP)).detail == "frozen_file"


def test_missing_implicit_is_refused(tmp_path: Path) -> None:
    path, report = frozen(tmp_path, base())
    del report["implicit"]
    assert fail(read_artifact(path, report, cap=CAP)).detail == "frozen_file"


def test_size_mismatch_is_refused(tmp_path: Path) -> None:
    path, report = frozen(tmp_path, base())
    assert isinstance(report["artifact"], dict)
    report["artifact"]["size"] += 1
    assert fail(read_artifact(path, report, cap=CAP)).detail == "frozen_file"


def test_sha256_mismatch_is_refused(tmp_path: Path) -> None:
    path, report = frozen(tmp_path, base())
    assert isinstance(report["artifact"], dict)
    report["artifact"]["sha256"] = HASH
    assert fail(read_artifact(path, report, cap=CAP)).detail == "frozen_file"


def test_sha256_comparison_is_exact_not_case_folded(tmp_path: Path) -> None:
    path, report = frozen(tmp_path, base())
    assert isinstance(report["artifact"], dict)
    report["artifact"]["sha256"] = report["artifact"]["sha256"].upper()
    assert fail(read_artifact(path, report, cap=CAP)).detail == "frozen_file"


@pytest.mark.parametrize("size", [True, "10", 1.5, None])
def test_size_must_be_an_integer(tmp_path: Path, size: object) -> None:
    path, report = frozen(tmp_path, base())
    assert isinstance(report["artifact"], dict)
    report["artifact"]["size"] = size
    assert fail(read_artifact(path, report, cap=CAP)).detail == "frozen_file"


@pytest.mark.parametrize("bad", [None, [], "x", 5, {"status": "done"}])
def test_malformed_report_is_refused_not_raised(tmp_path: Path, bad: object) -> None:
    path, _ = frozen(tmp_path, base())
    f = fail(read_artifact(path, bad, cap=CAP))  # type: ignore[arg-type]
    assert f.code == "artifact_invalid"


@pytest.mark.parametrize("artifact_value", [None, [], "x", {"name": "draft.json"}])
def test_malformed_report_artifact_is_refused(tmp_path: Path, artifact_value: object) -> None:
    path, report = frozen(tmp_path, base())
    report["artifact"] = artifact_value
    assert fail(read_artifact(path, report, cap=CAP)).code == "artifact_invalid"


def test_frozen_artifact_that_is_a_symlink_is_refused(tmp_path: Path) -> None:
    path, report = frozen(tmp_path, base())
    link_dir = tmp_path / "other"
    link_dir.mkdir()
    link = link_dir / "draft.json"
    link.symlink_to(path)
    assert fail(read_artifact(link, report, cap=CAP)).detail == "frozen_file"


def test_missing_frozen_artifact_is_artifact_missing(tmp_path: Path) -> None:
    path, report = frozen(tmp_path, base())
    path.unlink()
    assert fail(read_artifact(path, report, cap=CAP)).code == "artifact_missing"


def test_frozen_artifact_over_the_cap_is_refused(tmp_path: Path) -> None:
    path, report = frozen(tmp_path, base(body_md="x" * CAP))
    assert fail(read_artifact(path, report, cap=CAP)).detail == "frozen_file"


def test_frozen_artifact_with_duplicate_keys_is_json_invalid(tmp_path: Path) -> None:
    f = art_fail(tmp_path, '{"title": "a", "title": "b"}')
    assert f.detail == "json"


def test_frozen_artifact_with_depth_nine_is_json_invalid(tmp_path: Path) -> None:
    assert art_fail(tmp_path, '{"a":' * 9 + "1" + "}" * 9).detail == "json"


def test_frozen_artifact_with_a_bom_is_invalid(tmp_path: Path) -> None:
    path, report = frozen(tmp_path, base())  # rewritten below with a BOM
    data = b"\xef\xbb\xbf" + json.dumps(base()).encode()
    path.write_bytes(data)
    assert isinstance(report["artifact"], dict)
    report["artifact"]["size"] = len(data)
    report["artifact"]["sha256"] = hashlib.sha256(data).hexdigest()
    assert fail(read_artifact(path, report, cap=CAP)).code == "artifact_invalid"


def test_report_checks_come_before_any_file_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, report = frozen(tmp_path, base())
    report["status"] = "failed"
    opened: list[object] = []
    real_open = os.open

    def spy(*a: object, **k: object) -> int:
        opened.append(a)
        return real_open(*a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", spy)
    fail(read_artifact(path, report, cap=CAP))
    assert opened == []
