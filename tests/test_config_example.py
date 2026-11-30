"""config.example.yaml is valid against schemas/config.json and loads as the defaults."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from ticket_create.config import load_config

ROOT = Path(__file__).parent.parent


def test_example_validates_against_the_config_schema() -> None:
    schema = json.loads((ROOT / "schemas" / "config.json").read_text())
    # No check_schema here: its format checker cannot compile the \p{L} classes (ECMA 262
    # regex); CI runs `check-jsonschema --check-metaschema` on the file instead.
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
    from ticket_create.config import REPO_KEYS, SECTIONS, VALIDATORS

    top = {k for k in VALIDATORS if "." not in k} | set(SECTIONS) | {"repos"}
    assert top == set(schema["properties"])
    repo = set(schema["properties"]["repos"]["additionalProperties"]["properties"])
    assert repo == set(REPO_KEYS)
