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
