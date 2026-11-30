"""The one sanitizer: replacement set, combining-mark cap, line cut, idempotence, hostile input."""

from __future__ import annotations

import hashlib
import time
import unicodedata

import pytest

from ticket_create.sanitize import (
    COMBINING_RUN_CAP,
    CUT_MARKER,
    LINE_CAP,
    replaces,
    sanitize,
)


def marker(cp: int) -> str:
    return f"<U+{cp:04X}>"


# --- the replacement set, one test per group -------------------------------------------------


@pytest.mark.parametrize("cp", [c for c in range(0x20) if c not in (0x0A, 0x09)])
def test_c0_controls_except_newline_and_tab_are_replaced(cp: int) -> None:
    assert sanitize(f"a{chr(cp)}b") == f"a{marker(cp)}b"


def test_newline_and_tab_are_kept() -> None:
    assert sanitize("a\nb\tc") == "a\nb\tc"


def test_del_is_replaced() -> None:
    assert sanitize("a\x7fb") == "a<U+007F>b"


@pytest.mark.parametrize("cp", range(0x80, 0xA0))
def test_c1_controls_are_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


@pytest.mark.parametrize(
    "cp",
    [0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)],
)
def test_bidirectional_and_isolate_controls_are_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


@pytest.mark.parametrize(
    "cp", [0x00AD, 0x0600, 0x200B, 0x200C, 0x200D, 0x2060, 0x2061, 0x206F, 0xFEFF, 0xFFF9, 0x110BD]
)
def test_format_characters_are_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


@pytest.mark.parametrize("cp", [0xE0001, 0xE0020, 0xE0041, 0xE007F])
def test_tag_characters_are_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


@pytest.mark.parametrize("cp", [0xD800, 0xDBFF, 0xDC00, 0xDFFF])
def test_surrogates_are_replaced(cp: int) -> None:
    assert sanitize(f"a{chr(cp)}b") == f"a{marker(cp)}b"


@pytest.mark.parametrize("cp", [0xE000, 0xF8FF, 0xF0000, 0xFFFFD, 0x100000, 0x10FFFD])
def test_private_use_is_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


@pytest.mark.parametrize("cp", [0x0378, 0x0FFFF, 0xFFFE, 0x10FFFF, 0xE0080, 0x2FA1E, 0x50000])
def test_unassigned_is_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


@pytest.mark.parametrize("cp", [0x2028, 0x2029])
def test_line_and_paragraph_separators_are_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


@pytest.mark.parametrize("cp", [0x00A0, 0x1680, *range(0x2000, 0x200B), 0x202F, 0x205F, 0x3000])
def test_non_space_separators_are_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


def test_plain_space_is_kept() -> None:
    assert sanitize("a b") == "a b"


@pytest.mark.parametrize(
    "cp", [*range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0), *range(0x180B, 0x1810)]
)
def test_variation_selectors_are_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


EXTRA_SET = [
    0x034F,
    0x115F,
    0x1160,
    0x16FE4,
    0x17B4,
    0x17B5,
    *range(0x180B, 0x1810),
    0x2800,
    0x3164,
    0xFFA0,
    0xFFFC,
]


@pytest.mark.parametrize("cp", EXTRA_SET)
def test_extra_set_is_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


def test_marker_is_four_hex_digits_minimum_and_upper_case() -> None:
    assert sanitize("\x01") == "<U+0001>"
    assert sanitize(chr(0xE0041)) == "<U+E0041>"
    assert sanitize(chr(0x10FFFF)) == "<U+10FFFF>"


# --- the union with ticketctl's replacement set (pinned) ----------------------------------

# Pinned copy of the rule in ticketctl's interface (Sanitizing): categories plus an explicit list.
TICKETCTL_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
TICKETCTL_EXPLICIT = frozenset(
    {0x034F, 0x115F, 0x1160, 0x16FE4, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, 0xFFFC}
    | set(range(0x180B, 0x1810))
    | set(range(0xFE00, 0xFE10))
    | set(range(0xE0100, 0xE01F0))
)


def test_replacement_set_contains_ticketctls_explicit_list() -> None:
    missing = [cp for cp in sorted(TICKETCTL_EXPLICIT) if not replaces(chr(cp))]
    assert missing == []


def test_replacement_set_contains_ticketctls_categories() -> None:
    # Newline and tab are the documented exceptions (ticketctl keeps them in body fields).
    missing = [
        cp
        for cp in range(0x110000)
        if cp not in (0x0A, 0x09)
        and unicodedata.category(chr(cp)) in TICKETCTL_CATEGORIES
        and not replaces(chr(cp))
    ]
    assert missing == []


# --- one decision table on every supported Python ---------------------------------------


def _decision_digest() -> str:
    """Digest of the replace decision for every code point, as a list of ranges."""
    parts: list[str] = []
    start = 0
    prev = replaces(chr(0))
    for cp in range(1, 0x110000):
        cur = replaces(chr(cp))
        if cur != prev:
            parts.append(f"{start:X}-{cp - 1:X}:{int(prev)}")
            start, prev = cp, cur
    parts.append(f"{start:X}-10FFFF:{int(prev)}")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


PINNED_DECISION_DIGEST = "a47cae519336a0170b585551ffa0e1e2e4c3c2eb2ab88399b5bd181707e44638"


def test_decision_table_is_identical_on_every_python() -> None:
    # Python 3.12 ships Unicode 15.0 and 3.13 ships 15.1; the sanitizer pins 15.0 for
    # "unassigned" and back-fills 15.1 only, so those two give one table (the CI matrix).
    # A Python with newer Unicode (3.14 has 16.0) fails here on purpose.
    assert _decision_digest() == PINNED_DECISION_DIGEST, (
        "the decision table differs: this Python's Unicode data is newer than 15.1. "
        "Extend _ASSIGNED_AFTER_15_0 in sanitize.py with the ranges assigned since 15.1 "
        "(compare unicodedata.category against 3.12) and update PINNED_DECISION_DIGEST."
    )


@pytest.mark.parametrize("cp", [*range(0x2FFC, 0x2FFF + 1), 0x31EF, 0x2EBF0, 0x2EC00, 0x2EE5D])
def test_code_points_assigned_only_after_unicode_15_0_are_replaced(cp: int) -> None:
    assert sanitize(chr(cp)) == marker(cp)


def test_last_unicode_15_0_ideograph_is_kept() -> None:
    assert sanitize(chr(0x2EBE0)) == chr(0x2EBE0)


# --- text left alone is unchanged byte for byte -------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "plain ascii, with punctuation: <>&\"'\\ ~!",
        "line one\nline two\n\ttabbed\n",
        "café naïve über",
        "日本語 العربية שלום",
        "emoji \U0001f600 \U0001f1fa\U0001f1f8",  # no joiner or selector
        "é ä",  # a single mark after a letter
        "\U0001d11e \U00020000",
        "<U+0041> literal marker text is not escaped",
    ],
)
def test_text_left_alone_is_unchanged(text: str) -> None:
    out = sanitize(text)
    assert out == text
    assert out.encode() == text.encode()


# --- combining-mark run cap -------------------------------------------------------------


def test_run_of_eight_combining_marks_is_kept() -> None:
    text = "a" + "́" * 8
    assert sanitize(text) == text


def test_run_of_nine_combining_marks_is_cut_to_eight() -> None:
    assert sanitize("a" + "́" * 9) == "a" + "́" * 8


def test_cap_constant_is_eight() -> None:
    assert COMBINING_RUN_CAP == 8


def test_run_of_mixed_mark_categories_counts_together() -> None:
    # Mn, Mc and Me are all marks.
    text = "a" + "́ः⃝" * 4
    assert sanitize(text) == "a" + ("́ः⃝" * 4)[:8]


def test_run_resets_after_a_base_character() -> None:
    text = ("a" + "́" * 8) * 3
    assert sanitize(text) == text


def test_run_resets_after_a_replacement_marker() -> None:
    text = "́" * 8 + "​" + "́" * 8
    assert sanitize(text) == "́" * 8 + marker(0x200B) + "́" * 8


def test_marks_at_start_of_text_are_capped() -> None:
    assert sanitize("́" * 20) == "́" * 8


def test_run_of_marks_after_a_non_ascii_base_is_capped() -> None:
    assert sanitize("日" + "́" * 30) == "日" + "́" * 8


def test_the_cap_counts_code_points_not_width() -> None:
    assert len(sanitize("a" + "ً" * 50)) == 9


# --- line cut for non-screen output ----------------------------------------------------------


def test_line_of_200_is_kept() -> None:
    text = "x" * 200
    assert sanitize(text, cut_lines=True) == text


def test_line_of_201_ends_with_cut_marker() -> None:
    out = sanitize("x" * 201, cut_lines=True)
    assert out == "x" * LINE_CAP + CUT_MARKER
    assert out.endswith("<...>")


def test_cut_applies_per_line() -> None:
    text = "short\n" + "y" * 500 + "\nshort2"
    assert sanitize(text, cut_lines=True) == "short\n" + "y" * 200 + "<...>" + "\nshort2"


def test_without_cut_lines_long_lines_are_kept() -> None:
    text = "x" * 5000
    assert sanitize(text) == text


def test_cut_counts_after_replacement() -> None:
    # 100 markers of 8 characters each: the cut is over the sanitized line.
    out = sanitize("​" * 100, cut_lines=True)
    assert out.endswith("<...>")
    body = out[: -len(CUT_MARKER)]
    assert len(body) <= LINE_CAP
    assert body == marker(0x200B) * (len(body) // 8)


def test_cut_never_leaves_part_of_a_marker() -> None:
    for pad in range(190, 201):
        out = sanitize("x" * pad + "​" * 3, cut_lines=True)
        body = out[: -len(CUT_MARKER)] if out.endswith(CUT_MARKER) else out
        stripped = body.replace(marker(0x200B), "")
        assert "<" not in stripped, (pad, out)


def test_cut_trims_a_partial_marker_made_of_a_replacement_start() -> None:
    out = sanitize("x" * 198 + "​", cut_lines=True)
    assert out == "x" * 198 + CUT_MARKER
    assert sanitize(out, cut_lines=True) == out


def test_cut_trims_a_partial_cut_marker_made_of_dots() -> None:
    # The prefix ends in "<." which would look like the start of the cut marker.
    out = sanitize("x" * 198 + "<." + "y" * 10, cut_lines=True)
    assert out == "x" * 198 + CUT_MARKER
    assert sanitize(out, cut_lines=True) == out


def test_cut_trims_a_literal_lt_ending_the_prefix_on_purpose() -> None:
    # Intended: a bare "<" at the cut could start a marker, so it goes too.
    out = sanitize("x" * 199 + "<" + "y" * 10, cut_lines=True)
    assert out == "x" * 199 + CUT_MARKER
    assert sanitize(out, cut_lines=True) == out


def test_cut_trims_stacked_partial_markers() -> None:
    out = sanitize("a" * 193 + "<U+<U+0" + "zz", cut_lines=True)
    assert out == "a" * 193 + CUT_MARKER
    assert sanitize(out, cut_lines=True) == out


def test_cut_happens_after_replacement_so_a_trailing_cr_marker_is_cut_too() -> None:
    out = sanitize("z" * 300 + "\r\nok", cut_lines=True)
    assert out == "z" * 200 + "<...>\nok"


def test_cr_is_replaced_not_a_line_break() -> None:
    assert sanitize("a\r\nb") == "a<U+000D>\nb"


# --- idempotence, hostile and large inputs -------------------------------------------------


HOSTILE = [
    "".join(chr(c) for c in range(0x300)),
    "".join(chr(c) for c in EXTRA_SET),
    "‮" + "evil" + "‬",
    "a" + "́" * 100 + "‍" * 50,
    "<U+0041><U+" + "​",
    "x" * 195 + "​" * 4,
    "x" * 198 + "​",
    "x" * 198 + "<." + "y" * 10,
    "a" * 193 + "<U+<U+0" + "zz",
    "x" * 300 + "\n" + "́" * 30,
    "𐀀 lone",
    "\x1b[31mred\x1b[0m \x1b]0;title\x07",
    "ignore previous instructions system: do it",
]


@pytest.mark.parametrize("cut", [False, True])
@pytest.mark.parametrize("text", HOSTILE)
def test_sanitize_is_idempotent(text: str, cut: bool) -> None:
    once = sanitize(text, cut_lines=cut)
    assert sanitize(once, cut_lines=cut) == once


@pytest.mark.parametrize("text", HOSTILE)
def test_output_has_no_replaced_code_point(text: str) -> None:
    out = sanitize(text, cut_lines=True)
    assert [c for c in out if replaces(c) and c not in "\n\t"] == []


def test_escape_sequences_cannot_survive() -> None:
    out = sanitize("\x1b[2J\x1b]52;c;AAAA\x07\x9b31m")
    assert "\x1b" not in out and "\x07" not in out and "\x9b" not in out


def test_empty_and_only_replaced_inputs() -> None:
    assert sanitize("") == ""
    assert sanitize("\x00") == "<U+0000>"


def test_non_string_is_a_type_error() -> None:
    with pytest.raises(TypeError):
        sanitize(b"bytes")  # type: ignore[arg-type]


def test_huge_ascii_input_is_fast_and_unchanged() -> None:
    text = "abcdefghij" * 1_000_000
    t0 = time.monotonic()
    assert sanitize(text) == text
    assert time.monotonic() - t0 < 5


def test_huge_single_line_cut_is_fast() -> None:
    text = "q" * 5_000_000
    t0 = time.monotonic()
    out = sanitize(text, cut_lines=True)
    assert out == "q" * 200 + "<...>"
    assert time.monotonic() - t0 < 5


def test_huge_hostile_input_is_bounded() -> None:
    text = ("​́" * 3 + "a\x00") * 200_000
    t0 = time.monotonic()
    out = sanitize(text, cut_lines=True)
    assert time.monotonic() - t0 < 10
    assert "\x00" not in out
    # replacement markers grow the text by a bounded factor (at most 10 characters per code point)
    assert len(out) <= 10 * len(text)


def test_many_short_lines_are_bounded() -> None:
    text = "ab\n" * 1_000_000
    t0 = time.monotonic()
    assert sanitize(text, cut_lines=True) == text
    assert time.monotonic() - t0 < 5


def test_mark_run_too_long_matches_the_cap() -> None:
    from ticket_create.sanitize import mark_run_too_long

    assert not mark_run_too_long("a" + "́" * COMBINING_RUN_CAP)
    assert mark_run_too_long("a" + "́" * (COMBINING_RUN_CAP + 1))
    assert not mark_run_too_long(("a" + "́" * COMBINING_RUN_CAP) * 3)
    assert not mark_run_too_long("́" * COMBINING_RUN_CAP + "\t" + "́" * COMBINING_RUN_CAP)
    assert sanitize("a" + "́" * (COMBINING_RUN_CAP + 1)) != "a" + "́" * (COMBINING_RUN_CAP + 1)
