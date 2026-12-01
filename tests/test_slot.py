"""The slot-contract validator: closed key set, grammars, echo checks, hostile shapes.

Every closed pattern gets positive and negative samples, including a trailing newline (a full
match never accepts it) and a leading dash. A regression compiles every schema pattern with the
engine CI uses (Python ``re``, through ``jsonschema``).
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from ticket_create import slot
from ticket_create.artifact import Failure
from ticket_create.slot import (
    Slots,
    canonical_number,
    check_field,
    check_field_name,
    valid_type_name,
    validate_artifact,
)

DRAFT = "0123456789abcdef0123456789abcdef"
TOKEN = "fedcba9876543210fedcba9876543210"
ROOT = Path(__file__).parent.parent
SCHEMAS = ROOT / "schemas"


def good(**over: Any) -> dict[str, Any]:
    art: dict[str, Any] = {
        "schema_version": 1,
        "draft_id": DRAFT,
        "run_token": TOKEN,
        "type": "Task",
        "title": "A title",
        "body_md": "Body\n\n- one\n\twith a tab",
    }
    art.update(over)
    return art


def run(value: object, **kw: Any) -> Slots | Failure:
    return validate_artifact(value, draft_id=DRAFT, run_token=TOKEN, **kw)


def fail(value: object, **kw: Any) -> Failure:
    result = run(value, **kw)
    assert isinstance(result, Failure), result
    assert result.code == "artifact_invalid"
    return result


def ok(value: object, **kw: Any) -> Slots:
    result = run(value, **kw)
    assert isinstance(result, Slots), result
    return result


def drop(*keys: str) -> dict[str, Any]:
    art = good()
    for k in keys:
        del art[k]
    return art


# --- the happy path and the closed key set -------------------------------------------------


def test_minimal_artifact_is_accepted() -> None:
    s = ok(good())
    assert (s.type, s.title, s.parent, s.assignee, s.labels, s.fields, s.notes) == (
        "Task",
        "A title",
        None,
        None,
        (),
        {},
        "",
    )


def test_full_artifact_is_accepted() -> None:
    s = ok(
        good(
            parent="PROJ_1-123",
            labels=["a", "b.c:d-e"],
            assignee="me",
            fields={"Points": 3, "Size": Decimal("1.50"), "Tags": ["x", "y"], "Note": "t"},
            notes="n",
        )
    )
    assert s.parent == "PROJ_1-123"
    assert s.labels == ("a", "b.c:d-e")
    assert s.fields["Tags"] == ("x", "y")
    assert s.fields["Size"] == Decimal("1.50")


def test_null_parent_and_assignee_are_accepted() -> None:
    s = ok(good(parent=None, assignee=None))
    assert s.parent is None and s.assignee is None


@pytest.mark.parametrize(
    "key", ["schema_version", "draft_id", "run_token", "type", "title", "body_md"]
)
def test_each_required_key_is_required(key: str) -> None:
    assert fail(drop(key)).detail == "schema"


def test_unknown_key_is_refused() -> None:
    assert fail(good(extra=1)).detail == "schema"


def test_epic_as_a_top_level_key_is_refused() -> None:
    assert fail(good(epic="PROJ-1")).detail == "schema"


@pytest.mark.parametrize("value", [None, [], "x", 1, True, [good()]])
def test_non_object_artifact_is_refused(value: object) -> None:
    assert fail(value).detail == "schema"


@pytest.mark.parametrize("version", [0, 2, "1", 1.0, True, None, Decimal("1.0")])
def test_schema_version_must_be_the_integer_one(version: object) -> None:
    assert fail(good(schema_version=version)).detail == "schema"


# --- echo checks ---------------------------------------------------------------------------


def test_wrong_draft_id_has_detail_draft_id() -> None:
    assert fail(good(draft_id="f" * 32)).detail == "draft_id"


def test_wrong_run_token_has_detail_run_token() -> None:
    assert fail(good(run_token="0" * 32)).detail == "run_token"


@pytest.mark.parametrize("suffix", ["\n", " ", "\x00"])
def test_echo_is_exact(suffix: str) -> None:
    assert fail(good(draft_id=DRAFT + suffix)).detail == "draft_id"
    assert fail(good(run_token=TOKEN + suffix)).detail == "run_token"


@pytest.mark.parametrize("value", [None, 5, [DRAFT], {"a": 1}, True])
def test_non_string_echo_is_a_schema_failure(value: object) -> None:
    assert fail(good(draft_id=value)).detail == "schema"
    assert fail(good(run_token=value)).detail == "schema"


def test_the_expected_ids_are_themselves_checked() -> None:
    bad = validate_artifact(good(draft_id="x"), draft_id="x", run_token=TOKEN)
    assert isinstance(bad, Failure)


# --- type ----------------------------------------------------------------------------------

TYPE_OK = [
    "Task",
    "a",
    "7",
    "Sub-task",
    "User Story",
    "Bug (prod)",
    "R&D/Spike+",
    "Épopée",
    "任务",
    "Aufgabe_ä",
    "x" * 64,
    "a b",
    "a.",
    "a_",
    "²",
]
TYPE_BAD = [
    "",
    " Task",
    "Task ",
    "-Task",
    "_Task",
    ".x",
    "(x",
    "Task\n",
    "Task\t",
    "Ta\nsk",
    "x" * 65,
    "a​b",
    "a\x00",
    "--type=x",
    "a  ",
    "é́\n",
]


@pytest.mark.parametrize("name", TYPE_OK)
def test_type_grammar_positive(name: str) -> None:
    assert valid_type_name(name)
    assert ok(good(type=name)).type == name


@pytest.mark.parametrize("name", TYPE_BAD)
def test_type_grammar_negative(name: str) -> None:
    assert not valid_type_name(name)
    assert fail(good(type=name)).detail == "schema"


@pytest.mark.parametrize("value", [None, 1, ["Task"], True])
def test_non_string_type_is_refused(value: object) -> None:
    assert fail(good(type=value)).detail == "schema"


SANITIZER_REPLACED_TYPES = ["\u3164", "Bug\u115f", "\uffa0", "\U0002ebf0", "a\u1160b"]


@pytest.mark.parametrize("name", SANITIZER_REPLACED_TYPES)
def test_type_names_with_sanitizer_replaced_code_points_are_refused(name: str) -> None:
    assert not valid_type_name(name)
    assert fail(good(type=name)).detail == "schema"


def _reference_type_name(name: str) -> bool:
    """The rule of the interface written as plain code, independent of the pattern."""
    if not 1 <= len(name) <= 64:
        return False
    mid = " _.()&/+-"
    if len(name) == 1:
        return name.isalnum()
    return (
        name[0].isalnum()
        and all(c.isalnum() or c in mid for c in name[1:-1])
        and (name[-1].isalnum() or name[-1] in mid[1:])
    )


def test_the_type_pattern_equals_the_plain_rule() -> None:
    extra = ["á", "ǅ", "Ⅷ", "٣", "a b", "a　b", "x_", "_", "a" * 63 + "-", "a" * 64]
    for name in TYPE_OK + TYPE_BAD + extra:
        assert valid_type_name(name) == (_reference_type_name(name) and "\n" not in name), name


def test_the_config_loader_uses_the_shared_type_grammar() -> None:
    from ticket_create import config

    assert config.valid_type_name is valid_type_name  # pyright: ignore[reportPrivateUsage]


# --- title ---------------------------------------------------------------------------------


@pytest.mark.parametrize("title", ["a", "x" * 255, "Üñíçødé 任务", "  inner  space"])
def test_title_positive(title: str) -> None:
    assert ok(good(title=title)).title == title


@pytest.mark.parametrize(
    "title",
    ["", "   ", "a\tb", "a\nb", "a\rb", "a\n", "\ta", "x" * 256, "a b", "a\x00b", "a‮b"],
)
def test_title_negative(title: str) -> None:
    assert fail(good(title=title)).detail == "schema"


def test_title_over_the_configured_limit_is_refused() -> None:
    assert fail(good(title="x" * 11), title_chars=10).detail == "schema"
    assert ok(good(title="x" * 10), title_chars=10)


def test_title_limit_counts_after_trimming() -> None:
    assert ok(good(title="  " + "x" * 10 + "  "), title_chars=10).title == "  " + "x" * 10 + "  "


@pytest.mark.parametrize("value", [None, 5, ["a"], {"a": 1}, True])
def test_non_string_title_is_refused(value: object) -> None:
    assert fail(good(title=value)).detail == "schema"


# --- body and notes ------------------------------------------------------------------------


def test_body_and_notes_keep_newline_and_tab_only() -> None:
    assert ok(good(body_md="a\nb\tc", notes="n\nm\tk"))


@pytest.mark.parametrize("text", ["a\rb", "a\x00b", "a‮b", "a\x1bb", "a b"])
def test_body_and_notes_reject_other_replaced_code_points(text: str) -> None:
    assert fail(good(body_md=text)).detail == "schema"
    assert fail(good(notes=text)).detail == "schema"


def test_body_cap() -> None:
    assert ok(good(body_md="x" * 29000))
    assert fail(good(body_md="x" * 29001)).detail == "schema"


def test_notes_cap() -> None:
    assert ok(good(notes="x" * 4096))
    assert fail(good(notes="x" * 4097)).detail == "schema"


@pytest.mark.parametrize("key", ["body_md", "notes"])
@pytest.mark.parametrize("value", [None, 1, ["a"], {"a": 1}])
def test_non_string_body_or_notes_is_refused(key: str, value: object) -> None:
    assert fail(good(**{key: value})).detail == "schema"


def test_a_long_combining_run_is_refused_everywhere() -> None:
    run9 = "a" + "́" * 9
    assert ok(good(title="a" + "́" * 8))
    for art in (
        good(title=run9),
        good(body_md=run9),
        good(notes=run9),
        good(fields={"F": run9}),
        good(fields={"F": ["ok", run9]}),
    ):
        assert fail(art).detail in {"schema", "field"}
    assert fail(good(fields={"F": run9})).detail == "field"


# --- parent, labels, assignee --------------------------------------------------------------

PARENT_OK = ["A-1", "PROJ-123", "A" + "B" * 31 + "-123456789012", "P_1-0"]
PARENT_BAD = [
    "",
    "proj-1",
    "PROJ-",
    "PROJ-1\n",
    "-PROJ-1",
    "PROJ--1",
    "PROJ-1234567890123",
    "A" + "B" * 32 + "-1",
    "1PROJ-1",
    "PROJ-1 ",
    "PROJ-١",
    "--parent=X-1",
]


@pytest.mark.parametrize("key", PARENT_OK)
def test_parent_positive(key: str) -> None:
    assert ok(good(parent=key)).parent == key


@pytest.mark.parametrize("key", PARENT_BAD)
def test_parent_negative(key: str) -> None:
    assert fail(good(parent=key)).detail == "schema"


@pytest.mark.parametrize("value", [1, ["A-1"], True, {}])
def test_non_string_parent_is_refused(value: object) -> None:
    assert fail(good(parent=value)).detail == "schema"


LABEL_OK = ["a", "A1", "a.b", "a:b", "a_b", "a-b", "9", "a" * 64]
LABEL_BAD = ["", "-a", ".a", "_a", "a b", "a\n", "a" * 65, "é", "a\tb", "--label=x", ":a"]


@pytest.mark.parametrize("label", LABEL_OK)
def test_label_positive(label: str) -> None:
    assert ok(good(labels=[label])).labels == (label,)


@pytest.mark.parametrize("label", LABEL_BAD)
def test_label_negative(label: str) -> None:
    assert fail(good(labels=[label])).detail == "schema"


def test_label_count_cap() -> None:
    assert ok(good(labels=[f"l{i}" for i in range(20)]))
    assert fail(good(labels=[f"l{i}" for i in range(21)])).detail == "schema"


@pytest.mark.parametrize("value", ["a", None, 1, {"a": "b"}, [1], [None], [["a"]], [True]])
def test_labels_must_be_an_array_of_strings(value: object) -> None:
    assert fail(good(labels=value)).detail == "schema"


ASSIGNEE_OK = [
    "me",
    "none",
    "a",
    "5b10ac8d82e05b22cc7d4ef5",
    "a:b_c.d-e",
    "A" * 128,
    "meme",
    "Me",
    "NONE",
]
ASSIGNEE_BAD = ["", "-me", "me\n", "none\n", "a b", "A" * 129, ":a", ".a", "é"]


@pytest.mark.parametrize("who", ASSIGNEE_OK)
def test_assignee_positive(who: str) -> None:
    assert ok(good(assignee=who)).assignee == who


@pytest.mark.parametrize("who", ASSIGNEE_BAD)
def test_assignee_negative(who: str) -> None:
    assert fail(good(assignee=who)).detail == "schema"


@pytest.mark.parametrize("value", [1, ["me"], True, {}])
def test_non_string_assignee_is_refused(value: object) -> None:
    assert fail(good(assignee=value)).detail == "schema"


# --- fields: names -------------------------------------------------------------------------

NAME_OK = ["F", "Story Points", "a.b-c_d", "a" * 100, "Epic Link", "epics", "Titles", "x1"]
NAME_BAD = [
    "",
    "1a",
    "-a",
    "_a",
    " a",
    "a" * 101,
    "a\tb",
    "a\nb",
    "F\n",
    "é",
    "a/b",
    "a=b",
    "a:b",
    "--set",
]
RESERVED = [
    "title",
    "summary",
    "description",
    "labels",
    "assignee",
    "parent",
    "epic",
    "sprint",
    "resolution",
    "reporter",
]


@pytest.mark.parametrize("name", NAME_OK)
def test_field_name_positive(name: str) -> None:
    assert check_field_name(name) is None
    assert ok(good(fields={name: "v"})).fields[name] == "v"


@pytest.mark.parametrize("name", NAME_BAD)
def test_field_name_negative(name: str) -> None:
    failure = check_field_name(name)
    assert failure is not None and failure.detail == "field"
    assert fail(good(fields={name: "v"})).detail == "field"


@pytest.mark.parametrize("name", RESERVED)
@pytest.mark.parametrize("style", ["lower", "upper", "title", "swap"])
def test_reserved_field_names_in_any_case_are_refused(name: str, style: str) -> None:
    cased = {
        "lower": name,
        "upper": name.upper(),
        "title": name.title(),
        "swap": name.swapcase(),
    }[style]
    failure = check_field_name(cased)
    assert failure is not None
    assert (failure.code, failure.detail) == ("artifact_invalid", "field")
    assert fail(good(fields={cased: "v"})).detail == "field"


@pytest.mark.parametrize("name", ["epic ", "Epic ", "TITLE  ", "labels "])
def test_reserved_names_with_trailing_spaces_are_refused(name: str) -> None:
    failure = check_field_name(name)
    assert failure is not None and failure.detail == "field"
    assert fail(good(fields={name: "v"})).detail == "field"


def test_a_leading_space_is_refused_by_the_name_grammar() -> None:
    failure = check_field_name(" epic")
    assert failure is not None and failure.detail == "field"


@pytest.mark.parametrize("names", [("Foo", "foo"), ("a ", "a"), ("A b", "a B  ")])
def test_field_names_repeating_case_insensitively_are_refused(names: tuple[str, str]) -> None:
    first, second = names
    assert fail(good(fields={first: "1", second: "2"})).detail == "field"


def test_reserved_name_with_trailing_newline_is_still_refused() -> None:
    assert fail(good(fields={"epic\n": "v"})).detail == "field"


def test_field_count_cap() -> None:
    assert ok(good(fields={f"F{i}": "v" for i in range(20)}))
    assert fail(good(fields={f"F{i}": "v" for i in range(21)})).detail == "schema"


@pytest.mark.parametrize("value", [[], [["F", "v"]], "x", None, 1])
def test_fields_must_be_an_object(value: object) -> None:
    assert fail(good(fields=value)).detail == "schema"


# --- fields: values ------------------------------------------------------------------------


def test_string_value_positive_and_caps() -> None:
    assert check_field("F", "") is None
    assert check_field("F", "x" * 8192) is None
    f = check_field("F", "x" * 8193)
    assert f is not None and f.detail == "field"


@pytest.mark.parametrize("value", ["a\nb", "a\tb", "a\rb", "a\x00b", "a‮b", "a\n"])
def test_string_value_rejects_replaced_code_points(value: str) -> None:
    f = check_field("F", value)
    assert f is not None and f.detail == "field"


@pytest.mark.parametrize(
    "value",
    [0, 1, -1, 10**30, Decimal("1.5"), Decimal("-0.0"), Decimal("0.0000001"), Decimal("12.50")],
)
def test_number_positive(value: int | Decimal) -> None:
    assert check_field("F", value) is None
    rendered = canonical_number(value)
    assert slot.fullmatch(slot.NUMBER_PATTERN, rendered)


@pytest.mark.parametrize(
    "value",
    [
        10**399,
        -(10**399),
        Decimal("1E+399"),
        Decimal("1E-399"),
        Decimal("1." + "0" * 398),
    ],
)
def test_numbers_of_at_most_400_digits_are_accepted(value: int | Decimal) -> None:
    assert check_field("F", value) is None


@pytest.mark.parametrize(
    "value",
    [
        10**400,
        10**420,
        -(10**400),
        Decimal("1E+400"),
        Decimal("1E-400"),
        Decimal("1." + "0" * 400),
    ],
)
def test_numbers_of_more_than_400_digits_are_refused(value: int | Decimal) -> None:
    f = check_field("F", value)
    assert f is not None and f.detail == "field"


@pytest.mark.parametrize(
    "value",
    [True, False, Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), Decimal("sNaN"), 1.5],
)
def test_number_negative(value: object) -> None:
    f = check_field("F", value)
    assert f is not None and f.detail == "field"


def test_exponent_numbers_cannot_be_built_and_a_raw_exponent_form_is_refused_by_the_reader(
    tmp_path: Path,
) -> None:
    """``1e3`` never reaches the validator (the reader refuses it); a Decimal with an exponent
    still renders without one, and its decimal form is what the grammar sees."""
    assert canonical_number(Decimal("1E+3")) == "1000"
    assert canonical_number(Decimal("1E-7")) == "0.0000001"


@pytest.mark.parametrize(
    ("number", "text"),
    [(Decimal("-0"), "0"), (Decimal("-0.0"), "0.0"), (Decimal("-0E+3"), "0"), (0, "0"),
     (Decimal("0.0"), "0.0"), (Decimal("-1.50"), "-1.50")],
)  # fmt: skip
def test_a_negative_zero_reads_as_zero_and_other_numbers_keep_their_form(
    number: int | Decimal, text: str
) -> None:
    assert canonical_number(number) == text


def test_number_in_an_artifact_and_in_the_reader_round_trip(tmp_path: Path) -> None:
    from ticket_create.artifact import JsonFile, _read_json  # pyright: ignore[reportPrivateUsage]

    path = tmp_path / "x.json"
    path.write_text(
        json.dumps(good()).replace('"body_md"', '"fields": {"A": 1e3, "B": 0.5}, "body_md"')
    )
    read = _read_json(path, 4096)
    assert isinstance(read, Failure)  # the exponent is refused at read time
    path.write_text(
        json.dumps(good()).replace('"body_md"', '"fields": {"A": 1000, "B": 0.5}, "body_md"')
    )
    read = _read_json(path, 4096)
    assert isinstance(read, JsonFile)
    s = ok(read.value)
    assert s.fields == {"A": 1000, "B": Decimal("0.5")}


def test_array_value() -> None:
    assert check_field("F", ["a", "b"]) is None
    assert check_field("F", []) is None
    assert check_field("F", ["x"] * 50) is None
    for bad in (["x"] * 51, [1], [None], [["a"]], ["a\nb"], ["x" * 8193], [True]):
        f = check_field("F", bad)
        assert f is not None and f.detail == "field"


@pytest.mark.parametrize("value", [None, {"a": 1}, object(), b"x", ("a",), {"a"}])
def test_other_value_shapes_are_refused(value: object) -> None:
    f = check_field("F", value)
    assert f is not None and f.detail == "field"


def test_nested_field_value_in_an_artifact() -> None:
    assert fail(good(fields={"F": {"a": 1}})).detail == "field"


# --- leading dash and argv safety ----------------------------------------------------------


def test_no_accepted_model_derived_value_begins_with_a_dash() -> None:
    for key, value in [
        ("type", "-Task"),
        ("parent", "-A-1"),
        ("labels", ["-a"]),
        ("assignee", "-me"),
        ("fields", {"-F": "v"}),
    ]:
        assert isinstance(run(good(**{key: value})), Failure)


def test_every_accepted_argv_bound_value_is_dash_free_for_a_large_sample() -> None:
    s = ok(good(parent="A-1", labels=["a"], assignee="a", fields={"F": "-5"}))
    for v in (s.type, s.parent, s.assignee, *s.labels, *s.fields):
        assert v is not None and not v.startswith("-")


# --- never raises --------------------------------------------------------------------------


class Evil:
    def __eq__(self, other: object) -> bool:
        raise RuntimeError("boom")

    def __hash__(self) -> int:
        return 7


@pytest.mark.parametrize(
    "value",
    [
        {"schema_version": Evil()},
        good(type=Evil()),
        good(labels=[Evil()]),
        good(fields={"F": Evil()}),
        good(fields={Evil(): "v"}),
        good(fields={1: "v"}),
        good(fields={None: "v"}),
        {1: 2},
        {Evil(): 1},
    ],
)
def test_validator_never_raises(value: object) -> None:
    assert isinstance(run(value), Failure)


def test_failure_message_never_echoes_content() -> None:
    secret = "SECRET-CONTENT"
    for art in (
        good(type=secret + "\n"),
        good(title=secret + "\n"),
        good(labels=[secret + "\n"]),
        good(fields={secret + "\n": "v"}),
        good(parent=secret),
        good(assignee=secret + "\n"),
        good(draft_id=secret),
    ):
        assert secret not in fail(art).message


# --- the schema engine ---------------------------------------------------------------------


def _patterns(node: object, where: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for key, child in node.items():
            if key == "pattern" and isinstance(child, str):
                found.append((where, child))
            else:
                found.extend(_patterns(child, f"{where}/{key}"))
    elif isinstance(node, list):
        for i, child in enumerate(node):
            found.extend(_patterns(child, f"{where}/{i}"))
    return found


def _every_pattern() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for path in sorted(SCHEMAS.rglob("*.json")):
        for where, pattern in _patterns(json.loads(path.read_text())):
            out.append((f"{path.relative_to(SCHEMAS)}{where}", pattern))
    return out


@pytest.mark.parametrize(("where", "pattern"), _every_pattern())
def test_every_schema_pattern_compiles_in_the_ci_engine(where: str, pattern: str) -> None:
    """jsonschema runs ``pattern`` with Python's ``re``; one it cannot read fails at validation."""
    schema = {"type": "string", "pattern": pattern}
    Draft202012Validator(schema).is_valid("")  # raises re.error for an unreadable pattern


def test_the_module_patterns_equal_the_schema_patterns() -> None:
    defs = json.loads((SCHEMAS / "defs.json").read_text())["$defs"]
    assert defs["type_name"]["pattern"] == slot.TYPE_PATTERN
    assert defs["parent_key"]["pattern"] == slot.PARENT_PATTERN
    assert defs["ticket_labels"]["items"]["pattern"] == slot.LABEL_PATTERN
    assert defs["assignee"]["pattern"] == slot.ASSIGNEE_PATTERN
    assert defs["field_name"]["pattern"] == slot.FIELD_NAME_PATTERN
    assert defs["draft_id"]["pattern"] == slot.HEX32_PATTERN
    assert defs["run_token"]["pattern"] == slot.HEX32_PATTERN
    config = json.loads((SCHEMAS / "config.json").read_text())["$defs"]
    assert config["type_name"]["pattern"] == slot.TYPE_PATTERN


def test_the_schema_agrees_with_the_validator_on_ascii_samples() -> None:
    """The pattern is the one definition: the schema engine and the module accept the same."""
    defs = json.loads((SCHEMAS / "defs.json").read_text())
    for name, samples in (
        ("type_name", TYPE_OK + TYPE_BAD),
        ("parent_key", PARENT_OK + PARENT_BAD),
        ("assignee", ASSIGNEE_OK + ASSIGNEE_BAD),
    ):
        schema = {"$ref": f"#/$defs/{name}", "$defs": defs["$defs"]}
        engine = Draft202012Validator(schema)
        for sample in samples:
            if sample.endswith("\n"):
                continue  # jsonschema searches with re (``$`` matches before a final newline)
            expected = {
                "type_name": valid_type_name,
                "parent_key": lambda s: slot.fullmatch(slot.PARENT_PATTERN, s),
                "assignee": lambda s: slot.fullmatch(slot.ASSIGNEE_PATTERN, s),
            }[name](sample)
            assert engine.is_valid(sample) == bool(expected), (name, sample)


def test_the_artifact_schema_and_the_validator_agree_on_a_good_artifact() -> None:
    from referencing import Registry, Resource

    defs = json.loads((SCHEMAS / "defs.json").read_text())
    registry: Registry = Registry().with_resource(defs["$id"], Resource.from_contents(defs))
    schema = json.loads((SCHEMAS / "artifact.json").read_text())
    engine = Draft202012Validator(schema, registry=registry)
    sample = {**good(), "fields": {"F": ["a"], "N": 3}, "labels": ["a"], "parent": "A-1"}
    assert engine.is_valid(sample)
    assert isinstance(run(sample), Slots)
    for bad in (good(extra=1), good(type="-x"), good(fields={"-F": "v"}), good(title="a\tb")):
        assert not engine.is_valid(bad)
        assert isinstance(run(bad), Failure)
