"""The pins of the link design (D-38, issue #50).

Schemas, fixtures, the pinned ticketctl copies and the interface facts the code change has to
implement. No runtime code is tested here: the design adds none.

Every pin states a design fact; the code change implemented them all (stage 7), so the pins that
named words and rows pending now compare the interface and the schemas with the code.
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
from ticket_create import audit, drafts, gate, links, records, transitions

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


# The sha256 of the rows T20 to T26 (recomputed on purpose by every change to one of them).
T20_T26_SHA256 = "07fe056b6f2e0e2ddd4edfb51fdfe40747ea2eef30a967211898009cb385e9c3"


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
        if target.startswith("tests/golden/"):  # promoted: rendered by the code, on disk now
            assert target in on_disk, target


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
        {"type": "Blocks", "direction": "outward"},  # all three are required: no other
        {"direction": "outward", "other": "DEMO-1"},  # no type
        {"type": "Blocks", "other": "DEMO-1"},  # no direction
        {"type": "Blocks", "direction": "outward", "other": "DEMO-1\n"},  # a full match only
        {"type": "Blocks\n", "direction": "outward", "other": "DEMO-1"},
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
    assert "A draft holds up to 5 links" in INTERFACE.split("## Link step")[1]
    assert "at most 5 in all (more exits 2 `invalid_argument`)" in INTERFACE.split("### create")[1]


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


def test_the_links_release_adds_words_only_and_the_code_mirrors_every_one() -> None:
    assert set(drafts.STATUSES) == set(DEFS["status"]["enum"])
    assert set(drafts.OVERRIDE_NAMES) == set(DEFS["overrides"]["items"]["enum"])
    assert set(drafts.FAILURE_DETAILS) == set(DEFS["failure_detail"]["enum"])
    link_words = {w for w in DEFS["step"]["enum"] if w.startswith("link_")}
    assert set(links.STAGES) == link_words
    schema = json.loads((ROOT / "schemas" / "audit.json").read_text())
    assert list(audit.ACTIONS) == schema["properties"]["action"]["enum"]
    assert schema["properties"]["action"]["enum"][:3] == ["create", "sprint_add", "link_add"]
    assert "link_cross_project" in DEFS["warning_code"]["anyOf"][0]["enum"]
    assert records.DEF_ENUMS["status"] == tuple(DEFS["status"]["enum"])


def test_the_new_members_are_required_in_the_schemas_the_code_prints_them() -> None:
    for rel, members in (
        ("cli/create.json", {"link_step", "links"}),
        ("hooks/post-create.json", {"link_step", "link_counts"}),
    ):
        schema = golden.loads((ROOT / "schemas" / rel).read_text())
        assert members <= set(schema["properties"]), rel
        assert members <= set(schema["required"]), rel
    assert "links" in DEFS["draft"]["required"]
    assert "links" in DEFS["create_plan"]["properties"]
    assert "links" not in DEFS["create_plan"]["required"]  # a plan names links only when held


def test_the_old_hook_goldens_carry_the_new_members_and_a_payload_never_carries_link_text() -> None:
    check = golden.validator("hooks/post-create.json")
    for path in sorted((golden.GOLDEN / "hooks" / "post-create").glob("*.json")):
        doc = json.loads(path.read_text())
        check.validate(doc)
        assert {"link_step", "link_counts"} <= set(doc), path.name
    done = _fixture("hooks/post-create/links-done.json")
    for extra in ({"links": []}, {"link_type": "Blocks"}, {"other": "DEMO-1"}):
        assert not check.is_valid({**done, **extra})
    assert not check.is_valid({**done, "link_counts": {"total": 6, "done": 0}})
    assert not check.is_valid({**done, "link_step": "pending"})
    assert not check.is_valid({**done, "link_counts": {"total": 2}})
    old = {k: v for k, v in done.items() if k not in ("link_step", "link_counts")}
    assert not check.is_valid(old)  # the old shape is refused: the members are required now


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


def test_the_new_transition_rows_follow_t19_and_match_the_data_table() -> None:
    new = _rows("T")[19:]
    ids = [r.split("|")[1].strip() for r in new]
    assert ids == [f"T{n}" for n in range(20, 27)]
    assert list(transitions.TABLE)[19:] == ids
    for row in new:
        cells = [c.strip() for c in row.strip("|").split("|")]
        assert len(cells) == 5, row  # id, from, event, to, notes
        tid, src, _event, dst, _notes = cells
        spec = transitions.TABLE[tid]
        assert _status_set(src) == spec.sources, tid
        words = _status_set(dst)
        documented = words & {"rest_status", "unknown"} if "unchanged" not in dst else {"unchanged"}
        assert documented == spec.targets, tid
        assert spec.sources <= drafts.STATUSES


def test_every_new_transition_changes_the_status_only_through_rest_status_or_stays() -> None:
    for tid in (f"T{n}" for n in range(20, 27)):
        assert transitions.TABLE[tid].targets <= {"rest_status", "unchanged", "unknown"}, tid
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
    assert cells[1:] == (
        "link-only run (the stored links)",
        "new generation, full create",
        "sprint-only run",
        "exit 20 `already_created`",
        "allowed",
    )
    assert gate.gate("links_failed", gate.Request("create")).plan == "links_only_stored"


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
        "`y` is refused while any of them is cut until `v` has shown it",
        "`accept` on an `already_created` screen is refused while any of them is cut until `v` has "
        "shown it",
        "at every round",
        "after an override a `stale_ticket` is not re-planned",
        "at most 5 tickets in a total budget of 60 seconds",
        "checks that ticketctl is at least 0.37.0",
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
    assert f"needs ticketctl `{links_design.TICKETCTL_LINK_MINIMUM}`" in deps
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
    assert re.search(r"^\| V-21 \|", DESIGN, re.M) and "W22" in DESIGN
    assert "## Stage 7: link creation" in PLAN
    assert "**Status**: Design written (D-38). Code: implemented by the #50 code change" in PLAN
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


@pytest.mark.parametrize("field,value", [("other", "DEMO-1\n"), ("type", "Blocks\n")])
def test_a_trailing_newline_never_passes_the_link_patterns(field: str, value: str) -> None:
    # Python's ``$`` accepts a final newline and jsonschema searches, so the schema says it twice.
    link = {"type": "Blocks", "direction": "outward", "other": "DEMO-1", field: value}
    assert not golden.validator("artifact.json").is_valid(
        {**_fixture("artifact/links.json"), "links": [link]}
    )
    assert "not" in DEFS["link_" + field], field
    assert re.search(DEFS["link_" + field]["not"]["pattern"], value)
    link[field] = {"other": "DEMO-1", "type": "Blocks"}[field]
    assert golden.validator("artifact.json").is_valid(
        {**_fixture("artifact/links.json"), "links": [link]}
    )


# --- review round 1: the fixtures ----------------------------------------


def test_the_cross_project_warning_of_a_fixture_names_a_link_in_another_project() -> None:
    doc = _fixture("cli/create/dry-run-links.json")
    project = doc["draft"]["project"]
    cross = [x["n"] for x in doc["plan"]["links"] if x["other"].rsplit("-", 1)[0] != project]
    assert cross == [2]
    warned = [w for w in doc["warnings"] if w["code"] == "link_cross_project"]
    assert [w["message"] for w in warned] == [f"link {n}" for n in cross]
    for fixture in _fixtures():  # no fixture warns about a link that is in the draft's project
        text = fixture.read_text(encoding="utf-8")
        if "link_cross_project" in text and fixture.name != "dry-run-links.json":
            raise AssertionError(fixture.name)


def test_the_partial_fixture_leaves_the_stored_type_out_of_the_candidates() -> None:
    partial = _fixture("cli/create/write-links-partial.json")
    failed = next(x for x in partial["links"] if x["step"] == "failed")
    candidates = partial["error"]["details"]["candidates"]
    assert failed["type"].casefold() not in {c.casefold() for c in candidates}


def test_a_link_whose_dry_run_failed_has_no_hash_and_no_phrase_in_the_plan() -> None:
    partial = _fixture("cli/create/write-links-partial.json")
    planned = {x["n"]: x for x in partial["plan"]["links"]}
    assert sorted(planned) == [1, 2, 3]  # one plan entry per stored link
    assert planned[1]["plan_sha256"] and planned[1]["phrase"]  # the done link has its plan
    for n in (2, 3):  # the failed one (its dry-run failed) and the pending one were never planned
        assert planned[n]["plan_sha256"] is None and planned[n]["phrase"] is None


def test_only_a_call_that_was_never_started_has_no_ticketctl_attempt_id() -> None:
    check = golden.validator("audit.json")
    failed = _fixture("records/audit/outcome-link-add-failed.json")
    assert failed["result"]["code"] in audit.LINK_ADD_FAILED_CODES
    assert failed["result"]["code"] not in links_design.LINK_ADD_NEVER_SENT_CODES
    assert failed["result"]["ticketctl_attempt_id"]  # a sent call that ticketctl answered
    never = {
        **failed,
        "result": {**failed["result"], "code": "not_sent", "ticketctl_attempt_id": None},
    }
    assert check.is_valid(never)
    text = INTERFACE.split("## Link step", 1)[1].split("\n## ", 1)[0]
    assert "no `attempted` record and no outcome record" in text  # a step 1 failure sends nothing


def test_the_documented_failed_codes_of_a_link_add_are_the_pinned_set() -> None:
    text = INTERFACE.split("**Failures.**", 1)[1].split("\n\n", 1)[0]
    listed = text.split("outcome of a `link_add` has the code", 1)[1].split("The write log", 1)[0]
    assert set(re.findall(r"`([a-z_]+)`", listed)) == audit.LINK_ADD_FAILED_CODES


# --- review round 1: the interface ----------------------------------------


def _section(title: str) -> str:
    return INTERFACE.split(title, 1)[1].split("\n## ", 1)[0]


def test_accept_with_links_has_its_own_closed_prompt_rows_and_follows_the_y_rule() -> None:
    screen = INTERFACE.split("| State | Prompt line |", 1)[1].split("\n\n", 1)[0]
    assert "| `already_created`, key known, draft holds links, nothing cut |" in screen
    assert (
        "N link(s) are added to it. Type accept to record it and add them, anything else cancels:"
        in screen
    )
    assert "| `already_created`, key known, draft holds links, text cut |" in screen
    t21 = next(r for r in _rows("T") if r.startswith("| T21 "))
    assert "refused while any link item is cut until `v` has shown it" in t21
    step5 = _section("## Create order")
    assert (
        "`accept` on the `already_created` state goes to step 6a "
        "(when the draft holds links it is refused" in step5
    )


def test_the_new_rows_override_t16_and_t17_for_a_draft_with_links() -> None:
    after = INTERFACE.split("Rows T20 to T26 are the link step's additions", 1)[1].split(
        "T15 from `created`", 1
    )[0]
    for phrase in (
        "T16 and T17 end in `rest_status`",
        "never `created`",
        "A sprint-only run on a `links_failed` draft",
        "then the link-only run",
    ):
        assert phrase in after, phrase


def test_the_link_flags_ctx_are_set_at_the_step_start_and_on_every_exit_path() -> None:
    section = _section("## Link step")
    for phrase in (
        "`ctx.link_ran` is set when the step starts, before the first dry-run",
        "`ctx.link_step` is set on every exit path",
        "a failure in link 1's plan",
        "A link-only run in which every plan is `unchanged` has no `attempted` record and runs "
        "`post-create` with `link_step` `done`",
    ):
        assert phrase in section, phrase


def test_migration_4_is_one_exact_sequence_in_the_design_and_the_interface() -> None:
    upgrades = _section("## Upgrades")
    entry = DESIGN.split("Migration 4 (the links release", 1)[1].split("\n", 1)[0]
    for text in (upgrades, entry):
        for phrase in (
            "`PRAGMA foreign_keys=OFF` before `BEGIN IMMEDIATE`",
            "only when migration 4 is pending",
            "`drafts_new`",
            "the three `drafts` triggers",
            "`PRAGMA foreign_key_check`",
            "before the commit",
            "in a `finally`",
            "after a rollback",
            "a fresh install runs migrations 1 to 4 in one go",
        ):
            assert phrase in text, phrase
    assert "only additive migrations" not in upgrades
    assert "Migrations are additive and numbered" not in DESIGN
    stage = PLAN.split("## Stage 7", 1)[1]
    for phrase in ("attempts survive", "a failing `foreign_key_check` rolls back", "fresh install"):
        assert phrase in stage, phrase


def test_v21_is_a_release_gate_and_not_an_accepted_default() -> None:
    row = next(line for line in DESIGN.splitlines() if line.startswith("| V-21 |"))
    assert "accepted default" not in row
    assert "must not enable links before W22 has run or a V-21 live case has passed" in row
    assert "renumbered" in row
    roadmap = PLAN.split("## Version roadmap", 1)[1]
    assert re.search(r"\*\*1\.0\*\* requires:.*V-21", roadmap)


def test_the_link_item_names_the_direction_in_closed_words_and_the_screen_has_a_glossary() -> None:
    screen = _section("## Review screen")
    for phrase in (
        "(the new ticket is the source)",
        "(the new ticket is the target)",
        "outward: the new ticket is the source; inward: the new ticket is the target",
        "closed text from the direction, never provider text",
    ):
        assert phrase in screen, phrase
    only = _section("## Link step")
    assert "the closed direction words of the Review screen" in only


def test_each_other_ticket_is_read_again_just_before_its_write() -> None:
    section = _section("## Link step")
    for phrase in (
        "**Re-read before each write.**",
        "`ticketctl get OTHER --fields key,type,title --site S --json`",
        "after the human's yes and before the link's dry-run",
        "differs from what the screen showed",
        "fails without sending",
    ):
        assert phrase in section, phrase


def test_the_sprint_only_run_accepts_link_and_the_gate_note_agrees() -> None:
    text = _section("## Sprint step").split("**Sprint-only run.**", 1)[1]
    assert "It accepts only `--sprint`, `--board`, `--link`, `--site`, `--project`" in text
    assert "the sprint-only run never saves `--link`" in text


def test_the_plan_check_compares_the_type_ticketctl_resolved_after_case_folding() -> None:
    section = _section("## Link step")
    assert "the provider's canonical name of the type that was matched" in section
    assert "equals the stored `type` after case folding" in section
    assert "`steps[0].link_type`" in section  # the field that is compared
    assert "differs from it in case only" in section  # why the sanitised form never matters
    assert "only tries the sanitised form of a name when no raw name matches" in section
    # the reason holds in the schema: the type rule refuses what the sanitiser rewrites
    assert not re.fullmatch(DEFS["type_name"]["pattern"], "Blocks<U+200B>")
    assert "(the provider's canonical name may differ in case only)" not in section


def test_the_sixteenth_fact_row_and_what_the_code_change_does_about_it() -> None:
    screen = _section("## Review screen")
    stage = PLAN.split("## Stage 7", 1)[1]
    for text in (screen, stage):
        for phrase in (
            "`MAX_FACTS`",
            "15 to 16",
            "src/ticket_create/review.py",
            "`links: N`",
            "between `fields` and `sprint`",
            "assertion",
        ):
            assert phrase in text, phrase
    assert "raises `ValueError` for no facts or more than 16" in screen
    assert "more than 15" not in screen


def test_the_again_rules_and_the_pre_link_prompt_and_the_rewritten_tests() -> None:
    t21 = next(r for r in _rows("T") if r.startswith("| T21 "))
    assert "under `--again` the call's `--link` values replace the list, as T25 does" in t21
    assert "N of M" in _section("## Create order").split("**Escalation.**", 1)[1]
    stage = PLAN.split("## Stage 7", 1)[1]
    for name in (
        "test_the_new_members_are_optional_in_the_schemas_until_the_code_change_prints_them",
        "test_the_old_hook_goldens_stay_valid_and_a_payload_never_carries_link_text",
    ):
        assert name in stage, name
    assert "rewrites" in stage


def test_the_new_transition_rows_are_pinned_by_digest_and_by_key_phrases() -> None:
    rows = _rows("T")[19:]
    assert sha(rows) == T20_T26_SHA256
    for row, phrase in zip(
        rows,
        (
            "T11 as written",
            "refused",
            "once per link",
            "a declined or failed-before-the-write run saves nothing",
            "T9 for this status",
            "T10 as written",
            "T8 for this status",
        ),
        strict=True,
    ):
        assert phrase in row, row


def test_a_differing_plan_is_a_failed_link_and_link_invalid_is_a_sent_exit_22() -> None:
    stage = PLAN.split("## Stage 7", 1)[1]
    assert "gives `link_invalid`" not in stage
    assert "is a failed link with `details.step` `link_dry_run`" in stage
    assert "`link_invalid` is only ticketctl's exit 22 from a sent `link add --yes`" in stage
    item1 = _section("## Link step").split("2. The audit `attempted`", 1)[0]
    assert "A plan that differs is a failed link (`details.step` `link_dry_run`)" in item1


def test_t22_has_no_created_source_and_the_sprint_only_run_is_not_called_t17() -> None:
    t22 = next(r for r in _rows("T") if r.startswith("| T22 "))
    assert _status_set(t22.split("|")[2]) == {"sprint_failed", "links_failed"}
    assert transitions.TABLE["T22"].sources == {"sprint_failed", "links_failed"}
    after = INTERFACE.split("Rows T20 to T26 are the link step's additions", 1)[1].split(
        "T15 from `created`", 1
    )[0]
    assert "is T17 under the sprint freeze" not in after
    assert "records its sprint step as T17 does" in after
    assert "as T23 does" in after
    assert "T22 has no `created` source" in after


def test_a_link_only_run_ends_a_failed_re_read_as_lower_failed_before_any_write() -> None:
    section = _section("## Link step")
    text = section.split("**Re-read before each write.**", 1)[1].split("\n\n", 1)[0]
    assert "any mismatch or failed read (a spent budget included) before the T23 save" in text
    assert "exit 12 `lower_failed` before the write" in text
    assert "nothing is saved, no `attempted` record is written and no `post-create` runs" in text
    assert "is for the full create only" in text
    assert "the human said yes and the re-read passed" in section


@pytest.mark.parametrize(
    "rel,path",
    [
        ("artifact/links.json", ("links",)),
        ("cli/show/links-failed.json", ("draft", "links")),
        ("cli/create/dry-run-links.json", ("plan", "links")),
        ("cli/create/write-links-partial.json", ("links",)),
    ],
)
def test_a_link_type_with_a_final_newline_is_refused_wherever_the_draft_or_plan_holds_it(
    rel: str, path: tuple[str, ...]
) -> None:
    # schemas/ declares draft 2020-12 (``$ref`` siblings apply) and every test validates with
    # Draft202012Validator, so the ``not`` beside the ``$ref`` of ``link_type`` is in force.
    doc = _fixture(rel)
    check = golden.validator(_schema_of(links_design.FIXTURES / rel))
    node = doc
    for key in path:
        node = node[key]
    assert node and all("type" in entry for entry in node), rel
    assert check.is_valid(doc)
    node[0]["type"] = node[0]["type"] + "\n"
    assert not check.is_valid(doc), rel


def test_every_user_of_link_type_refers_to_it_and_the_schemas_are_draft_2020_12() -> None:
    raw = (ROOT / "schemas" / "defs.json").read_text(encoding="utf-8")
    assert json.loads(raw)["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert raw.count('"$ref": "#/$defs/link_type"') == 3  # link, link_state, plan_link
    for name in ("link", "link_state", "plan_link"):
        assert DEFS[name]["properties"]["type"] == {"$ref": "#/$defs/link_type"}, name
    # the validator that tests use implements the draft, so a ``not`` beside a ``$ref`` applies
    schema = {"$ref": "#/$defs/t", "not": {"pattern": "\\n"}, "$defs": {"t": {"type": "string"}}}
    assert Draft202012Validator(schema).is_valid("a")
    assert not Draft202012Validator(schema).is_valid("a\n")
