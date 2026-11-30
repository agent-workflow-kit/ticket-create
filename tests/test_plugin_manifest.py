"""The plugin manifest version is owned by the release job and must track the package."""

import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _manifest_version() -> str:
    manifest = json.loads((ROOT / "plugin/.claude-plugin/plugin.json").read_text(encoding="utf-8"))
    return manifest["version"]


def _package_version() -> str:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return pyproject["project"]["version"]


def test_manifest_version_equals_package_version() -> None:
    assert _manifest_version() == _package_version()


def test_release_config_rewrites_manifest_version() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    release = pyproject["tool"]["semantic_release"]
    assert "plugin/.claude-plugin/plugin.json:version" in release["version_variables"]


def test_wheel_bundles_the_plugin_directory_under_the_package() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force_include["plugin"] == "ticket_create/plugin"


def test_the_bundled_plugin_is_named_ticket_create() -> None:
    manifest = json.loads((ROOT / "plugin/.claude-plugin/plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "ticket-create"
