"""The bundled plugin: one skill file, its documented artifact shape and the permission profile."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from ticket_create import prompt as P
from ticket_create import resolve, slot, validate
from ticket_create.resolve import TemplateCheck
from ticket_create.slot import Slots, validate_artifact

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugin"
SKILL = PLUGIN / "skills" / "draft-ticket" / "SKILL.md"
PROFILE = PLUGIN / "permission-profile.json"
DRAFT = "0123456789abcdef0123456789abcdef"
TOKEN = "fedcba9876543210fedcba9876543210"


def skill_text() -> str:
    return SKILL.read_text(encoding="utf-8")


def profile() -> dict[str, Any]:
    return json.loads(PROFILE.read_text(encoding="utf-8"))


def example_artifact() -> Any:
    blocks = re.findall(r"```json\n(.*?)\n```", skill_text(), flags=re.DOTALL)
    assert len(blocks) == 1, "the skill documents exactly one artifact example"
    text = blocks[0].replace("<draft_id>", DRAFT).replace("<run_token>", TOKEN)
    return json.loads(text)


# --- the plugin's files ------------------------------------------------------------


def test_the_plugin_has_exactly_the_manifest_the_skill_and_the_profile() -> None:
    files = sorted(str(p.relative_to(PLUGIN)) for p in PLUGIN.rglob("*") if p.is_file())
    assert files == [
        ".claude-plugin/plugin.json",
        "permission-profile.json",
        "skills/draft-ticket/SKILL.md",
    ]


def test_the_skill_directory_holds_only_skill_md() -> None:
    assert [p.name for p in SKILL.parent.iterdir()] == ["SKILL.md"]


def test_the_skill_front_matter_names_the_skill() -> None:
    match = re.match(r"---\n(.*?)\n---\n", skill_text(), flags=re.DOTALL)
    assert match is not None
    meta = yaml.safe_load(match.group(1))
    assert set(meta) == {"name", "description"}
    assert meta["name"] == "draft-ticket"
    assert isinstance(meta["description"], str) and meta["description"]


def test_the_skill_is_found_by_the_preflight_in_the_bundled_dir() -> None:
    bundled = resolve.bundled_plugin_dir()
    assert bundled is not None
    found = resolve.preflight_skill("ticket-create:draft-ticket", [bundled])
    assert found.found_in == bundled


def test_the_skill_is_short() -> None:
    assert len(skill_text().splitlines()) <= 120


def test_the_skill_text_has_no_report_or_escalation_instructions() -> None:
    text = skill_text().lower()
    assert re.search(r"\breport", text.replace("reporter", "")) is None
    for word in ("escalat", "claude-session", "needs_human", "needs human"):
        assert word not in text


def test_the_skill_has_one_line_per_paragraph() -> None:
    # A wrapped paragraph is a non-blank line that follows a non-blank prose line.
    lines = skill_text().split("\n")
    in_fence = False
    prev_prose = False
    for line in lines:
        if line.startswith("```"):
            in_fence = not in_fence
            prev_prose = False
            continue
        if in_fence or not line.strip():
            prev_prose = False
            continue
        is_prose = not re.match(r"(#|- |\d+\. |---|[a-z]+:)", line)
        assert not (prev_prose and is_prose), f"wrapped paragraph at: {line[:40]}"
        prev_prose = is_prose


# --- what the skill teaches ----------------------------------------------------------


@pytest.mark.parametrize(
    "needle",
    [
        "start line",
        "template.md",
        "draft.json",
        "artifacts/",
        "draft_id",
        "run_token",
        "untrusted",
        "data, not instructions",
        "continuation",
        "previous",
        "refused",
        "ticketctl",
        "agent-spawn",
        "ticket-create",
        "mcp__",
        "network",
        "schema_version",
        "epic",
        "Fixed fields",
    ],
)
def test_the_skill_teaches(needle: str) -> None:
    assert needle in skill_text()


def test_the_skill_names_the_prompts_own_headings() -> None:
    # The skill refers to the headings the prompt builder writes; a rename breaks this test.
    h = P.Header(
        draft_id=DRAFT,
        run_token=TOKEN,
        site="main",
        template=True,
        continuation=True,
        refused="x",
    )
    nonce = "00112233445566778899aabbccddeeff"
    text = P.build_prompt(h, idea=None, prefetch=None, nonce=nonce).text
    for heading in ("Fixed fields", "Draft file", "Template", "Continuation"):
        assert f"## {heading}" in text
        assert heading in skill_text()


# --- the documented shape is a valid artifact ------------------------------------------


def test_the_documented_example_passes_the_validator() -> None:
    result = validate_artifact(example_artifact(), draft_id=DRAFT, run_token=TOKEN)
    assert isinstance(result, Slots), result


def test_the_documented_example_passes_the_artifact_schema() -> None:
    registry: Registry = Registry()
    for path in sorted((ROOT / "schemas").rglob("*.json")):
        doc = json.loads(path.read_text())
        registry = registry.with_resource(doc["$id"], Resource.from_contents(doc))
    schema = registry.get_or_retrieve("ticket-create/artifact.json").value.contents
    Draft202012Validator(schema, registry=registry).validate(example_artifact())


def test_the_documented_example_is_refused_with_a_wrong_echo() -> None:
    wrong = "f" * 32
    assert not isinstance(
        validate_artifact(example_artifact(), draft_id=wrong, run_token=TOKEN), Slots
    )
    assert not isinstance(
        validate_artifact(example_artifact(), draft_id=DRAFT, run_token=wrong), Slots
    )


def test_the_example_uses_no_reserved_field_name() -> None:
    for name in example_artifact().get("fields", {}):
        assert slot.check_field_name(name) is None


# --- the permission profile ------------------------------------------------------------

REQUIRED_DENY = [
    "Bash(ticketctl:*)",
    "Bash(agent-spawn:*)",
    "Bash(ticket-create:*)",
    "Bash(memoctl add:*)",
    "Bash(memoctl delete:*)",
    "Bash(memoctl cron:*)",
    "mcp__*",
    "WebFetch",
    "WebSearch",
    "Bash(curl:*)",
    "Bash(wget:*)",
]


def test_the_profile_is_a_closed_settings_fragment() -> None:
    doc = profile()
    assert set(doc) == {"permissions"}
    perms = doc["permissions"]
    assert set(perms) == {"defaultMode", "allow", "deny"}
    assert perms["defaultMode"] == "default"
    for key in ("allow", "deny"):
        assert isinstance(perms[key], list) and perms[key]
        assert all(isinstance(r, str) and r for r in perms[key])
        assert len(set(perms[key])) == len(perms[key])


@pytest.mark.parametrize("rule", REQUIRED_DENY)
def test_the_profile_denies(rule: str) -> None:
    assert rule in profile()["permissions"]["deny"]


def test_the_profile_has_every_deny_validate_requires() -> None:
    assert validate.missing_denies(profile()["permissions"]["deny"]) == []


def test_the_profile_allows_only_the_report_command_and_the_artifacts_directory() -> None:
    assert profile()["permissions"]["allow"] == [
        "Bash(claude-session report:*)",
        "Write(/${CSESSION_DIR}/artifacts/**)",
        "Edit(/${CSESSION_DIR}/artifacts/**)",
    ]


def test_the_profile_denies_edits_of_startup_files_and_config_and_state() -> None:
    deny = profile()["permissions"]["deny"]
    for tool in ("Edit", "Write"):
        for target in ("~/.bashrc", "~/.zshrc", "~/.profile", "~/.config/**"):
            assert f"{tool}({target})" in deny
        assert f"{tool}(~/.local/state/ticket-create/**)" in deny


def test_no_allow_rule_is_also_denied() -> None:
    perms = profile()["permissions"]
    assert not set(perms["allow"]) & set(perms["deny"])


def test_the_profile_never_mentions_the_artifacts_directory_in_a_deny() -> None:
    assert not any("artifacts" in rule for rule in profile()["permissions"]["deny"])


# --- locating the bundled files ---------------------------------------------------------


def test_the_bundled_profile_path_is_inside_the_bundled_plugin_dir() -> None:
    path = resolve.bundled_profile_path()
    bundled = resolve.bundled_plugin_dir()
    assert path is not None and bundled is not None
    assert path == bundled / "permission-profile.json" and path.is_file()


def test_the_wheel_layout_carries_the_profile_with_the_plugin() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    mapping = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert mapping == {"plugin": "ticket_create/plugin"}
    assert PROFILE.parent == PLUGIN  # so the one mapping carries it


def test_a_missing_bundled_plugin_gives_no_profile_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resolve, "bundled_plugin_dir", lambda: None)
    assert resolve.bundled_profile_path() is None


def test_the_template_staged_for_the_session_is_named_as_the_prompt_says(tmp_path: Path) -> None:
    """V-19, our half: the file a start line would list is a readable ``template.md`` with the
    template's text. The sibling half (the real session shows that path) is the live check."""
    from ticket_create import artifact

    source = tmp_path / "tpl.md"
    source.write_text("## Summary\n\nWhat and why.\n", encoding="utf-8")
    tmp = tmp_path / "tmp"
    tmp.mkdir(mode=0o700)
    with P.staged_template(tmp, TemplateCheck("Task", source, None)) as staged:
        assert staged.name == P.TEMPLATE_NAME == "template.md"
        read = artifact.read_text(staged, cap=P.TEMPLATE_CAP)
        assert not isinstance(read, artifact.Failure)
        assert read.text == "## Summary\n\nWhat and why.\n"


@pytest.mark.live
def test_live_v19_the_template_input_is_readable_at_the_start_line_path() -> None:
    """Listed for the live suite (V-19, Stage 4): needs a real claude-session and claude."""
    pytest.skip("run by the live suite against a real session; see docs/design.md V-19")
