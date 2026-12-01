"""The work directory of ``create`` (issue #35; Create order, step 3).

A private directory under ``tmp/`` (mode 0700, random name) with one 0600 ``O_EXCL`` file per
title, body and field value, and the sha256 of each remembered: the write (issue #37) checks them
again before ``ticketctl create --yes`` reads the files.
"""

from __future__ import annotations

import os
import stat
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ticket_create.errors import CliError
from ticket_create.workdir import Workdir, field_text

from .create_support import draft


def make(tmp_path: Path, **kw: Any) -> Workdir:
    root = tmp_path / "tmp"
    root.mkdir(exist_ok=True)
    return Workdir.create(root, draft(**kw))


def test_a_new_directory_is_private_random_and_under_the_root(tmp_path: Path) -> None:
    a, b = make(tmp_path), make(tmp_path)
    assert a.path != b.path
    for w in (a, b):
        assert w.path.parent == tmp_path / "tmp"
        assert stat.S_IMODE(os.lstat(w.path).st_mode) == 0o700
        assert not w.path.is_symlink()


def test_each_text_is_one_0600_file_with_its_content_verbatim(tmp_path: Path) -> None:
    w = make(tmp_path, title="A title", body_md="Line 1\n\nLine 2", fields={"Points": "3"})
    assert w.title_file.read_bytes() == b"A title"
    assert w.body_file.read_bytes() == b"Line 1\n\nLine 2"
    assert [name for name, _ in w.field_files] == ["Points"]
    assert w.field_files[0][1].read_bytes() == b"3"
    for path in (w.title_file, w.body_file, w.field_files[0][1]):
        assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600
        assert path.parent == w.path


def test_a_restrictive_umask_still_gives_0700_and_0600_and_verifies(tmp_path: Path) -> None:
    (tmp_path / "tmp").mkdir()  # the state directory exists (and is usable) before the call
    old = os.umask(0o277)  # would leave 0400 files and a 0500 directory
    try:
        w = make(tmp_path, fields={"Points": "3"})
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.lstat(w.path).st_mode) == 0o700
    for path in (w.title_file, w.body_file, w.field_files[0][1]):
        assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600
    w.verify()  # an untouched directory is not "input_changed"


def test_a_file_never_carries_a_name_taken_from_the_text(tmp_path: Path) -> None:
    w = make(tmp_path, fields={"a b.c": "y", "Other": "z"})
    for _, path in w.field_files:
        assert path.parent == w.path
        assert path.name.startswith("field-")
        assert " " not in path.name and "." not in path.name


def test_field_values_are_written_as_the_interface_says() -> None:
    assert field_text("text, verbatim") == "text, verbatim"
    assert field_text(3) == "3"
    assert field_text(-7) == "-7"
    assert field_text(Decimal("0.0000001")) == "0.0000001"
    assert field_text(2.5) == "2.5"
    assert field_text(["a", "bé"]) == '["a", "bé"]'


def test_the_digests_are_remembered_and_verify_passes(tmp_path: Path) -> None:
    w = make(tmp_path, fields={"A": "1", "B": ["x"]})
    assert len(w.digests) == 4  # title, body and two fields
    w.verify()


def test_verify_fails_when_a_file_changed(tmp_path: Path) -> None:
    w = make(tmp_path)
    w.body_file.write_text("changed")
    with pytest.raises(CliError) as exc:
        w.verify()
    assert exc.value.exit_code == 1 and exc.value.reason == "input_changed"


def test_verify_fails_when_a_file_was_replaced_by_a_symlink(tmp_path: Path) -> None:
    w = make(tmp_path)
    other = tmp_path / "other"
    other.write_bytes(w.title_file.read_bytes())  # the same bytes
    w.title_file.unlink()
    w.title_file.symlink_to(other)
    with pytest.raises(CliError) as exc:
        w.verify()
    assert exc.value.reason == "input_changed"


def test_verify_fails_when_a_file_is_gone_or_a_new_one_appeared(tmp_path: Path) -> None:
    w = make(tmp_path)
    (w.path / "extra").write_text("x")
    with pytest.raises(CliError):
        w.verify()
    (w.path / "extra").unlink()
    w.body_file.unlink()
    with pytest.raises(CliError):
        w.verify()


def test_verify_fails_when_the_directory_mode_widened(tmp_path: Path) -> None:
    w = make(tmp_path)
    os.chmod(w.path, 0o755)
    with pytest.raises(CliError):
        w.verify()


def test_delete_removes_everything_and_is_idempotent(tmp_path: Path) -> None:
    w = make(tmp_path, fields={"A": "1"})
    w.delete()
    assert not w.path.exists()
    w.delete()


def test_delete_does_not_follow_a_symlink_into_another_directory(tmp_path: Path) -> None:
    w = make(tmp_path)
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "precious").write_text("x")
    (w.path / "link").symlink_to(keep)
    w.delete()
    assert (keep / "precious").read_text() == "x"
    assert not w.path.exists()


def test_a_draft_with_no_title_or_body_is_an_internal_error(tmp_path: Path) -> None:
    root = tmp_path / "tmp"
    root.mkdir()
    cases: list[dict[str, Any]] = [{"title": None}, {"body_md": None}]
    for kw in cases:
        with pytest.raises(CliError) as exc:
            Workdir.create(root, draft(**kw))
        assert exc.value.exit_code == 1
    assert list(root.iterdir()) == []  # nothing is left behind
