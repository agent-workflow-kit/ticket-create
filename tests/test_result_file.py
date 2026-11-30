"""The result-file writer and the JSON renderer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ticket_create.result_file import render, write_result_file


def _names(directory: Path) -> list[str]:
    """Entries of ``directory`` except the ``home`` the autouse fixture creates."""
    return sorted(p.name for p in directory.iterdir() if p.name != "home")


def test_render_is_ascii_and_ends_with_one_newline() -> None:
    text = render({"a": "é\ud800"})
    assert text.isascii() and text.endswith("}\n") and not text.endswith("\n\n")
    assert json.loads(text) == {"a": "é\ud800"}


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_render_refuses_non_finite_numbers(bad: float) -> None:
    with pytest.raises(ValueError):
        render({"n": bad})


def test_write_returns_true_and_the_file_equals_the_rendered_text(tmp_path: Path) -> None:
    target = tmp_path / "r.json"
    doc = {"a": 1, "b": ["é"]}
    assert write_result_file(str(target), doc) is True
    assert target.read_text() == render(doc)
    assert _names(tmp_path) == ["r.json"]


def test_write_of_an_unrenderable_document_warns_and_leaves_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "r.json"
    assert write_result_file(str(target), {"n": float("nan")}) is False
    assert "warning" in capsys.readouterr().err
    assert _names(tmp_path) == []


def test_write_failure_returns_false(tmp_path: Path) -> None:
    assert write_result_file(str(tmp_path / "nope" / "r.json"), {}) is False


def test_temp_name_is_short_for_long_basenames(tmp_path: Path) -> None:
    target = tmp_path / ("n" * 250)
    assert write_result_file(str(target), {}) is True
    assert _names(tmp_path) == ["n" * 250]
