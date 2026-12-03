"""Flag grammars: accept and reject cases, full matching, and no drift from schemas/defs.json."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ticket_create import grammars, slot

DEFS = json.loads((Path(__file__).parent.parent / "schemas" / "defs.json").read_text())["$defs"]

LONG_NAME = "a" * 65

# (parser, accepted values, rejected values). Every rejected list holds a trailing newline.
CASES: dict[str, tuple[Callable[[str], Any], list[str], list[str]]] = {
    "project": (
        grammars.project,
        ["ABC", "A_1", "Z9"],
        ["", "abc", "1ABC", "AB-C", "ABC\n", " ABC", "A" * 129],
    ),
    "repo": (
        grammars.repo,
        ["git.example.test/team/service", "host:8443/a/b", "h/a.b/c-d"],
        ["", "Host/a/b", "host", "host/", "host/../x", "host/a b", "host/a\n", "ssh://h/a/b"],
    ),
    "site": (
        grammars.site,
        ["a", "Site_1", "a-b", "9" + "x" * 63],
        ["", "-a", "_a", "a b", "x" * 65, "a\n"],
    ),
    "sprint": (
        grammars.sprint,
        ["open", "next", "1", "123456789012345678"],
        ["", "OPEN", "0x1", "1234567890123456789", "-1", "open\n", "12\n"],
    ),
    "parent": (
        grammars.parent,
        ["AB-1", "A_B-123456789012", "Z-0"],
        ["", "ab-1", "AB-", "AB-1234567890123", "AB1", "AB-1\n", "-1", "AB-1 "],
    ),
    "actor": (
        grammars.actor,
        ["human:alex", "auto:unknown", "human:a.b@c-d_e", "auto:" + "x" * 64],
        ["", "human:", "robot:x", "human:a b", "human:" + "x" * 65, "human:x\n", "human"],
    ),
    "decision_id": (
        grammars.decision_id,
        ["a", "X.y:z@w/1-2_3", "d" * 128],
        ["", "a b", "d" * 129, "a\n", "a;b"],
    ),
    "skill": (
        grammars.skill,
        ["plugin:skill", "draft-ticket", "a" + "b" * 127],
        ["", ":a", "-a", "a b", "a" * 129, "a\n"],
    ),
    "term_placement": (
        grammars.term_placement,
        ["side", "a", "Tab_1", "a-b", "9" + "x" * 63],
        ["", "-a", "_a", "a b", "x" * 65, "a\n", "a/b", "a;b", "--evil", "日本", "a=b"],
    ),
    "assign": (
        grammars.assign,
        ["me", "none", "712020:abc-def", "a", "a" * 128],
        ["", "Me ", "me\n", "none\n", ":a", "a" * 129, "a b"],
    ),
    "ticket_label": (
        grammars.ticket_label,
        ["", "bug", "a.b_c:d-e", "x" * 64],
        ["-a", "a b", "x" * 65, "a,b", "bug\n", "\n"],
    ),
    "board": (
        grammars.board,
        ["12", "My Board", "ü" * 128],
        ["", "x" * 129, "a\tb", "a\nb", "a\x00b", "a​b", "a\x7fb", "board\n"],
    ),
    "type_name": (
        grammars.type_name,
        ["Bug", "User Story", "Sub-task", "Épopée", "a", "A (b)"],
        ["", " Bug", "Bug ", "-x", "x" * 65, "Bug\n", "a\tb"],
    ),
    "draft_ref": (
        grammars.draft_ref,
        ["abcdef", "0123456789abcdef0123456789abcdef", "a" * 31, "123456"],
        ["", "abcde", "ABCDEF", "abcdeg", "a" * 33, "abcdef\n", "abcdef ", "12345"],
    ),
    "path_arg": (
        grammars.path_arg,
        ["a", "/x/y z", "-", "p" * 4096],
        ["", "p" * 4097, "a\x00b"],
    ),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_accepts(name: str) -> None:
    parse, good, _ = CASES[name]
    for value in good:
        assert parse(value) == value, value


@pytest.mark.parametrize("name", sorted(CASES))
def test_rejects(name: str) -> None:
    parse, _, bad = CASES[name]
    for value in bad:
        with pytest.raises(argparse.ArgumentTypeError):
            parse(value)


def test_every_rejected_list_has_a_trailing_newline_case() -> None:
    for name, (_, _, bad) in CASES.items():
        if name == "path_arg":
            continue  # a path is any text
        assert any(v.endswith("\n") for v in bad), name


@pytest.mark.parametrize(
    ("ours", "key"),
    [
        (grammars.PROJECT, "project"),
        (grammars.REPO, "repo_id"),
        (grammars.SITE, "site"),
        (grammars.SPRINT, "sprint_selector"),
        (grammars.ACTOR, "actor"),
        (grammars.DECISION_ID, "decision_id"),
        (grammars.SKILL, "skill_name"),
        (grammars.TERM_PLACEMENT, "term_placement"),
        (grammars.BOARD, "board"),
        (grammars.FIELD_NAME, "field_name"),
    ],
)
def test_pattern_equals_the_schema_pattern(ours: str, key: str) -> None:
    assert ours == DEFS[key]["pattern"]


def test_label_parent_and_assign_patterns_match_defs() -> None:
    assert DEFS["ticket_labels"]["items"]["pattern"] == grammars.TICKET_LABEL
    assert DEFS["parent_key"]["pattern"] == grammars.PARENT
    assert DEFS["assignee"]["pattern"] == slot.ASSIGNEE_PATTERN


def test_reserved_field_names_match_the_schema_not_list() -> None:
    not_pattern = DEFS["field_name"]["not"]["pattern"]
    for name in slot.RESERVED_FIELD_NAMES:
        assert "".join(f"[{c.upper()}{c}]" for c in name) in not_pattern


@pytest.mark.parametrize(
    "value",
    ["a=b", "My Field=", "x=@/tmp/f", "n=a=b", "a b.c-d_e=v"],
)
def test_field_assignment_accepts(value: str) -> None:
    name, _, rest = value.partition("=")
    assert grammars.field_assignment(value) == (name, rest)


@pytest.mark.parametrize(
    "value",
    [
        "noequals",
        "=v",
        "Title=x",
        "SUMMARY=x",
        "epic=ABC-1",
        "Epic=ABC-1",
        "Resolution=x",
        "reporter=x",
        "1a=x",
        "a\n=x",
        "x" * 101 + "=v",
    ],
)
def test_field_assignment_rejects(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        grammars.field_assignment(value)


@pytest.mark.parametrize("name", ["epic ", "Epic ", " title", "Summary  "])
def test_field_name_ignores_surrounding_spaces_for_reserved_names(name: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        grammars.field_name(name)


def test_field_assignment_value_may_hold_a_newline() -> None:
    assert grammars.field_assignment("a=b\n") == ("a", "b\n")


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("1", True),
        ("500", True),
        ("0", False),
        ("501", False),
        ("-1", False),
        ("1\n", False),
        ("", False),
        ("9" * 7, False),
    ],
)
def test_limit(value: str, ok: bool) -> None:
    if ok:
        assert grammars.limit(value) == int(value)
    else:
        with pytest.raises(argparse.ArgumentTypeError):
            grammars.limit(value)


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("0", True),
        ("12", True),
        ("", False),
        ("-1", False),
        ("1\n", False),
        ("1" * 19, False),
        ("1.5", False),
    ],
)
def test_sequence_number(value: str, ok: bool) -> None:
    if ok:
        assert grammars.sequence_number(value) == int(value)
    else:
        with pytest.raises(argparse.ArgumentTypeError):
            grammars.sequence_number(value)


@pytest.mark.parametrize(
    "bad",
    [
        "a\ud800b",
        "a\U000e0041b",
        "a\ue000b",
        "a\uffffb",
        "a\u202eb",
        "a\u200bb",
        "a\u2028b",
        "a\u2029b",
    ],
)
def test_board_rejects_surrogates_tags_private_use_noncharacters_and_format_chars(bad: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        grammars.board(bad)


def test_board_still_accepts_ordinary_text() -> None:
    assert grammars.board("My Board 1") == "My Board 1"


def test_project_length_limit_is_128() -> None:
    assert grammars.project("A" * 128) == "A" * 128
    with pytest.raises(argparse.ArgumentTypeError):
        grammars.project("A" * 129)


# --- the repo id length limit (issue #106) ---------------------------------------------------


def _repo_of_length(n: int) -> str:
    return "h/" + "a" * (n - 2)


def test_repo_length_limit_is_255_at_the_flag_and_in_the_schema() -> None:
    assert grammars.REPO_MAX == 255 == DEFS["repo_id"]["maxLength"]
    assert grammars.repo(_repo_of_length(255)) == _repo_of_length(255)
    with pytest.raises(argparse.ArgumentTypeError):
        grammars.repo(_repo_of_length(256))


def test_the_over_long_repo_message_names_the_limit_and_never_echoes_the_value() -> None:
    hostile = "h/" + "\x1b[31mevil" * 100
    for value in (_repo_of_length(256), hostile, "H/" + "a" * 1000):
        with pytest.raises(argparse.ArgumentTypeError) as e:
            grammars.repo(value)
        assert "255" in str(e.value)
        assert "evil" not in str(e.value) and "\x1b" not in str(e.value)
        assert "aaaa" not in str(e.value)
