"""The pinned sibling schemas, the recorded samples and the scenario writer agree."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

from tests import support

# sample file -> pinned schema it must validate against
SAMPLE_SCHEMAS = {
    ("ticketctl", "create-dry-run"): "ticketctl/cli/plan.json",
    ("ticketctl", "create-ok"): "ticketctl/cli/result.json",
    ("ticketctl", "search-basic"): "ticketctl/cli/search.json",
    ("ticketctl", "get-single"): "ticketctl/cli/get.json",
    ("ticketctl", "sites-resolve-project"): "ticketctl/cli/sites-resolve.json",
    ("ticketctl", "sprints-list"): "ticketctl/cli/sprints-list.json",
    ("ticketctl", "sprint-add-ok"): "ticketctl/cli/sprint-add.json",
    ("ticketctl", "error-unavailable"): "ticketctl/cli/error.json",
    ("agent-spawn", "launch-done"): "agent-spawn/cli/launch.json",
    ("agent-spawn", "error-lower-refused"): "agent-spawn/cli/error.json",
    ("agent-spawn", "list-empty"): "agent-spawn/cli/list.json",
}


def test_every_pinned_schema_is_valid_and_resolves_its_refs() -> None:
    for path in sorted(support.SCHEMAS.rglob("*.json")):
        if path.name == "PINS.json":
            continue
        doc = json.loads(path.read_text())
        Draft202012Validator.check_schema(doc)
        ref = path.relative_to(support.SCHEMAS).as_posix()
        assert doc["$id"] == ref, f"{ref}: $id must equal its pinned path"
        support.validator(ref)  # resolvable


def test_pins_record_a_version_for_each_sibling() -> None:
    pins = support.pins()
    assert set(pins) == set(support.TOOLS)
    for tool, version in pins.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), (tool, version)


@pytest.mark.parametrize(("tool", "name"), sorted(SAMPLE_SCHEMAS))
def test_sample_validates_against_pinned_schema(tool: str, name: str) -> None:
    support.validate(SAMPLE_SCHEMAS[(tool, name)], support.load_sample(tool, name))


def test_every_sample_file_is_covered() -> None:
    on_disk = {(p.parent.name, p.stem) for p in support.SAMPLES.rglob("*.json")}
    assert on_disk == set(SAMPLE_SCHEMAS)


def test_pinned_schema_rejects_a_missing_required_key() -> None:
    sample = support.load_sample("ticketctl", "create-ok")
    del sample["key"]
    with pytest.raises(ValidationError):
        support.validate("ticketctl/cli/result.json", sample)


def test_ticketctl_create_schema_accepts_plan_and_result() -> None:
    support.validate("ticketctl/cli/create.json", support.load_sample("ticketctl", "create-ok"))
    support.validate(
        "ticketctl/cli/create.json", support.load_sample("ticketctl", "create-dry-run")
    )


# --- scenario writer: outputs must validate ---------------------------------


def test_scenario_rejects_output_that_violates_its_schema(tmp_path: Path) -> None:
    bad = support.load_sample("ticketctl", "create-ok")
    del bad["url"]
    with pytest.raises(ValidationError):
        support.Scenario(tmp_path).add(
            "ticketctl", stdout_json=bad, schema="ticketctl/cli/result.json"
        )


def test_scenario_rejects_json_output_without_a_schema(tmp_path: Path) -> None:
    with pytest.raises(support.ScenarioError):
        support.Scenario(tmp_path).add("ticketctl", stdout_json={"a": 1})


def test_scenario_rejects_schema_without_json_and_both_forms(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    with pytest.raises(support.ScenarioError):
        sc.add("ticketctl", schema="ticketctl/cli/result.json")
    with pytest.raises(support.ScenarioError):
        sc.add("ticketctl", stdout="x", stdout_json={}, schema="ticketctl/cli/result.json")


def test_scenario_rejects_unknown_tool_and_unknown_schema(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    with pytest.raises(support.ScenarioError):
        sc.add("wtctl", exit=1)
    with pytest.raises(Exception):  # noqa: B017 - an unresolvable schema name must not pass
        sc.add("ticketctl", stdout_json={}, schema="ticketctl/cli/nope.json")


def test_hand_written_scenario_file_with_bad_payload_fails_validation(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(
        json.dumps(
            {
                "ticketctl": [
                    {"stdout_json": {"nope": 1}, "schema": "ticketctl/cli/result.json"},
                ]
            }
        )
    )
    with pytest.raises(ValidationError):
        support.validate_scenario_file(path)


def test_written_scenario_file_validates(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    for (tool, name), schema in sorted(SAMPLE_SCHEMAS.items()):
        sc.add(tool, stdout_json=support.load_sample(tool, name), schema=schema, times=None)
    support.validate_scenario_file(sc.path)
