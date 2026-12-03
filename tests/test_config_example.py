"""config.example.yaml is valid against schemas/config.json and loads as the defaults."""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator

from ticket_create.config import VALIDATORS, ConfigError, load_config

ROOT = Path(__file__).parent.parent


def test_example_validates_against_the_config_schema() -> None:
    schema = json.loads((ROOT / "schemas" / "config.json").read_text())
    example = yaml.safe_load((ROOT / "config.example.yaml").read_text())
    errors = sorted(Draft202012Validator(schema).iter_errors(example), key=str)
    assert not errors, [e.message for e in errors]


def test_example_loads_and_equals_the_defaults(tmp_path: Path) -> None:
    env = {"XDG_CONFIG_HOME": str(tmp_path / "empty"), "HOME": str(tmp_path)}
    defaults = load_config(env=env).resolve()
    example = load_config(env=env, config_path=ROOT / "config.example.yaml").resolve()
    # The example names `me` as a placeholder; the default is the OS user.
    assert example == dataclasses.replace(defaults, me_name="me")


def test_schema_and_loader_agree_on_the_key_set() -> None:
    schema = json.loads((ROOT / "schemas" / "config.json").read_text())
    from ticket_create.config import REPO_KEYS, SECTIONS

    top = {k for k in VALIDATORS if "." not in k} | set(SECTIONS) | {"repos"}
    assert top == set(schema["properties"])
    repo = set(schema["properties"]["repos"]["additionalProperties"]["properties"])
    assert repo == set(REPO_KEYS)


def _schema() -> dict[str, Any]:
    return json.loads((ROOT / "schemas" / "config.json").read_text())


def test_config_schema_is_a_valid_draft_2020_12_schema() -> None:
    Draft202012Validator.check_schema(_schema())


def _def_validator(name: str) -> Draft202012Validator:
    schema = _schema()
    return Draft202012Validator({"$ref": f"#/$defs/{name}", "$defs": schema["$defs"]})


def _prop_validator(*path: str) -> Draft202012Validator:
    schema = _schema()
    node: Any = schema
    for part in path:
        node = node["properties"][part]
    return Draft202012Validator({**node, "$defs": schema["$defs"]})


def _loader_accepts(key: str, value: object) -> bool:
    try:
        VALIDATORS[key](value, key)
    except ConfigError:
        return False
    return True


PATHS = [
    "/a",
    "/a/b",
    "/",
    "/a/..b",
    "/a/./b",
    "/..",
    "/a/..",
    "/a/../b",
    "/../a",
    "a/b",
    "",
    "/a\x00b",
]
MODELS = ["m", "claude-x", "-m", "-", "a\nb", "a\x1bb", "a\x7fb", "a\x85b", "a\x00b", "日本語", ""]
DURATIONS: list[Any] = [
    "0", "0s", "0.0m", "00d", "0ms", "1", "1s", "1.5m", "1h", "1d", "1w", "5 s", "-1", "",
    0, 1, 1.5, -1, 3153600000, 3153600001,
]  # fmt: skip
HOOK_TIMEOUTS: list[Any] = [
    "1",
    "600",
    "601",
    "0",
    "10m",
    "1500ms",
    "5h",
    "1.5s",
    "-1",
    "",
    5,
    0,
]


@pytest.mark.parametrize("value", PATHS)
def test_schema_and_loader_agree_on_absolute_paths(value: str) -> None:
    schema_ok = _def_validator("abs_path").is_valid(value)
    assert schema_ok == _loader_accepts("permission_profile", value)


@pytest.mark.parametrize("value", MODELS)
def test_schema_and_loader_agree_on_model(value: str) -> None:
    assert _prop_validator("model").is_valid(value) == _loader_accepts("model", value)
    schema = _schema()
    repo_prop = schema["properties"]["repos"]["additionalProperties"]["properties"]["model"]
    repo_validator = Draft202012Validator({**repo_prop, "$defs": schema["$defs"]})
    assert repo_validator.is_valid(value) == _loader_accepts("model", value)


@pytest.mark.parametrize("value", DURATIONS)
def test_schema_and_loader_agree_on_durations(value: Any) -> None:
    assert _def_validator("retention_duration").is_valid(value) == _loader_accepts(
        "retention.open", value
    )
    assert _def_validator("timeout_duration").is_valid(value) == _loader_accepts("timeout", value)


@pytest.mark.parametrize("value", HOOK_TIMEOUTS)
def test_loader_accepts_no_hook_timeout_the_schema_refuses(value: object) -> None:
    hook = {"cmd": "x", "timeout": value}
    loader_ok = _loader_accepts("hooks", {"pre-draft": [hook]})
    assert _def_validator("pre_hook").is_valid(hook) or not loader_ok


@pytest.mark.parametrize("value", ["a\x00b", ""])
def test_schema_and_loader_agree_on_nul_in_free_text(value: str) -> None:
    for key, schema_path in (("me.name", ("me", "properties", "name")), ("editor", ("editor",))):
        schema = _schema()
        node: Any = schema["properties"]
        for part in schema_path[:-1]:
            node = node[part]
        prop = node[schema_path[-1]]
        if "oneOf" in prop:
            prop = prop["oneOf"][0]
        validator = Draft202012Validator(prop)
        assert validator.is_valid(value) == _loader_accepts(key, value)


# --- completeness: every schema key is shown (and commented) in the example -----------------

TOP_LEVEL_LINE = "^([a-z_]+):"
# Keys that are intentionally not in the example. None today: add a key here only with a reason.
INTENTIONALLY_OMITTED: set[str] = set()


def _example_text() -> str:
    return (ROOT / "config.example.yaml").read_text()


def _sections(text: str) -> dict[str, str]:
    """Map each top-level key to the text from its line up to the next top-level key."""
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        match = re.match(TOP_LEVEL_LINE, line.replace("-", "_"))
        if match and not line.startswith("#"):
            current = line.split(":", 1)[0]
            sections[current] = []
        if current is not None:
            sections[current].append(line)
    return {k: "\n".join(v) for k, v in sections.items()}


def _schema_key_paths() -> list[tuple[str, ...]]:
    """Every key path of the config schema, including the keys of the map values."""
    schema = _schema()
    paths: list[tuple[str, ...]] = []

    def walk(node: dict[str, Any], prefix: tuple[str, ...]) -> None:
        if "$ref" in node:
            node = schema["$defs"][node["$ref"].split("/")[-1]]
        for variant in node.get("oneOf", []):
            walk(variant, prefix)
        for name, child in node.get("properties", {}).items():
            paths.append((*prefix, name))
            walk(child, (*prefix, name))
        extra = node.get("additionalProperties")
        if isinstance(extra, dict):
            walk(extra, prefix)
        items = node.get("items")
        if isinstance(items, dict):
            walk(items, prefix)

    walk(schema, ())
    return paths


def test_every_schema_key_is_shown_in_the_example() -> None:
    sections = _sections(_example_text())
    missing = []
    for path in _schema_key_paths():
        dotted = ".".join(path)
        if dotted in INTENTIONALLY_OMITTED:
            continue
        top = path[0]
        if top not in sections:
            missing.append(dotted)
        elif len(path) > 1:
            if not re.search(rf"(?m)^\s*#?\s*-?\s*{re.escape(path[-1])}:", sections[top]):
                missing.append(dotted)
    assert not missing, missing


def test_every_key_line_of_the_example_has_a_comment() -> None:
    """A key line has an inline comment or a comment line right above it (or above its block)."""
    lines = _example_text().splitlines()
    bare = []
    for number, line in enumerate(lines):
        if not re.match(r"^\s*[a-z_-]+:", line) or "#" in line:
            continue
        above = number - 1
        while above >= 0 and re.match(r"^\s+[a-z_-]+:", lines[above]) and "#" in lines[above]:
            above -= 1  # sibling keys of one block share the comment above the block
        if above < 0 or not lines[above].lstrip().startswith("#"):
            bare.append(line)
    assert not bare, bare


def test_example_uses_only_placeholder_names() -> None:
    text = _example_text()
    for host in re.findall(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|dev|cloud)\b", text):
        raise AssertionError(f"a real-looking host in the example: {host}")
    for host in re.findall(r"\b([a-z0-9.-]+\.test)\b", text):
        assert host.endswith("example.test"), host


def _uncommented_example() -> str:
    """The example with its commented sample blocks switched on."""
    out = []
    for line in _example_text().splitlines():
        if re.match(r"^  (pre-draft|pre-create|post-create): \[\]", line):
            continue  # the commented sample below defines the key itself
        line = re.sub(r"^((?:templates|projects|repos):) (?:\{\}|\[\])", r"\1", line)
        if re.match(r"^#  +\S", line):
            line = " " + line[1:]
        elif re.match(r"^  # +\S", line):
            line = "  " + line[4:]
        out.append(line)
    return "\n".join(out) + "\n"


def test_the_commented_samples_are_valid_config(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(_uncommented_example())
    schema = _schema()
    document = yaml.safe_load(config.read_text())
    errors = sorted(Draft202012Validator(schema).iter_errors(document), key=str)
    assert not errors, [e.message for e in errors]
    for section in ("templates", "projects", "repos", "hooks"):
        assert document[section], section
    assert document["hooks"]["pre-draft"] and document["hooks"]["post-create"]
    assert document["hooks"]["pre-create"]
    assert set(document["repos"]["git.example.test/team/service"]) == set(
        schema["properties"]["repos"]["additionalProperties"]["properties"]
    )


def test_the_commented_samples_load_through_the_real_loader(tmp_path: Path) -> None:
    """Loader-only rules (ownership, existence, duplicates, durations) cover the samples too."""
    text = _uncommented_example()
    # The sample paths do not exist here: point every /opt/ticket-create path into a tmp dir.
    sample_dir = tmp_path / "opt"
    sample_dir.mkdir(mode=0o700)
    for name in sorted(set(re.findall(r"/opt/ticket-create/([\w./-]+)", text))):
        target = sample_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n")
    text = text.replace("/opt/ticket-create", str(sample_dir))
    config = tmp_path / "config.yaml"
    config.write_text(text)
    env = {"XDG_CONFIG_HOME": str(tmp_path / "empty"), "HOME": str(tmp_path)}
    loaded = load_config(env=env, config_path=config).resolve()
    assert loaded is not None
