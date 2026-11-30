"""The exit-code table, the closed ``details`` keys and the envelope."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from ticket_create import errors
from ticket_create.draft_ids import resolve_all, resolve_draft_id
from ticket_create.errors import CliError, envelope
from ticket_create.sanitize import sanitize

from .test_cli import assert_envelope

ROOT = Path(__file__).parent.parent
DEFS = json.loads((ROOT / "schemas" / "defs.json").read_text())["$defs"]
INTERFACE = (ROOT / "docs" / "interface.md").read_text()


def test_codes_match_the_schema_enum() -> None:
    assert set(errors.EXIT_CODES) == set(DEFS["error_code"]["enum"])


def test_reasons_match_the_schema_enum() -> None:
    every = set().union(*errors.REASONS.values())
    assert every == set(DEFS["error_reason"]["enum"])


def test_details_keys_match_the_schema() -> None:
    assert errors.DETAILS_KEYS == set(DEFS["error_details"]["properties"])


def test_exit_codes_match_the_interface_table() -> None:
    table = INTERFACE.split("## Exit codes", 1)[1].split("`details` keys are closed", 1)[0]
    documented: dict[str, int] = {}
    for line in table.splitlines():
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 4 or not re.fullmatch(r"\d+( to \d+)?", cells[0]):
            continue
        codes = re.findall(r"`([a-z_]+)`", cells[1])
        if "to" in cells[0]:
            first = int(cells[0].split(" to ")[0])
            for offset, code in enumerate(codes):
                documented[code] = first + offset
        else:
            for code in codes:
                documented[code] = int(cells[0])
    for code, number in documented.items():
        assert errors.EXIT_CODES[code] == number, code
    assert set(documented) <= set(errors.EXIT_CODES)


def test_unknown_code_reason_and_details_key_are_programming_errors() -> None:
    with pytest.raises(ValueError):
        CliError("nope", "x")
    with pytest.raises(ValueError):
        CliError("usage", "x", reason="declined")
    with pytest.raises(ValueError):
        CliError("usage", "x", reason="invalid_argument", details={"password": "x"})


@pytest.mark.parametrize("code", ["usage", "refused", "artifact_invalid", "invalid_config"])
def test_exits_2_20_22_need_a_reason(code: str) -> None:
    with pytest.raises(ValueError):
        CliError(code, "x")


def test_envelope_shape_and_closed_details() -> None:
    err = CliError(
        "tool_missing", "ticketctl not found", details={"tool": "ticketctl", "install": "x"}
    )
    doc = envelope(err, sanitize)
    assert doc == {
        "error": {
            "code": "tool_missing",
            "message": "ticketctl not found",
            "reason": None,
            "retryable": False,
            "outcome_unknown": False,
            "draft_id": None,
            "details": {"tool": "ticketctl", "install": "x"},
        }
    }


def test_envelope_sanitizes_message_and_nested_details() -> None:
    err = CliError(
        "lower_failed",
        "bad \x1b[0m text",
        details={"lower_error": {"message": "x‮y"}, "candidates": ["a\x00b"]},
    )
    body = envelope(err, sanitize)["error"]
    blob = json.dumps(body, ensure_ascii=True)
    assert "\\u001b" not in blob and "\\u202e" not in blob and "\\u0000" not in blob


def test_envelope_message_is_capped() -> None:
    body = envelope(CliError("internal", "x" * 5000), sanitize)["error"]
    assert len(body["message"]) == 4096


def test_retryable_and_outcome_unknown_defaults() -> None:
    assert CliError("unavailable", "x", reason="locked").retryable
    unknown = CliError("outcome_unknown", "x")
    assert unknown.retryable and unknown.outcome_unknown
    assert not CliError("draft_not_found", "x").retryable


def _make(code: str, **kw: object) -> CliError:
    reasons = errors.REASONS.get(code, frozenset())
    reason = sorted(reasons)[0] if reasons else None
    return CliError(code, "m", reason=reason, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize("code", sorted(errors.EXIT_CODES))
def test_retryable_flag_per_code(code: str) -> None:
    assert _make(code).retryable is (code in ("unavailable", "outcome_unknown"))
    assert _make(code, retryable=True).retryable is True
    assert _make(code).outcome_unknown is (code == "outcome_unknown")


@pytest.mark.parametrize("code", sorted(errors.EXIT_CODES))
def test_every_code_makes_a_schema_valid_envelope(code: str) -> None:
    assert_envelope(envelope(_make(code), sanitize))


def test_envelope_with_every_details_member_is_schema_valid_and_capped() -> None:
    err = CliError(
        "lower_failed",
        "\x01" * 4096,
        details={
            "candidates": ["\x01" * 300] * 3,
            "config_key": "k" * 300,
            "hook_stderr": "\x02" * 5000,
            "tool": "wtctl",
            "found": None,
            "minimum": "1.0",
            "install": "i",
        },
    )
    doc = envelope(err, sanitize)
    assert len(doc["error"]["message"]) <= 4096
    assert_envelope(doc)


@pytest.mark.parametrize(
    "details",
    [
        {"candidates": "abc"},
        {"candidates": [1]},
        {"candidates": ["x"] * 201},
        {"config_key": 5},
        {"hook_stderr": b"x"},
        {"tool": "other"},
        {"tool": ["a"]},
        {"found": 3},
        {"required_fields": ["x"]},
        {"required_fields": [{"name": "a"}]},
        {"required_fields": [{"name": "a", "kind": "k", "extra": 1}]},
        {"required_fields": [{"name": "a" * 101, "kind": "k"}]},
        {"required_fields": [{"name": "a", "kind": "k", "allowed_values": "v"}]},
        {"required_fields": [{"name": "a", "kind": "k", "allowed_values": [1]}]},
        {"existing_key": "abc-1"},
        {"existing_key": "A-1\n"},
        {"key": "PROJ"},
        {"plan": []},
    ],
)
def test_details_with_wrong_value_types_are_programming_errors(details: dict) -> None:
    with pytest.raises(ValueError):
        CliError("internal", "x", details=details)


def test_envelope_error_member_wins_over_the_results_own() -> None:
    err = CliError("internal", "x", result={"draft": {}, "error": None})
    assert envelope(err, sanitize)["error"]["code"] == "internal"


def test_ambiguous_draft_candidates_are_sorted() -> None:
    assert errors.ambiguous_draft(["b", "a"]).details["candidates"] == ["a", "b"]


@pytest.mark.parametrize("ref", ["ab%def", "ab_def", "ab*def", "ab?def", "ab[def", "ABCDEF"])
def test_draft_ref_grammar_rejects_pattern_characters_and_uppercase(ref: str) -> None:
    import argparse

    from ticket_create import grammars

    with pytest.raises(argparse.ArgumentTypeError):
        grammars.draft_ref(ref)
    with pytest.raises(CliError):  # and the resolver never treats them as a pattern
        resolve_draft_id(ref, [A])


# --- draft id resolution -------------------------------------------------------

A = "0123456789abcdef" * 2
B = "0123450123456789" * 2


def test_full_id_and_unique_prefix_resolve() -> None:
    assert resolve_draft_id(A, [A, B]) == A
    assert resolve_draft_id("012345" + "6", [A, B]) == A
    assert resolve_draft_id("0123450", [A, B]) == B


def test_no_match_is_exit_10() -> None:
    with pytest.raises(CliError) as exc:
        resolve_draft_id("ffffff", [A, B])
    assert (exc.value.exit_code, exc.value.code) == (10, "draft_not_found")
    with pytest.raises(CliError) as exc:
        resolve_draft_id("f" * 32, [A])
    assert exc.value.exit_code == 10 and exc.value.draft_id == "f" * 32


def test_several_matches_is_exit_21_with_sorted_candidates() -> None:
    with pytest.raises(CliError) as exc:
        resolve_draft_id("012345", [B, A, "ff" * 16])
    err = exc.value
    assert (err.exit_code, err.code, err.reason) == (21, "ambiguous_draft", None)
    assert err.details == {"candidates": sorted([A, B])}


def test_candidates_are_capped_at_200() -> None:
    ids = [f"abcdef{i:026x}" for i in range(250)]
    with pytest.raises(CliError) as exc:
        resolve_draft_id("abcdef", ids)
    assert len(exc.value.details["candidates"]) == 200


def test_a_prefix_never_matches_by_substring() -> None:
    with pytest.raises(CliError):
        resolve_draft_id("123456", [A])


def test_resolve_all_dedupes_and_fails_on_the_first_bad_ref() -> None:
    assert resolve_all(["012345", A], [A, "ff" * 16]) == [A]
    with pytest.raises(CliError) as exc:
        resolve_all([A, "eeeeee"], [A])
    assert exc.value.exit_code == 10


@pytest.mark.parametrize(
    "details",
    [
        {"required_fields": [{"name": "a", "kind": "k"}]},
        {"required_fields": [{"name": "a", "kind": "k", "allowed_values": None}]},
        {"required_fields": [{"name": "a", "kind": "k", "allowed_values": ["x", "y"]}]},
        {"existing_key": "PROJ_1-42", "key": "AB-7"},
    ],
)
def test_details_that_match_the_schema_are_accepted(details: dict) -> None:
    CliError("internal", "x", details=details)
