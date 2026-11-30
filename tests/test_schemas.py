"""The schema files are valid draft 2020-12 and every pattern runs in Python's ``re`` (#7).

CI also runs ``check-jsonschema --check-metaschema`` (awkit-ci's ``schemas`` job, pinned there).
These tests run the metaschema through ``jsonschema`` and check what that job cannot see: that a
pattern compiles in Python's ``re`` (the engine ``jsonschema`` uses to evaluate ``pattern``), so a
pattern that only an ECMAScript or PCRE engine accepts fails here, not on the first document. The
CI job accepts the ``\\p{L}`` patterns listed in ``KNOWN_BAD_PATTERN`` (the metaschema only asks
for a string), so the ``re`` check below is the real guard for them, not a copy of CI.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from tests import golden

DRAFT = "https://json-schema.org/draft/2020-12/schema"
FILES = sorted(p.relative_to(golden.SCHEMAS).as_posix() for p in golden.SCHEMAS.rglob("*.json"))

# Files with a pattern Python's ``re`` rejects (``\p{L}``, ``\p{N}`` in ``type_name``), with the
# exact JSON pointers of the bad patterns, until the slot validator replaces them with
# ``[^\W_]``. Remove the entries in that change: a file that no longer fails is reported as
# stale, so the list can only shrink.
# TODO(#16): remove both entries when type_name stops using \p{...}.
KNOWN_BAD_PATTERN: dict[str, frozenset[str]] = {
    "defs.json": frozenset({"/$defs/type_name/pattern"}),
    "config.json": frozenset({"/$defs/type_name/pattern"}),
}

# Subtrees that hold data, not schema: a ``pattern`` key inside them is not a pattern.
_DATA_KEYWORDS = frozenset({"const", "enum", "default", "examples"})

# Keywords whose value maps a user-chosen name to a schema (the names are not keywords).
_NAME_MAPS = frozenset({"properties", "$defs", "definitions", "patternProperties"})


def load(rel: str) -> Any:
    return json.loads((golden.SCHEMAS / rel).read_text(encoding="utf-8"))


def patterns(node: Any, where: str = "") -> list[tuple[str, str]]:
    """Every ``pattern`` value and ``patternProperties`` key, with its JSON pointer."""
    found: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _DATA_KEYWORDS:
                continue
            if key == "pattern" and isinstance(value, str):
                found.append((f"{where}/pattern", value))
            if key == "patternProperties" and isinstance(value, dict):
                found.extend((f"{where}/patternProperties/{k}", k) for k in value)
            if key in _NAME_MAPS and isinstance(value, dict):
                for name, sub in value.items():
                    found.extend(patterns(sub, f"{where}/{key}/{name}"))
            else:
                found.extend(patterns(value, f"{where}/{key}"))
    elif isinstance(node, list):
        for i, item in enumerate(node):
            found.extend(patterns(item, f"{where}/{i}"))
    return found


def runs(pattern: str) -> bool:
    try:
        re.search(pattern, "")
    except re.error:
        return False
    return True


def test_the_schema_files_are_found() -> None:
    assert {"defs.json", "config.json", "audit.json", "log.json", "artifact.json"} <= set(FILES)
    assert "cli/error.json" in FILES and "hooks/post-create.json" in FILES


@pytest.mark.parametrize("rel", FILES)
def test_the_draft_is_2020_12_and_the_id_matches_the_path(rel: str) -> None:
    doc = load(rel)
    assert doc["$schema"] == DRAFT
    assert doc["$id"] == f"ticket-create/{rel}"


def without_known_bad(doc: Any, pointers: frozenset[str]) -> Any:
    """A deep copy with the keyword at each JSON pointer replaced by a compilable placeholder."""
    copy = json.loads(json.dumps(doc))
    for pointer in pointers:
        *parents, last = pointer.split("/")[1:]
        node = copy
        for part in parents:
            node = node[int(part)] if isinstance(node, list) else node[part]
        node[last] = ".*"
    return copy


@pytest.mark.parametrize("rel", FILES)
def test_every_schema_passes_the_metaschema(rel: str) -> None:
    """Whether the metaschema check rejects the patterns in ``KNOWN_BAD_PATTERN`` is a property of
    the library version (CI's pinned check-jsonschema accepts them), and the ``re`` test below is
    their guard. Those exact patterns are replaced; every other keyword is still checked."""
    doc = without_known_bad(load(rel), KNOWN_BAD_PATTERN.get(rel, frozenset()))
    Draft202012Validator.check_schema(doc)


def test_a_known_bad_file_is_still_checked_for_other_violations() -> None:
    doc = load("defs.json")
    doc["$defs"]["type_name"]["minLength"] = "x"
    cleaned = without_known_bad(doc, KNOWN_BAD_PATTERN["defs.json"])
    assert cleaned["$defs"]["type_name"]["pattern"] == ".*"
    with pytest.raises(SchemaError):
        Draft202012Validator.check_schema(cleaned)


@pytest.mark.parametrize("rel", FILES)
def test_every_pattern_runs_in_python_re(rel: str) -> None:
    bad = {ptr for ptr, pat in patterns(load(rel)) if not runs(pat)}
    if rel in KNOWN_BAD_PATTERN:
        assert bad, f"{rel} has no failing pattern left: remove it from KNOWN_BAD_PATTERN"
        assert bad == KNOWN_BAD_PATTERN[rel]
    else:
        assert bad == set()


def test_the_pattern_walk_sees_nested_and_named_patterns() -> None:
    doc = {
        "properties": {"pattern": {"type": "string"}, "x": {"pattern": "^a$"}},
        "$defs": {"y": {"items": {"pattern": "["}}},
        "patternProperties": {"^k+$": {}},
        "const": {"pattern": "["},
        "default": {"pattern": "["},
        "examples": [{"pattern": "["}],
        "enum": [{"pattern": "["}],
    }
    found = dict(patterns(doc))
    assert found == {
        "/properties/x/pattern": "^a$",
        "/$defs/y/items/pattern": "[",
        "/patternProperties/^k+$": "^k+$",
    }
    assert runs("^a$") and not runs("[") and not runs(r"^\p{L}$")


def test_a_pattern_that_only_another_engine_accepts_is_caught() -> None:
    for pattern in (r"^\p{L}+$", r"(?<n>a)", r"\h", r"(?<=a+)b"):
        assert not runs(pattern)


def test_the_draft_object_has_no_run_token() -> None:
    defs = load("defs.json")["$defs"]
    for name in ("draft", "draft_summary"):
        assert "run_token" not in defs[name]["properties"], name
        assert "run_token" not in defs[name]["required"], name
        assert defs[name]["additionalProperties"] is False
    show = load("cli/show.json")
    assert show["properties"]["draft"] == {"$ref": "../defs.json#/$defs/draft"}


def test_no_command_or_hook_schema_mentions_the_run_token() -> None:
    for rel in FILES:
        if rel.startswith(("cli/", "hooks/")) or rel in ("audit.json", "log.json"):
            assert "run_token" not in (golden.SCHEMAS / rel).read_text(encoding="utf-8"), rel


def test_every_object_schema_in_cli_and_hooks_is_closed() -> None:
    def walk(node: Any, rel: str, where: str) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                assert node.get("additionalProperties") is False, f"{rel}{where}"
            for key, value in node.items():
                if key in _NAME_MAPS and isinstance(value, dict):
                    for name, sub in value.items():
                        walk(sub, rel, f"{where}/{key}/{name}")
                else:
                    walk(value, rel, f"{where}/{key}")
        elif isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, rel, f"{where}/{i}")

    for rel in FILES:
        if rel.startswith(("cli/", "hooks/")) or rel in ("audit.json", "log.json"):
            walk(load(rel), rel, "")
