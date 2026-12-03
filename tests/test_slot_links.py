"""The artifact's ``links`` key (Slot contract; D-38): grammars, caps, the project rule."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ticket_create.artifact import Failure
from ticket_create.slot import Slots, validate_artifact

from .test_slot import DRAFT, TOKEN, good

ROOT = Path(__file__).parent.parent
SCHEMA = json.loads((ROOT / "schemas" / "artifact.json").read_text())


def run(value: object, project: str | None = "PROJ") -> Slots | Failure:
    return validate_artifact(value, draft_id=DRAFT, run_token=TOKEN, project=project)


def link(**over: str) -> dict[str, str]:
    return {"type": "Blocks", "direction": "outward", "other": "PROJ-1", **over}


def refused(links: object, project: str | None = "PROJ") -> Failure:
    got = run(good(links=links), project)
    assert isinstance(got, Failure) and got.code == "artifact_invalid" and got.detail == "link", got
    return got


def test_links_are_optional_and_may_be_empty() -> None:
    for art in (good(), good(links=[])):
        got = run(art)
        assert isinstance(got, Slots) and got.links == ()


def test_two_valid_links_are_kept_in_order() -> None:
    got = run(good(links=[link(), link(type="Relates", direction="inward", other="PROJ-2")]))
    assert isinstance(got, Slots)
    assert [(x.type, x.direction, x.other) for x in got.links] == [
        ("Blocks", "outward", "PROJ-1"),
        ("Relates", "inward", "PROJ-2"),
    ]


def test_the_fixture_of_the_design_validates_in_its_project() -> None:
    doc = json.loads((ROOT / "tests/fixtures/links/artifact/links.json").read_text())
    got = validate_artifact(
        doc, draft_id=doc["draft_id"], run_token=doc["run_token"], project="DEMO"
    )
    assert isinstance(got, Slots) and len(got.links) == 2


def test_a_sixth_link_is_refused() -> None:
    refused([link(other=f"PROJ-{n}") for n in range(1, 7)])
    got = run(good(links=[link(other=f"PROJ-{n}") for n in range(1, 6)]))
    assert isinstance(got, Slots)


@pytest.mark.parametrize(
    "bad",
    [
        link(direction="up"),
        link(direction="Outward"),
        link(direction=""),
        link(other="https://tracker.example.test/browse/PROJ-1"),
        link(other="proj-1"),
        link(other="PROJ-1\n"),
        link(other="PROJ-"),
        link(type="Blo:cks"),
        link(type="-Blocks"),
        link(type="Blocks\n"),
        link(type=""),
        link(type="x" * 65),
        link(type="a\tb"),
        {"type": "Blocks", "direction": "outward", "other": "PROJ-1", "extra": "x"},
        {"type": "Blocks", "direction": "outward"},
        {"direction": "outward", "other": "PROJ-1"},
        "PROJ-1",
        None,
        [],
        {},
    ],
)
def test_a_link_outside_the_grammar_fails_the_whole_artifact(bad: object) -> None:
    refused([bad])


def test_links_must_be_an_array() -> None:
    for bad in ({}, "PROJ-1", None, 3):
        refused(bad)


def test_the_same_link_twice_is_refused_with_the_type_compared_case_insensitively() -> None:
    refused([link(), link()])
    refused([link(), link(type="BLOCKS")])
    got = run(good(links=[link(), link(direction="inward")]))  # another direction: another link
    assert isinstance(got, Slots)
    got = run(good(links=[link(), link(type="Relates")]))  # another type
    assert isinstance(got, Slots)


def test_an_other_key_in_another_project_fails_the_artifact_and_nothing_is_dropped() -> None:
    refused([link(other="OTHER-3")])
    refused([link(), link(other="OTHER-3")])  # not dropped silently, the whole artifact fails
    refused([link(other="PROJECT-3")])  # a project part that only starts the same


def test_with_no_project_to_compare_against_every_link_is_refused() -> None:
    refused([link()], project=None)


def test_a_project_with_an_underscore_and_digits_compares_by_the_text_before_the_last_dash() -> (
    None
):
    got = run(good(links=[link(other="MY_P2-12")]), project="MY_P2")
    assert isinstance(got, Slots)
    refused([link(other="MY_P2-12")], project="MY")


def test_a_unicode_link_type_name_follows_the_type_rule() -> None:
    got = run(good(links=[link(type="Bloqué (par)")]))
    assert isinstance(got, Slots)
    refused([link(type="Bloqu​é")])  # a code point the sanitizer replaces


def test_a_link_failure_never_echoes_the_content() -> None:
    got = refused([link(type="SECRET:value")])
    assert "SECRET" not in got.message


def test_the_schema_and_the_contract_name_the_same_keys() -> None:
    from ticket_create import slot

    assert set(SCHEMA["properties"]) == set(slot.KEYS)
