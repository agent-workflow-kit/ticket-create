"""The pinned sibling schemas, the recorded samples and the scenario writer agree."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError
from referencing.exceptions import NoSuchResource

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
    ("ticketctl", "get-fields"): "ticketctl/cli/get.json",
    ("ticketctl", "sprints-show"): "ticketctl/cli/sprints-show.json",
    ("ticketctl", "sites-list"): "ticketctl/cli/sites.json",
    ("ticketctl", "validate-probe"): "ticketctl/cli/validate.json",
    ("ticketctl", "create-reused"): "ticketctl/cli/result.json",
    ("ticketctl", "link-add-dry-run"): "ticketctl/cli/link-add.json",
    ("ticketctl", "link-add-unchanged-dry-run"): "ticketctl/cli/link-add.json",
    ("ticketctl", "link-add-ok"): "ticketctl/cli/link-add.json",
    ("ticketctl", "link-add-unchanged"): "ticketctl/cli/link-add.json",
    ("ticketctl", "error-link-type-unknown"): "ticketctl/cli/error.json",
    ("ticketctl", "error-ambiguous-site"): "ticketctl/cli/error.json",
    ("ticketctl", "error-already-exists"): "ticketctl/cli/error.json",
    ("agent-spawn", "launch-done"): "agent-spawn/cli/launch.json",
    ("agent-spawn", "error-lower-refused"): "agent-spawn/cli/error.json",
    ("agent-spawn", "list-empty"): "agent-spawn/cli/list.json",
    ("agent-spawn", "teardown-ok"): "agent-spawn/cli/teardown.json",
    ("agent-spawn", "error-not-found"): "agent-spawn/cli/error.json",
}

# the exit code each error sample is printed with (the others print with exit 0)
SAMPLE_EXITS = {
    ("ticketctl", "error-unavailable"): 12,
    ("ticketctl", "error-ambiguous-site"): 21,
    ("ticketctl", "error-already-exists"): 20,
    ("ticketctl", "error-link-type-unknown"): 22,
    ("agent-spawn", "error-lower-refused"): 20,
    ("agent-spawn", "error-not-found"): 10,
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
    assert set(pins) == set(support.PINNED_SIBLINGS)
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
    with pytest.raises(NoSuchResource):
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
        sc.add(
            tool,
            exit=SAMPLE_EXITS.get((tool, name), 0),
            stdout_json=support.load_sample(tool, name),
            schema=schema,
            times=None,
        )
    support.validate_scenario_file(sc.path)


# --- exit code and schema must not contradict each other ----------------------------


def _entry(schema: str, exit: int) -> dict[str, object]:
    return {"exit": exit, "stdout_json": {}, "schema": schema}


def _rejected(schema: str, exit: int) -> bool:
    try:
        support.check_entry(_entry(schema, exit))
    except support.ScenarioError:
        return True
    except ValidationError:
        return False  # got past the exit rule; the empty payload fails the schema instead
    return False


@pytest.mark.parametrize("exit", [1, 2, 10, 11, 12, 13, 20, 21, 22, 130])
def test_ticketctl_success_schemas_need_exit_zero(exit: int) -> None:
    assert _rejected("ticketctl/cli/result.json", exit)
    assert _rejected("ticketctl/cli/plan.json", exit)


def test_ticketctl_error_envelope_needs_a_non_zero_exit() -> None:
    assert _rejected("ticketctl/cli/error.json", 0)
    assert not _rejected("ticketctl/cli/error.json", 12)
    assert not _rejected("ticketctl/cli/result.json", 0)


def test_ticketctl_interrupt_prints_no_envelope() -> None:
    assert _rejected("ticketctl/cli/error.json", 130)


@pytest.mark.parametrize("exit", [0, 14, 15, 16, 17, 18, 22])
def test_agent_spawn_error_envelope_is_never_printed_for_success_or_wait_outcomes(
    exit: int,
) -> None:
    assert _rejected("agent-spawn/cli/error.json", exit)


@pytest.mark.parametrize("exit", [1, 2, 10, 11, 12, 13, 20, 21])
def test_agent_spawn_error_envelope_is_allowed_for_the_documented_exits(exit: int) -> None:
    assert not _rejected("agent-spawn/cli/error.json", exit)


@pytest.mark.parametrize("exit", [130, 143])
def test_agent_spawn_error_envelope_is_rejected_for_undocumented_and_signal_exits(
    exit: int,
) -> None:
    assert _rejected("agent-spawn/cli/error.json", exit)


@pytest.mark.parametrize("exit", [1, 2, 10, 20, 21, 130, 143])
def test_agent_spawn_result_object_is_rejected_for_failure_exits(exit: int) -> None:
    assert _rejected("agent-spawn/cli/launch.json", exit)
    assert _rejected("agent-spawn/cli/resume.json", exit)


@pytest.mark.parametrize("exit", [0, 11, 12, 13, 14, 15, 16, 17, 18, 22])
def test_agent_spawn_result_object_is_allowed_for_documented_exits(exit: int) -> None:
    assert not _rejected("agent-spawn/cli/launch.json", exit)


def test_agent_spawn_read_commands_need_exit_zero_and_dry_run_zero_or_twenty() -> None:
    assert _rejected("agent-spawn/cli/list.json", 12)
    assert not _rejected("agent-spawn/cli/list.json", 0)
    assert not _rejected("agent-spawn/cli/launch-dry-run.json", 20)
    assert _rejected("agent-spawn/cli/launch-dry-run.json", 12)


def test_scenario_add_enforces_the_exit_rule(tmp_path: Path) -> None:
    sample = support.load_sample("ticketctl", "error-unavailable")
    with pytest.raises(support.ScenarioError):
        support.Scenario(tmp_path).add(
            "ticketctl", exit=0, stdout_json=sample, schema="ticketctl/cli/error.json"
        )
    support.Scenario(tmp_path).add(
        "ticketctl", exit=12, stdout_json=sample, schema="ticketctl/cli/error.json"
    )
