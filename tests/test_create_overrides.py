"""The overrides of ``create`` (issue #35): flags applied to a copy of the draft, in memory.

Pure functions over a draft and the parsed flags; the only I/O is the reader of a ``--set
NAME=@FILE`` file. The stored draft is never changed here: the edits come back as the input of
transition T9, which the caller applies once the prompt was reached.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from ticket_create import drafts
from ticket_create.commands import _add_create  # pyright: ignore[reportPrivateUsage]
from ticket_create.errors import CliError
from ticket_create.overrides import Flags, apply, flags_from_args

from .create_support import draft

CAP = 262144


def parse(*argv: str) -> argparse.Namespace:
    p = argparse.ArgumentParser()
    _add_create(p)
    return p.parse_args(["0123456789ab", *argv])


def flags(**kw: Any) -> Flags:
    return Flags(**kw)


def applied(stored: Any, **kw: Any) -> Any:
    return apply(stored, flags(**kw), artifact_bytes=CAP)


# --- the parsed flags -------------------------------------------------------------------


def test_flags_from_args_reads_every_override() -> None:
    got = flags_from_args(
        parse(
            "--type", "Bug", "--project", "DEMO", "--parent", "DEMO-1", "--assign", "me",
            "--ticket-label", "a", "--ticket-label", "b", "--set", "Points=3",
            "--set", "X=@/tmp/f", "--sprint", "open", "--board", "B", "--site", "alt",
        )
    )  # fmt: skip
    assert got == Flags(
        type="Bug",
        project="DEMO",
        parent="DEMO-1",
        assign="me",
        labels=("a", "b"),
        set_fields=(("Points", "3"), ("X", "@/tmp/f")),
        sprint="open",
        board="B",
        site="alt",
    )


def test_no_flag_is_no_override() -> None:
    got = applied(draft())
    assert got.edits == {} and got.names == () and got.draft == draft()


# --- the plain overrides ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("flag", "value", "column", "name"),
    [
        ("type", "Bug", "type", "type"),
        ("project", "DEMO", "project", "project"),
        ("site", "alt", "site", "site"),
        ("parent", "DEMO-9", "parent", "parent"),
        ("assign", "none", "assignee", "assignee"),
    ],
)
def test_a_changed_value_is_an_edit_and_lands_in_the_copy(
    flag: str, value: str, column: str, name: str
) -> None:
    stored = draft()
    got = applied(stored, **{flag: value})
    assert got.edits == {column: value}
    assert got.names == (name,)
    assert asdict(got.draft)[column] == value
    assert got.draft.overrides == (name,)
    assert asdict(stored)[column] != value  # the stored draft is untouched


@pytest.mark.parametrize(
    ("flag", "kept"),
    [("type", "Task"), ("project", "PROJ"), ("site", "main"), ("assign", "me")],
)
def test_the_stored_value_given_again_is_no_override(flag: str, kept: str) -> None:
    got = applied(draft(assignee="me"), **{flag: kept})
    assert got.edits == {} and got.names == ()


def test_overrides_already_saved_stay_listed_and_are_not_doubled() -> None:
    got = applied(draft(overrides=("body", "type")), type="Bug", parent="DEMO-2")
    assert got.draft.overrides == ("body", "type", "parent")
    assert got.names == ("type", "parent")


# --- labels -----------------------------------------------------------------------------


def test_ticket_labels_replace_the_list() -> None:
    got = applied(draft(ticket_labels=("old",)), labels=("a", "b", "a"))
    assert got.edits == {"ticket_labels": ("a", "b")}
    assert got.names == ("labels",)
    assert got.draft.ticket_labels == ("a", "b")


def test_an_empty_label_clears_the_list() -> None:
    got = applied(draft(ticket_labels=("old",)), labels=("",))
    assert got.edits == {"ticket_labels": ()}
    assert got.draft.ticket_labels == ()


def test_clearing_an_empty_list_is_no_override() -> None:
    assert applied(draft(), labels=("",)).edits == {}


def test_more_than_twenty_labels_is_invalid_argument() -> None:
    with pytest.raises(CliError) as exc:
        applied(draft(), labels=tuple(f"l{i}" for i in range(21)))
    assert exc.value.exit_code == 2 and exc.value.reason == "invalid_argument"


# --- --set ------------------------------------------------------------------------------


def test_set_adds_a_string_field() -> None:
    got = applied(draft(), set_fields=(("Points", "3"),))
    assert got.edits == {"fields": {"Points": "3"}}
    assert got.names == ("fields",)
    assert got.draft.fields == {"Points": "3"}


def test_set_matches_the_stored_name_case_insensitively_and_keeps_its_spelling() -> None:
    got = applied(draft(fields={"Story Points": "1"}), set_fields=(("story points", "5"),))
    assert got.draft.fields == {"Story Points": "5"}


def test_set_with_an_empty_value_removes_the_field() -> None:
    got = applied(draft(fields={"A": "1", "B": "2"}), set_fields=(("a", ""),))
    assert got.draft.fields == {"B": "2"}
    assert got.names == ("fields",)


def test_removing_a_field_that_is_not_there_is_no_override() -> None:
    assert applied(draft(fields={"B": "2"}), set_fields=(("A", ""),)).edits == {}


def test_the_last_assignment_of_a_name_wins() -> None:
    got = applied(draft(), set_fields=(("A", "1"), ("a", "2")))
    assert got.draft.fields == {"A": "2"}


@pytest.mark.parametrize(
    "name",
    ["epic", "Epic", " summary", "title", "description", "labels", "assignee", "parent", "sprint",
     "resolution", "reporter", "1bad", "bad/name", "x" * 101],
)  # fmt: skip
def test_a_reserved_or_malformed_field_name_is_invalid_argument(name: str) -> None:
    with pytest.raises(CliError) as exc:
        applied(draft(), set_fields=((name, "v"),))
    assert exc.value.exit_code == 2 and exc.value.reason == "invalid_argument"


@pytest.mark.parametrize("value", ["a\x00b", "a\x1b[2Jb", "x" * 8193, "a‮b"])
def test_a_hostile_inline_value_is_invalid_argument_and_never_echoed(value: str) -> None:
    with pytest.raises(CliError) as exc:
        applied(draft(), set_fields=(("F", value),))
    assert exc.value.exit_code == 2
    assert value[:5] not in exc.value.message or value[:5].isalnum()


def test_a_twenty_first_field_is_invalid_argument() -> None:
    stored = draft(fields={f"F{i}": "v" for i in range(20)})
    with pytest.raises(CliError) as exc:
        applied(stored, set_fields=(("New", "v"),))
    assert exc.value.reason == "invalid_argument"
    assert applied(stored, set_fields=(("F1", "w"),)).draft.fields["F1"] == "w"


# --- --set NAME=@FILE -------------------------------------------------------------------


def write(tmp_path: Path, text: str, name: str = "v.txt") -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return f"@{path}"


def test_a_file_value_is_a_string_verbatim(tmp_path: Path) -> None:
    got = applied(draft(), set_fields=(("Notes", write(tmp_path, "  spaced  value ")),))
    assert got.draft.fields == {"Notes": "  spaced  value "}


def test_a_multi_line_file_value_is_refused_like_any_field_text(tmp_path: Path) -> None:
    with pytest.raises(CliError) as exc:
        applied(draft(), set_fields=(("Notes", write(tmp_path, "one\ntwo")),))
    assert exc.value.reason == "invalid_argument"


def test_a_json_array_file_is_an_array_for_a_new_field(tmp_path: Path) -> None:
    got = applied(draft(), set_fields=(("Tags", write(tmp_path, '["a", "b"]')),))
    assert got.draft.fields == {"Tags": ["a", "b"]}


def test_a_json_array_of_51_strings_is_a_string_for_a_new_field(tmp_path: Path) -> None:
    text = json.dumps([str(i) for i in range(51)])
    got = applied(draft(), set_fields=(("Tags", write(tmp_path, text)),))
    assert got.draft.fields == {"Tags": text}


def test_a_json_array_that_holds_a_number_is_a_string_for_a_new_field(tmp_path: Path) -> None:
    got = applied(draft(), set_fields=(("Tags", write(tmp_path, '["a", 1]')),))
    assert got.draft.fields == {"Tags": '["a", 1]'}


def test_a_stored_array_takes_a_json_array_file(tmp_path: Path) -> None:
    got = applied(draft(fields={"Tags": ["x"]}), set_fields=(("tags", write(tmp_path, '["a"]')),))
    assert got.draft.fields == {"Tags": ["a"]}


@pytest.mark.parametrize("text", ["plain text", '["a", 1]', '{"a": 1}', "[", ""])
def test_a_stored_array_refuses_a_file_that_is_not_an_array_of_strings(
    tmp_path: Path, text: str
) -> None:
    with pytest.raises(CliError) as exc:
        applied(draft(fields={"Tags": ["x"]}), set_fields=(("Tags", write(tmp_path, text)),))
    assert exc.value.reason == "invalid_argument"


def test_a_stored_string_stays_a_string_even_for_an_array_looking_file(tmp_path: Path) -> None:
    got = applied(draft(fields={"Tags": "x"}), set_fields=(("Tags", write(tmp_path, '["a"]')),))
    assert got.draft.fields == {"Tags": '["a"]'}


def test_inline_value_for_a_stored_array_is_a_string() -> None:
    got = applied(draft(fields={"Tags": ["x"]}), set_fields=(("Tags", '["a"]'),))
    assert got.draft.fields == {"Tags": '["a"]'}


def test_a_missing_file_is_invalid_argument(tmp_path: Path) -> None:
    with pytest.raises(CliError) as exc:
        applied(draft(), set_fields=(("F", f"@{tmp_path}/nope"),))
    assert exc.value.reason == "invalid_argument"


def test_a_file_over_the_cap_is_invalid_argument(tmp_path: Path) -> None:
    big = write(tmp_path, "x" * 100)
    with pytest.raises(CliError) as exc:
        apply(draft(), flags(set_fields=(("F", big),)), artifact_bytes=50)
    assert exc.value.reason == "invalid_argument"


def test_a_symlink_file_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real.txt"
    real.write_text("v")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    with pytest.raises(CliError) as exc:
        applied(draft(), set_fields=(("F", f"@{link}"),))
    assert exc.value.reason == "invalid_argument"


def test_a_file_with_control_characters_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CliError) as exc:
        applied(draft(), set_fields=(("F", write(tmp_path, "a\x1b[31mb")),))
    assert exc.value.reason == "invalid_argument"


def test_a_file_with_a_byte_order_mark_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "bom.txt"
    path.write_bytes(b"\xef\xbb\xbfhello")
    with pytest.raises(CliError):
        applied(draft(), set_fields=(("F", f"@{path}"),))


# --- sprint and board -------------------------------------------------------------------


def test_sprint_saves_the_selector_only() -> None:
    got = applied(draft(), sprint="next")
    assert got.edits == {"sprint": drafts.Sprint(selector="next")}
    assert got.names == ("sprint",)
    assert got.draft.sprint == drafts.Sprint(selector="next")


def test_board_alone_uses_the_stored_selector() -> None:
    stored = draft(sprint=drafts.Sprint(selector="open"))
    got = applied(stored, board="B")
    assert got.edits == {"sprint": drafts.Sprint(selector="open", board="B")}


def test_a_board_with_no_sprint_at_all_is_invalid_combination() -> None:
    with pytest.raises(CliError) as exc:
        applied(draft(), board="B")
    assert exc.value.exit_code == 2 and exc.value.reason == "invalid_combination"


def test_the_stored_sprint_given_again_is_no_override() -> None:
    stored = draft(sprint=drafts.Sprint(selector="open", board="B"))
    assert applied(stored, sprint="open", board="B").edits == {}
