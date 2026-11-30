"""config.example.yaml is valid against schemas/config.json and loads as the defaults."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker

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
    # The default format checker would compile every pattern with Python's re, which cannot
    # read the \p{L} classes (ECMA 262), so check the structure only.
    Draft202012Validator.check_schema(_schema(), format_checker=FormatChecker(formats=()))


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
