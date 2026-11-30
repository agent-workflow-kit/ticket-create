"""The golden-file harness catches what it promises (issue #7).

Every test builds its own small schema and golden tree under ``tmp_path``, so none of them
depends on the real schemas or on the goldens of this repository. The goldens themselves are
in ``test_golden_cases.py``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from jsonschema import ValidationError

from tests import golden

DRAFT = "https://json-schema.org/draft/2020-12/schema"


@pytest.fixture(autouse=True)
def _no_update_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """``make golden-update`` runs the whole suite with the update variable set; these tests
    exercise the compare path and the update path explicitly, so they start from neither."""
    monkeypatch.delenv(golden.UPDATE_ENV, raising=False)
    for var in golden.CI_VARS:  # a CI runner sets these; update mode is refused when any is set
        monkeypatch.delenv(var, raising=False)


def write(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def write_golden(path: Path, doc: Any) -> None:
    """A golden file as ``assert_golden`` writes it (and compares it: byte for byte)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(golden.render(doc), encoding="utf-8")


def schema_doc(rel: str, props: dict[str, Any], description: str = "first") -> dict[str, Any]:
    return {
        "$schema": DRAFT,
        "$id": f"ticket-create/{rel}",
        "type": "object",
        "description": description,
        "properties": props,
        "required": sorted(props),
        "additionalProperties": False,
    }


def make_tree(root: Path) -> tuple[Path, Path]:
    """Schemas cli/a, cli/b, hooks/h and audit (a refers to defs.json), a golden for each."""
    schemas = root / "schemas"
    write(
        schemas / "defs.json",
        {
            "$schema": DRAFT,
            "$id": "ticket-create/defs.json",
            "$defs": {"n": {"type": "integer", "description": "first"}},
        },
    )
    write(
        schemas / "cli" / "a.json",
        schema_doc("cli/a.json", {"n": {"$ref": "../defs.json#/$defs/n"}}),
    )
    write(schemas / "cli" / "b.json", schema_doc("cli/b.json", {"n": {"type": "integer"}}))
    write(schemas / "hooks" / "h.json", schema_doc("hooks/h.json", {"n": {"type": "integer"}}))
    write(schemas / "audit.json", schema_doc("audit.json", {"n": {"type": "integer"}}))
    goldens = root / "golden"
    for kind, name in (("cli", "a"), ("cli", "b"), ("hooks", "h"), ("records", "audit")):
        write_golden(goldens / kind / name / "x.json", {"n": 1})
    golden.write_manifest(schemas, goldens)
    return schemas, goldens


@pytest.fixture
def tree(tmp_path: Path) -> tuple[Path, Path]:
    return make_tree(tmp_path)


def problems_of(tree: tuple[Path, Path], pending: dict[str, int] | None = None) -> list[str]:
    schemas, goldens = tree
    return golden.check_tree(schemas, goldens, pending or {})


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def test_a_consistent_tree_has_no_problems(tree: tuple[Path, Path]) -> None:
    assert problems_of(tree) == []


def test_every_kind_maps_to_its_schema_file(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    found = {golden.schema_for(p, goldens) for p in golden.golden_files(goldens)}
    assert found == {"cli/a.json", "cli/b.json", "hooks/h.json", "audit.json"}
    assert golden.schema_files(schemas) == sorted(found)


def test_a_golden_that_fails_its_schema_is_a_problem(tree: tuple[Path, Path]) -> None:
    _, goldens = tree
    write(goldens / "cli" / "a" / "x.json", {"n": "one"})
    assert any("fails cli/a.json" in p for p in problems_of(tree))


def test_a_golden_with_an_extra_member_is_a_problem(tree: tuple[Path, Path]) -> None:
    _, goldens = tree
    write(goldens / "hooks" / "h" / "x.json", {"n": 1, "title": "model text"})
    assert any("fails hooks/h.json" in p for p in problems_of(tree))


def test_a_golden_that_is_not_json_is_a_problem(tree: tuple[Path, Path]) -> None:
    _, goldens = tree
    (goldens / "cli" / "a" / "x.json").write_text("{", encoding="utf-8")
    assert any("not JSON" in p for p in problems_of(tree))


def test_a_schema_change_without_a_golden_update_is_a_problem(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    write(schemas / "cli" / "b.json", schema_doc("cli/b.json", {"n": {"type": "integer"}}, "two"))
    assert any("cli/b.json: the schema" in p and "changed since" in p for p in problems_of(tree))
    golden.write_manifest(schemas, goldens)
    assert problems_of(tree) == []


def test_a_change_in_a_referenced_file_is_a_problem(tree: tuple[Path, Path]) -> None:
    schemas, _ = tree
    doc = read(schemas / "defs.json")
    doc["$defs"]["n"]["description"] = "second"
    write(schemas / "defs.json", doc)
    problems = problems_of(tree)
    assert any("cli/a.json: the schema" in p for p in problems)
    assert not any("cli/b.json" in p for p in problems)


def test_formatting_alone_is_not_a_schema_change(tree: tuple[Path, Path]) -> None:
    schemas, _ = tree
    path = schemas / "cli" / "a.json"
    path.write_text(json.dumps(read(path), indent=4, sort_keys=True) + "\n", encoding="utf-8")
    assert problems_of(tree) == []


def test_a_schema_with_no_golden_and_no_pending_entry_is_a_problem(
    tree: tuple[Path, Path],
) -> None:
    schemas, _ = tree
    write(schemas / "cli" / "c.json", schema_doc("cli/c.json", {"n": {"type": "integer"}}))
    assert any("cli/c.json: no golden file" in p for p in problems_of(tree))
    assert problems_of(tree, {"cli/c.json": 9}) == []


def test_a_stale_or_unknown_pending_entry_is_a_problem(tree: tuple[Path, Path]) -> None:
    problems = problems_of(tree, {"cli/a.json": 5, "cli/nosuch.json": 5})
    assert any("cli/a.json: has a golden file; remove it from PENDING" in p for p in problems)
    assert any("cli/nosuch.json: listed in PENDING but no such schema" in p for p in problems)


def test_a_golden_outside_the_layout_or_without_a_schema_is_a_problem(
    tree: tuple[Path, Path],
) -> None:
    _, goldens = tree
    write(goldens / "cli" / "nosuch" / "x.json", {})
    write(goldens / "stray.json", {})
    write(goldens / "records" / "config" / "x.json", {})
    problems = problems_of(tree)
    assert any("no schema cli/nosuch.json" in p for p in problems)
    assert any("outside the layout" in p for p in problems)
    assert any("outside the layout" in p and "records/config" in p for p in problems)


def test_a_manifest_entry_without_a_golden_is_a_problem(tree: tuple[Path, Path]) -> None:
    _, goldens = tree
    manifest = read(goldens / golden.MANIFEST)
    manifest["cli/ghost.json"] = "0" * 64
    write(goldens / golden.MANIFEST, manifest)
    assert any(
        "cli/ghost.json: in MANIFEST.json but has no golden file" in p for p in problems_of(tree)
    )


@pytest.mark.parametrize("name", ["README.md", "x.JSON", "Upper.json", "a_b.json", "notes.txt"])
def test_a_stray_file_under_the_golden_tree_is_a_problem(
    tree: tuple[Path, Path], name: str
) -> None:
    _, goldens = tree
    (goldens / "cli" / "a" / name).write_text("x", encoding="utf-8")
    assert any(name in p and "not a golden file name" in p for p in problems_of(tree))


def test_the_manifest_and_well_named_goldens_are_not_stray(tree: tuple[Path, Path]) -> None:
    _, goldens = tree
    assert golden.stray_files(goldens) == []


# --- assert_golden ----------------------------------------------------------------------------


def test_assert_golden_accepts_the_golden_output(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    golden.assert_golden("cli", "a", "x", {"n": 1}, schemas=schemas, golden_dir=goldens)
    golden.assert_golden("records", "audit", "x", {"n": 1}, schemas=schemas, golden_dir=goldens)


def test_assert_golden_rejects_a_golden_with_reordered_keys(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    write(schemas / "cli" / "two.json", schema_doc("cli/two.json", {"a": {}, "b": {}}))
    write_golden(goldens / "cli" / "two" / "x.json", {"b": 2, "a": 1})
    with pytest.raises(AssertionError, match="differs"):
        golden.assert_golden(
            "cli", "two", "x", {"a": 1, "b": 2}, schemas=schemas, golden_dir=goldens
        )


def test_assert_golden_rejects_a_golden_that_is_not_indented_json(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    (goldens / "cli" / "a" / "x.json").write_text('{"n": 1}\n', encoding="utf-8")
    with pytest.raises(AssertionError, match="differs"):
        golden.assert_golden("cli", "a", "x", {"n": 1}, schemas=schemas, golden_dir=goldens)
    (goldens / "cli" / "a" / "x.json").write_text('{\n  "n": 1\n}', encoding="utf-8")
    with pytest.raises(AssertionError, match="differs"):
        golden.assert_golden("cli", "a", "x", {"n": 1}, schemas=schemas, golden_dir=goldens)


def test_assert_golden_rejects_output_that_violates_the_schema(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    with pytest.raises(ValidationError):
        golden.assert_golden("cli", "a", "x", {"n": "1"}, schemas=schemas, golden_dir=goldens)


def test_assert_golden_rejects_a_changed_output(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    with pytest.raises(AssertionError, match="differs"):
        golden.assert_golden("cli", "a", "x", {"n": 2}, schemas=schemas, golden_dir=goldens)


def test_assert_golden_names_a_missing_golden_file(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    with pytest.raises(AssertionError, match="missing golden file.*TICKET_CREATE_UPDATE_GOLDEN"):
        golden.assert_golden("cli", "a", "new-case", {"n": 1}, schemas=schemas, golden_dir=goldens)


def test_assert_golden_rejects_a_value_json_cannot_hold(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    with pytest.raises(ValueError):
        golden.assert_golden(
            "cli", "a", "x", {"n": float("nan")}, schemas=schemas, golden_dir=goldens
        )


@pytest.mark.parametrize(
    ("kind", "name", "case"),
    [
        ("cli", "../x", "a"),
        ("cli", "a", "A b"),
        ("cli", "a", ""),
        ("nope", "a", "a"),
        ("records", "config", "a"),
        ("records", "defs", "a"),
    ],
)
def test_golden_names_are_restricted(kind: str, name: str, case: str) -> None:
    with pytest.raises(ValueError):
        golden.assert_golden(kind, name, case, {})


def test_golden_comparison_is_type_strict(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    write(schemas / "cli" / "any.json", schema_doc("cli/any.json", {"v": {}}))
    for in_file, actual in (("true", 1), ("1", True), ("1.0", 1), ("1", 1.0)):
        (goldens / "cli" / "any").mkdir(exist_ok=True)
        (goldens / "cli" / "any" / "x.json").write_text(
            '{\n  "v": ' + in_file + "\n}\n", encoding="utf-8"
        )
        with pytest.raises(AssertionError, match="differs"):
            golden.assert_golden(
                "cli", "any", "x", {"v": actual}, schemas=schemas, golden_dir=goldens
            )


def test_assert_golden_rejects_an_integer_written_as_a_float(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    (goldens / "cli" / "a" / "x.json").write_text('{"n": 1.0}', encoding="utf-8")
    with pytest.raises(AssertionError, match="differs"):
        golden.assert_golden("cli", "a", "x", {"n": 1}, schemas=schemas, golden_dir=goldens)


def test_the_file_is_written_as_two_space_json_with_a_newline_and_no_ascii_escapes(
    tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    schemas, goldens = tree
    write(
        schemas / "cli" / "u.json",
        schema_doc("cli/u.json", {"s": {"type": "string"}}),
    )
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    golden.assert_golden("cli", "u", "x", {"s": "café"}, schemas=schemas, golden_dir=goldens)
    text = (goldens / "cli" / "u" / "x.json").read_text(encoding="utf-8")
    assert text == '{\n  "s": "café"\n}\n'


# --- update mode ------------------------------------------------------------------------------


def test_update_mode_writes_the_file_and_its_manifest_entry(
    tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    schemas, goldens = tree
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    golden.assert_golden("cli", "a", "second", {"n": 7}, schemas=schemas, golden_dir=goldens)
    monkeypatch.delenv(golden.UPDATE_ENV)
    assert read(goldens / "cli" / "a" / "second.json") == {"n": 7}
    assert problems_of(tree) == []
    golden.assert_golden("cli", "a", "second", {"n": 7}, schemas=schemas, golden_dir=goldens)


def test_update_mode_still_checks_the_schema_and_writes_nothing_when_it_fails(
    tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    schemas, goldens = tree
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    with pytest.raises(ValidationError):
        golden.assert_golden("cli", "a", "bad", {"n": "x"}, schemas=schemas, golden_dir=goldens)
    assert not (goldens / "cli" / "a" / "bad.json").exists()


def test_updating_one_schema_does_not_bless_the_stale_digest_of_another(
    tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    schemas, goldens = tree
    for name in ("a", "b"):
        path = schemas / "cli" / f"{name}.json"
        doc = read(path)
        doc["description"] = "second"
        write(path, doc)
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    golden.assert_golden("cli", "a", "x", {"n": 1}, schemas=schemas, golden_dir=goldens)
    monkeypatch.delenv(golden.UPDATE_ENV)
    problems = problems_of(tree)
    assert len(problems) == 1 and problems[0].startswith("cli/b.json: the schema")
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    golden.assert_golden("cli", "b", "x", {"n": 1}, schemas=schemas, golden_dir=goldens)
    monkeypatch.delenv(golden.UPDATE_ENV)
    assert problems_of(tree) == []


def test_a_partial_update_run_does_not_bless_the_schema_digest(
    tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``-k`` run rewrites some goldens of a schema; the rest still await review."""
    schemas, goldens = tree
    write_golden(goldens / "cli" / "a" / "y.json", {"n": 2})
    golden.write_manifest(schemas, goldens)
    path = schemas / "cli" / "a.json"
    doc = read(path)
    doc["description"] = "second"
    write(path, doc)
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    golden.assert_golden("cli", "a", "x", {"n": 1}, schemas=schemas, golden_dir=goldens)
    monkeypatch.delenv(golden.UPDATE_ENV)
    assert any("cli/a.json: the schema" in p for p in problems_of(tree))
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    golden.assert_golden("cli", "a", "y", {"n": 2}, schemas=schemas, golden_dir=goldens)
    monkeypatch.delenv(golden.UPDATE_ENV)
    assert problems_of(tree) == []


def test_an_update_run_that_leaves_an_orphan_golden_does_not_bless_the_digest(
    tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    schemas, goldens = tree
    write_golden(goldens / "cli" / "a" / "orphan.json", {"n": 9})
    path = schemas / "cli" / "a.json"
    doc = read(path)
    doc["description"] = "second"
    write(path, doc)
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    golden.assert_golden("cli", "a", "x", {"n": 1}, schemas=schemas, golden_dir=goldens)
    monkeypatch.delenv(golden.UPDATE_ENV)
    assert any("cli/a.json: the schema" in p for p in problems_of(tree))


# --- orphan goldens ---------------------------------------------------------------------------


def test_a_golden_no_case_renders_is_reported_and_so_is_a_case_with_no_golden(
    tree: tuple[Path, Path],
) -> None:
    _, goldens = tree
    expected = {"cli/a/x.json", "cli/b/x.json", "hooks/h/x.json", "records/audit/x.json"}
    assert golden.case_drift(expected, goldens) == []
    write_golden(goldens / "cli" / "a" / "old.json", {"n": 1})
    drift = golden.case_drift(expected, goldens)
    assert len(drift) == 1 and "cli/a/old.json" in drift[0] and "orphan" in drift[0]
    drift = golden.case_drift(expected | {"cli/a/new.json"}, goldens)
    assert any("cli/a/new.json" in p and "no golden file" in p for p in drift)


# --- parsing and references -------------------------------------------------------------------


def test_a_golden_with_a_duplicate_key_is_a_problem(tree: tuple[Path, Path]) -> None:
    _, goldens = tree
    (goldens / "cli" / "a" / "x.json").write_text('{"n": 1, "n": 2}', encoding="utf-8")
    assert any("duplicate" in p for p in problems_of(tree))


def test_a_schema_with_a_duplicate_key_is_refused() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        golden.loads('{"a": 1, "a": 2}')


def test_only_real_ref_values_are_followed(tree: tuple[Path, Path]) -> None:
    """A ``$ref`` inside ``const``, ``default``, ``enum`` or ``examples`` is not a reference."""
    schemas, _ = tree
    for keyword in ("const", "default", "enum", "examples"):
        value = [{"$ref": "nosuch.json"}] if keyword in ("enum", "examples") else {"$ref": "x"}
        doc = schema_doc("cli/b.json", {"n": {"type": "integer"}})
        doc["properties"]["n"][keyword] = value
        write(schemas / "cli" / "b.json", doc)
        assert len(golden.digest("cli/b.json", schemas)) == 64


def test_a_ref_under_a_property_named_like_a_data_keyword_is_followed() -> None:
    doc = {
        "properties": {"default": {"$ref": "a.json"}, "enum": {"$ref": "b.json"}},
        "$defs": {"const": {"$ref": "c.json"}},
        "default": {"$ref": "skipped.json"},
        "examples": [{"$ref": "skipped.json"}],
    }
    assert sorted(golden._ref_values(doc)) == ["a.json", "b.json", "c.json"]


def test_a_reference_to_a_missing_file_is_a_clear_problem(tree: tuple[Path, Path]) -> None:
    schemas, _ = tree
    write(
        schemas / "cli" / "a.json",
        schema_doc("cli/a.json", {"n": {"$ref": "../gone.json#/$defs/n"}}),
    )
    with pytest.raises(ValueError, match=r"cli/a\.json.*gone\.json"):
        golden.digest("cli/a.json", schemas)
    assert any("gone.json" in p and "cli/a.json" in p for p in problems_of(tree))


def test_the_digest_covers_the_path_of_a_referenced_file_not_just_its_name(
    tree: tuple[Path, Path],
) -> None:
    schemas, _ = tree
    before = golden.digest("cli/a.json", schemas)
    doc = read(schemas / "defs.json")
    write(schemas / "sub" / "defs.json", doc)
    write(
        schemas / "cli" / "a.json",
        schema_doc("cli/a.json", {"n": {"$ref": "../sub/defs.json#/$defs/n"}}),
    )
    assert golden.digest("cli/a.json", schemas) != before


@pytest.mark.parametrize("name", ["CI", "GITHUB_ACTIONS", "GITLAB_CI"])
def test_update_mode_is_refused_when_a_ci_variable_is_set_even_empty(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    for var in golden.CI_VARS:
        monkeypatch.delenv(var, raising=False)
    assert golden.updating() is True
    monkeypatch.setenv(name, "")
    with pytest.raises(RuntimeError, match=name):
        golden.updating()
    monkeypatch.delenv(golden.UPDATE_ENV)
    monkeypatch.setenv(name, "true")
    assert golden.updating() is False  # CI alone is fine: it only compares


@pytest.mark.parametrize("value", ["0", "", "true", "yes"])
def test_only_the_value_one_turns_update_mode_on(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(golden.UPDATE_ENV, value)
    assert golden.updating() is False


def test_assert_golden_does_not_write_in_ci(
    tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    schemas, goldens = tree
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    monkeypatch.setenv("CI", "1")
    with pytest.raises(RuntimeError):
        golden.assert_golden("cli", "a", "new", {"n": 1}, schemas=schemas, golden_dir=goldens)
    assert not (goldens / "cli" / "a" / "new.json").exists()


def test_the_make_target_and_the_python_guard_refuse_the_same_variables() -> None:
    makefile = (golden.ROOT / "Makefile").read_text(encoding="utf-8")
    assert "golden-update:" in makefile
    assert f"{golden.UPDATE_ENV}=1" in makefile
    guard = [line for line in makefile.splitlines() if line.lstrip().startswith("@test -z")]
    assert len(guard) == 1
    refused = re.findall(r"\$\$\{(\w+)\+x\}", guard[0])
    assert refused == list(golden.CI_VARS)
    assert '$$CI"' not in guard[0]  # the plain form treats an empty value as unset


# --- the repository's own tree ------------------------------------------------------------------


def test_the_pending_list_names_real_schemas_and_an_owner() -> None:
    assert set(golden.PENDING) <= set(golden.schema_files())
    assert all(isinstance(n, int) and n > 0 for n in golden.PENDING.values())
