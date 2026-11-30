"""The golden-file harness catches what it promises (issue #7).

Every test builds its own small schema and golden tree under ``tmp_path``, so none of them
depends on the real schemas or on the goldens of this repository. The goldens themselves are
in ``test_golden_cases.py``.
"""

from __future__ import annotations

import json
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
    monkeypatch.delenv("CI", raising=False)


def write(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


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
        write(goldens / kind / name / "x.json", {"n": 1})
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


def test_assert_golden_ignores_key_order(tree: tuple[Path, Path]) -> None:
    schemas, goldens = tree
    write(goldens / "cli" / "a" / "x.json", {"n": 1})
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


def test_golden_comparison_is_type_strict() -> None:
    assert golden.canonical({"a": 1}) != golden.canonical({"a": True})
    assert golden.canonical({"a": 1}) != golden.canonical({"a": 1.0})
    assert golden.canonical({"a": 1, "b": 2}) == golden.canonical({"b": 2, "a": 1})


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


def test_update_mode_is_refused_when_ci_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(golden.UPDATE_ENV, "1")
    monkeypatch.setenv("CI", "")
    with pytest.raises(RuntimeError, match="CI"):
        golden.updating()
    monkeypatch.delenv("CI")
    assert golden.updating() is True
    monkeypatch.delenv(golden.UPDATE_ENV)
    monkeypatch.setenv("CI", "true")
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


def test_the_make_target_refuses_to_run_in_ci() -> None:
    makefile = (golden.ROOT / "Makefile").read_text(encoding="utf-8")
    assert "golden-update:" in makefile
    assert 'test -z "$$CI"' in makefile
    assert f"{golden.UPDATE_ENV}=1" in makefile


# --- the repository's own tree ------------------------------------------------------------------


def test_the_pending_list_names_real_schemas_and_an_owner() -> None:
    assert set(golden.PENDING) <= set(golden.schema_files())
    assert all(isinstance(n, int) and n > 0 for n in golden.PENDING.values())
