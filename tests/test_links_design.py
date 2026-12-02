"""The pins of the link design (D-38, issue #50).

Schemas, fixtures, the pinned ticketctl copies and the interface facts the code change has to
implement. No runtime code is tested here: the design adds none.

Every pin states a design fact. When the code change implements one, it removes the matching entry
of ``tests/links_design.py`` and turns the pin into a real test.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from tests import golden, links_design, support

ROOT = links_design.ROOT
INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
DESIGN = (ROOT / "docs" / "design.md").read_text(encoding="utf-8")
PLAN = (ROOT / "docs" / "plan.md").read_text(encoding="utf-8")
DEFS = json.loads((ROOT / "schemas" / "defs.json").read_text(encoding="utf-8"))["$defs"]

# The sha256 of the rows T1 to T19 of the Transitions table and of the six rows of the Gate table
# that existed before the link design, joined with newlines. The link design adds rows and changes
# none of these; a later change that has to edit one updates the digest on purpose.
T1_T19_SHA256 = "3c29fccdba0ce2649650757b39ea68ddd9a700854067a792041992c018bfec76"
GATE_ROWS_BEFORE_LINKS_SHA256 = "2caabf24b637de991e7259cf37623fd4eab23a4becd48709bbff151ece1287ba"


def sha(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


# --- the pinned ticketctl copies ----------------------------------------------------------------


def test_the_pinned_link_schemas_exist_and_are_the_pinned_release() -> None:
    assert support.pins()["ticketctl"] == "0.42.2"
    for name in ("link-add", "link-remove"):
        rel = f"ticketctl/cli/{name}.json"
        doc = support.load_schema(rel)
        assert doc["$id"] == rel
        assert doc["title"] == f"{name.replace('-', ' ')} --json"
        support.validator(rel)  # its refs resolve against the pinned defs


def test_the_two_link_schemas_differ_only_in_name_and_title() -> None:
    add = support.load_schema("ticketctl/cli/link-add.json")
    remove = support.load_schema("ticketctl/cli/link-remove.json")
    for doc in (add, remove):
        doc.pop("$id")
        doc.pop("title")
    assert add == remove
    assert [part["$ref"] for part in add["oneOf"]] == [
        "../defs.json#/$defs/result",
        "../defs.json#/$defs/plan",
    ]


def test_the_pinned_plan_names_the_link_actions_steps_and_hooks_the_design_relies_on() -> None:
    defs = support.load_schema("ticketctl/defs.json")["$defs"]
    assert set(links_design.TICKETCTL_LINK_ACTIONS) <= set(defs["action"]["enum"])
    assert set(links_design.TICKETCTL_LINK_STEP_KINDS) <= set(defs["step_kind"]["enum"])
    assert set(links_design.TICKETCTL_LINK_HOOKS) <= set(defs["hook_name"]["enum"])
    step = defs["step"]["properties"]
    assert set(step["direction"]["enum"]) == set(links_design.TICKETCTL_LINK_DIRECTIONS)
    assert {"link_type", "direction", "other", "link_id"} <= set(step)
    assert set(defs["link"]["properties"]["direction"]["enum"]) == {"inward", "outward"}


def test_a_link_add_plan_and_result_validate_and_a_missing_step_key_does_not() -> None:
    plan = support.load_sample("ticketctl", "link-add-dry-run")
    support.validate("ticketctl/cli/link-add.json", plan)
    assert [s["kind"] for s in plan["steps"]] == ["add_link"]
    assert plan["changes"][0]["name"] == "links"
    bad = copy.deepcopy(plan)
    del bad["plan_sha256"]
    assert not support.validator("ticketctl/cli/link-add.json").is_valid(bad)
    unchanged = support.load_sample("ticketctl", "link-add-unchanged-dry-run")
    assert unchanged["steps"] == [] and unchanged["changes"] == []


def test_an_unknown_link_type_is_exit_22_with_the_candidates() -> None:
    sample = support.load_sample("ticketctl", "error-link-type-unknown")
    support.validate("ticketctl/cli/error.json", sample)
    assert sample["error"]["reason"] == "invalid_value"
    assert sample["error"]["details"]["candidates"]


# --- the schemas the design adds ----------------------------------------------------------------

FIXTURE_SCHEMAS = {
    "cli": lambda name: f"cli/{name}.json",
    "hooks": lambda name: f"hooks/{name}.json",
    "records": lambda name: f"{name}.json",
}


def _fixtures() -> list[Path]:
    return sorted(p for p in links_design.FIXTURES.rglob("*.json"))


def _schema_of(path: Path) -> str:
    parts = path.relative_to(links_design.FIXTURES).parts
    if parts[0] == "artifact":
        return "artifact.json"
    return FIXTURE_SCHEMAS[parts[0]](parts[1])


@pytest.mark.parametrize(
    "path", _fixtures(), ids=lambda p: p.relative_to(links_design.FIXTURES).as_posix()
)
def test_every_link_fixture_validates_against_its_schema(path: Path) -> None:
    doc = golden.loads(path.read_text(encoding="utf-8"))
    golden.validator(_schema_of(path)).validate(doc)
    assert path.read_text(encoding="utf-8") == golden.render(doc)  # the form a golden has


def test_the_fixtures_are_exactly_the_goldens_the_code_change_promotes() -> None:
    names = {p.relative_to(links_design.FIXTURES).as_posix() for p in _fixtures()}
    assert names == set(links_design.GOLDENS_FOR_THE_CODE_CHANGE)
    on_disk = {p.relative_to(links_design.ROOT).as_posix() for p in golden.golden_files()}
    for target in links_design.GOLDENS_FOR_THE_CODE_CHANGE.values():
        assert target not in on_disk or not target.startswith("tests/golden/"), target


def _fixture(rel: str) -> Any:
    return golden.loads((links_design.FIXTURES / rel).read_text(encoding="utf-8"))


def test_the_artifact_fixture_carries_closed_links_and_the_old_shape_is_still_valid() -> None:
    check = golden.validator("artifact.json")
    art = _fixture("artifact/links.json")
    assert [set(link) for link in art["links"]] == [{"type", "direction", "other"}] * 2
    without = {k: v for k, v in art.items() if k != "links"}
    check.validate(without)  # links is optional: an artifact without it stays valid
    check.validate({**art, "links": []})


@pytest.mark.parametrize(
    "link",
    [
        {"type": "Blocks", "direction": "both", "other": "DEMO-1"},  # no such direction
        {"type": "Blocks", "direction": "outward"},  # all three are required
        {"type": "Blocks", "direction": "outward", "other": "demo-1"},  # upper case only
        {"type": "Blocks", "direction": "outward", "other": "https://t.example.test/browse/DEMO-1"},
        {"type": "Blocks", "direction": "outward", "other": "DEMO-1 "},
        {"type": "Blocks:x", "direction": "outward", "other": "DEMO-1"},  # no colon in a type
        {"type": "-Blocks", "direction": "outward", "other": "DEMO-1"},  # never a leading dash
        {"type": "", "direction": "outward", "other": "DEMO-1"},
        {"type": "Blocks", "direction": "outward", "other": "DEMO-1", "step": "done"},  # closed
        {"type": "Blocks", "direction": "Outward", "other": "DEMO-1"},
    ],
)
def test_an_artifact_link_outside_the_grammar_is_refused(link: dict[str, str]) -> None:
    art = _fixture("artifact/links.json")
    assert not golden.validator("artifact.json").is_valid({**art, "links": [link]})


def test_the_artifact_holds_at_most_five_links() -> None:
    art = _fixture("artifact/links.json")
    link = art["links"][0]
    check = golden.validator("artifact.json")
    check.validate({**art, "links": [link] * 5})
    assert not check.is_valid({**art, "links": [link] * 6})
    assert DEFS["links"]["maxItems"] == DEFS["draft_links"]["maxItems"] == 5
    assert "at most 5" in INTERFACE.split("## Link step")[1]


def test_the_other_key_grammar_is_the_parent_key_grammar() -> None:
    assert DEFS["link_other"]["pattern"] == DEFS["parent_key"]["pattern"]
    assert DEFS["link_type"]["$ref"] == "#/$defs/type_name"  # one rule for --type and a link type


def test_the_draft_status_and_override_enums_gain_the_new_words_after_the_old_ones() -> None:
    assert DEFS["status"]["enum"] == [
        "drafting",
        "ready",
        "failed",
        "abandoned",
        "created",
        "sprint_failed",
        "links_failed",
        "unknown",
    ]
    assert (
        "links_failed" in DEFS["status"]["enum"] and "links_failed" in DEFS["list_status"]["enum"]
    )
    assert "orphan" in DEFS["list_status"]["enum"]
    assert "links" in DEFS["overrides"]["items"]["enum"]
    assert DEFS["overrides"]["maxItems"] >= len(DEFS["overrides"]["items"]["enum"])
    assert "link" in DEFS["failure_detail"]["enum"]
    assert {"link_dry_run", "link_add"} <= set(DEFS["step"]["enum"])
    assert "link_cross_project" in DEFS["warning_code"]["anyOf"][0]["enum"]


def test_the_links_release_adds_words_only_and_the_pending_sets_name_them_all() -> None:
    assert links_design.PENDING_STATUSES <= set(DEFS["status"]["enum"])
    assert links_design.PENDING_OVERRIDES <= set(DEFS["overrides"]["items"]["enum"])
    assert links_design.PENDING_FAILURE_DETAILS <= set(DEFS["failure_detail"]["enum"])
    assert links_design.PENDING_STEPS <= set(DEFS["step"]["enum"])
    audit = json.loads((ROOT / "schemas" / "audit.json").read_text())
    assert links_design.PENDING_AUDIT_ACTIONS <= set(audit["properties"]["action"]["enum"])
    assert audit["properties"]["action"]["enum"][:3] == ["create", "sprint_add", "link_add"]
    assert links_design.PENDING_WARNING_CODES <= set(DEFS["warning_code"]["anyOf"][0]["enum"])


def test_the_new_members_are_optional_in_the_schemas_until_the_code_change_prints_them() -> None:
    for rel, members in (
        ("cli/create.json", {"link_step", "links"}),
        ("hooks/post-create.json", {"link_step", "link_counts"}),
    ):
        schema = golden.loads((ROOT / "schemas" / rel).read_text())
        assert members <= set(schema["properties"]), rel
        assert not members & set(schema["required"]), rel
    assert "links" in DEFS["draft"]["properties"] and "links" not in DEFS["draft"]["required"]
    assert "links" in DEFS["create_plan"]["properties"]
    assert "links" not in DEFS["create_plan"]["required"]


def test_the_old_hook_goldens_stay_valid_and_a_payload_never_carries_link_text() -> None:
    check = golden.validator("hooks/post-create.json")
    for path in sorted((golden.GOLDEN / "hooks" / "post-create").glob("*.json")):
        check.validate(json.loads(path.read_text()))
    done = _fixture("hooks/post-create/links-done.json")
    assert set(done) - set(
        json.loads((golden.GOLDEN / "hooks/post-create/created.json").read_text())
    ) == {"link_step", "link_counts"}
    for extra in ({"links": []}, {"link_type": "Blocks"}, {"other": "DEMO-1"}):
        assert not check.is_valid({**done, **extra})
    assert not check.is_valid({**done, "link_counts": {"total": 6, "done": 0}})
    assert not check.is_valid({**done, "link_step": "pending"})
    assert not check.is_valid({**done, "link_counts": {"total": 2}})


def test_an_audit_link_record_names_the_key_and_a_hash_never_the_type() -> None:
    check = golden.validator("audit.json")
    done = _fixture("records/audit/outcome-link-add-done.json")
    assert set(done["inputs"]["link"]) == {"n", "direction", "other", "type_sha256"}
    for bad_link in (
        {**done["inputs"]["link"], "type": "Blocks"},
        {k: v for k, v in done["inputs"]["link"].items() if k != "type_sha256"},
        {**done["inputs"]["link"], "other": "demo-1"},
        {**done["inputs"]["link"], "n": 6},
    ):
        assert not check.is_valid({**done, "inputs": {**done["inputs"], "link": bad_link}})
    assert not check.is_valid({**done, "action": "link_remove"})  # never called
    unknown = _fixture("records/audit/outcome-link-add-unknown.json")
    assert unknown["result"]["code"] is None  # an unknown record has no code


def test_the_create_result_names_the_links_done_in_a_partial_failure() -> None:
    partial = _fixture("cli/create/write-links-partial.json")
    assert [link["step"] for link in partial["links"]] == ["done", "failed", "pending"]
    assert partial["link_step"] == "failed" and partial["draft"]["status"] == "links_failed"
    assert partial["error"]["code"] == "partial"
    assert partial["error"]["details"]["step"] in {"link_dry_run", "link_add"}
    assert (
        "hook" not in partial["error"]["details"]
    )  # the schema names ticket-create's own hooks there


def test_a_link_plan_carries_no_provider_text_before_the_ticket_exists() -> None:
    plan = _fixture("cli/create/dry-run-links.json")["plan"]
    assert all(x["plan_sha256"] is None and x["phrase"] is None for x in plan["links"])
    after = _fixture("cli/create/write-created-links.json")["plan"]
    assert all(x["plan_sha256"] and x["phrase"] for x in after["links"])


# --- the interface: new rows pinned, old rows untouched ------------------------------------------


def _rows(prefix: str) -> list[str]:
    return [
        line for line in INTERFACE.splitlines() if re.fullmatch(rf"\| {prefix}[0-9]+ \|.*\|", line)
    ]


def _status_set(cell: str) -> frozenset[str]:
    return frozenset(re.findall(r"`(\w+)`", re.sub(r"\(from T10\)", "", cell)))


def test_the_existing_transition_rows_are_unchanged() -> None:
    rows = _rows("T")
    assert [r.split("|")[1].strip() for r in rows] == [f"T{n}" for n in range(1, 27)]
    assert sha(rows[:19]) == T1_T19_SHA256


def test_the_new_transition_rows_follow_t19_and_match_the_pinned_table() -> None:
    new = _rows("T")[19:]
    assert [r.split("|")[1].strip() for r in new] == list(links_design.PENDING_TRANSITIONS)
    for row in new:
        cells = [c.strip() for c in row.strip("|").split("|")]
        assert len(cells) == 5, row  # id, from, event, to, notes
        tid, src, _event, dst, _notes = cells
        sources, targets = links_design.PENDING_TRANSITIONS[tid]
        assert _status_set(src) == sources, tid
        words = _status_set(dst)
        assert (
            words & {"rest_status", "unknown"} if "unchanged" not in dst else {"unchanged"}
        ) == targets, tid
        assert sources <= (
            {"drafting", "ready", "failed", "abandoned", "created", "sprint_failed", "unknown"}
            | links_design.PENDING_STATUSES
        )


def test_every_new_transition_changes_the_status_only_through_rest_status_or_stays() -> None:
    for tid, (_sources, targets) in links_design.PENDING_TRANSITIONS.items():
        assert targets <= {"rest_status", "unchanged", "unknown"}, tid
    t25 = next(r for r in _rows("T") if r.startswith("| T25 "))
    assert "T10 as written" in t25  # the unknown status is T10's, the links reset is T25's own


def test_the_status_table_and_rest_status_place_the_new_status_after_the_sprint_one() -> None:
    assert "| `links_failed` | the ticket exists" in INTERFACE
    lines = INTERFACE.split("rest_status(d):")[1].split("```")[0].splitlines()
    found = [re.search(r'return "(\w+)"', line) for line in lines if "return" in line]
    ids = [m.group(1) for m in found if m is not None]
    assert ids == ["unknown", "sprint_failed", "links_failed", "created", "ready"]


def _gate_rows() -> list[str]:
    section = INTERFACE.split("### Gate", 1)[1].split("\n## ", 1)[0]
    return [line for line in section.splitlines() if line.startswith("| `") and "---" not in line]


def test_the_gate_table_keeps_its_rows_and_adds_one_for_the_new_status() -> None:
    rows = _gate_rows()
    assert sha(rows[:6]) == GATE_ROWS_BEFORE_LINKS_SHA256
    assert len(rows) == 7
    cells = tuple(c.strip() for c in rows[6].strip("|").split("|"))
    assert cells[0] == "`links_failed`"
    assert {"links_failed": cells[1:]} == links_design.PENDING_GATE_ROW


def test_the_t18_and_t19_rows_still_cover_every_status_including_the_new_one() -> None:
    for tid in ("T18", "T19"):
        row = next(r for r in _rows("T") if r.startswith(f"| {tid} "))
        assert "| any status," in row


def test_the_link_step_states_its_security_rules_in_closed_words() -> None:
    section = INTERFACE.split("## Link step", 1)[1].split("\n## ", 1)[0]
    for phrase in (
        "the attached form `--type=T`, `--direction=D`, `--other=KEY`",
        "inside the draft's project only",
        "`artifact_invalid`, detail `link`",
        "`link_cross_project`",
        "`link_not_found`",
        "There is no skip path",
        "there is no `--yes`",
        "`link add` only. It never calls `link remove`",
        "a model must never be able to cause a removal",
        "never in the draft",
        "never sent again in this call",
    ):
        assert phrase in section, phrase
    assert "link remove" not in {
        m for m in re.findall(r"ticketctl (link \w+)", INTERFACE) if m != "link add"
    }


def test_the_link_step_cites_the_signal_and_audit_rules_of_the_sprint_step() -> None:
    section = INTERFACE.split("## Link step", 1)[1].split("\n## ", 1)[0]
    for phrase in (
        "`begin_write`",
        "the lease freshness check",
        "`finish` closes every `attempted` record",
        "starts no further link write",
        "`link_invalid`",
        "`link_step_not_recorded`",
        "`lower_call` event with `call` `link_add`",
    ):
        assert phrase in section, phrase
    audit = INTERFACE.split("## Audit and log", 1)[1].split("\n## ", 1)[0]
    assert "`link add --yes`" in audit and "`link_add`" in audit


def test_the_dependency_text_gates_the_link_minimum_by_use_and_names_the_pending_live_check() -> (
    None
):
    deps = INTERFACE.split("## Dependencies", 1)[1].split("\n## ", 1)[0]
    assert links_design.TICKETCTL_LINK_MINIMUM in deps
    assert "only when a draft holds links" in deps
    assert "W22" in deps
    row = next(line for line in deps.splitlines() if line.startswith("| ticketctl "))
    assert (
        "`0.30.0`" in row and links_design.TICKETCTL_LINK_MINIMUM not in row
    )  # the table is unchanged


def test_the_design_entry_and_the_plan_stage_exist() -> None:
    assert re.search(r"^\| D-38 \| A link step after the sprint step", DESIGN, re.M)
    assert "D-37 belongs to the prefetch design" in DESIGN
    assert "repurposing" not in DESIGN.split("| D-38 |")[1].split("\n")[0].split("Rejected:")[0]
    assert "(1) reusing `sprint_failed`" in DESIGN
    assert re.search(r"^\| V-20 \|", DESIGN, re.M) and "W22" in DESIGN
    assert "## Stage 7: link creation" in PLAN
    assert "**Status**: Design written (this change). Code: Not Started." in PLAN
    assert "Migration 4" in DESIGN and "foreign_key_check" in DESIGN
    assert "migration 4" in INTERFACE


def test_the_schemas_are_valid_json_schema() -> None:
    for rel in (
        "defs.json",
        "artifact.json",
        "audit.json",
        "cli/create.json",
        "hooks/post-create.json",
    ):
        Draft202012Validator.check_schema(json.loads((ROOT / "schemas" / rel).read_text()))
