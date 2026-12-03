"""The review screen renderer: items, facts and the closed prompt lines (issue #32).

Unit tests draw into the terminal model through a recording tty; the pseudo-terminal tests run
the real renderer in ``pty_child.py`` (mode ``rv-screen``) with the real prompt.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from ticket_create import review
from ticket_create.review import (
    GUTTER,
    MAX_FACTS,
    REFUSED_PROMPT,
    FactValues,
    Item,
    build_facts,
    build_items,
    cell_width,
    gutter,
    render_screen,
    suggested_value,
)
from ticket_create.sanitize import sanitize
from ticket_create.screen_state import derive_screen, prompt_line
from ticket_create.ticketctl_client import CreatePlan

from .pty_session import PtySession
from .terminal import Emulator
from .test_screen_state import already as ss_already
from .test_screen_state import blocked as ss_blocked
from .test_screen_state import draft as ss_draft
from .test_screen_state import ready as ss_ready

CHILD = str(Path(__file__).parent / "pty_child.py")
Pty = Callable[..., PtySession]

ROOT = Path(__file__).parent.parent

# The closed lines come from screen_state.prompt_line; the escalation and sprint lines belong to
# the loop (#35) and stay literal. test_the_closed_prompt_lines_are_the_interface_table guards
# drift.
READY = prompt_line(derive_screen(ss_ready(), ss_draft()))
CUT = prompt_line(derive_screen(ss_ready(), ss_draft()), 3).replace("3", "{k}", 1)
BLOCKED = prompt_line(derive_screen(ss_blocked("empty_body"), ss_draft()))
EXISTS_KEY = prompt_line(derive_screen(ss_already("KEY-1"), ss_draft()))
EXISTS_NOKEY = prompt_line(derive_screen(ss_already(None), ss_draft()))
ESCALATION = "A hook asked for review. Override and create? [y/N]"
SPRINT = "Add KEY-1 to sprint? [y/N]"
ALL_PROMPTS = [READY, CUT.format(k=3), BLOCKED, EXISTS_KEY, EXISTS_NOKEY, ESCALATION, SPRINT]


def child(*args: str) -> list[str]:
    return [sys.executable, "-I", CHILD, "rv-screen", *args]


def values(**over: object) -> FactValues:
    base: dict[str, object] = {
        "site": "s1",
        "project": "PRJ",
        "repo": "r1",
        "type": "Task",
        "parent": None,
        "assignee": "me",
        "labels": 2,
        "fields": 1,
        "sprint_id": None,
        "sprint_board": None,
        "origin": "interactive",
        "overridden": (),
        "warnings": (),
        "plan": "ab" * 8,
        "title": "A title",
        "earlier_attempts": None,
    }
    base.update(over)
    return FactValues(**base)  # type: ignore[arg-type]


class RecordingTty:
    def __init__(self) -> None:
        self.data: list[str] = []

    def write(self, text: str) -> None:
        self.data.append(text)

    @property
    def text(self) -> str:
        return "".join(self.data)


def draw_model(
    items: list[Item],
    facts: list[str],
    prompt: str,
    rows: int = 24,
    cols: int = 80,
) -> tuple[Emulator, review.Drawn, str]:
    tty = RecordingTty()
    drawn = render_screen(tty, items, facts, lambda k: prompt, rows=rows, cols=cols)  # type: ignore[arg-type]
    emu = Emulator(rows, cols)
    emu.feed(tty.text + drawn.prompt)  # the caller's prompt() writes it, autowrap on
    return emu, drawn, tty.text


# --- build_facts -------------------------------------------------------------------------


def test_the_facts_are_one_row_each_in_the_documented_order() -> None:
    rows = build_facts(
        values(
            parent="PRJ-9",
            sprint_id=7,
            sprint_board='B"1',
            origin="draft",
            overridden=("title", "type"),
            warnings=(("body_differs", 1), ("previous_attempt_unknown", 2)),
            earlier_attempts="earlier attempts: 1 (PRJ-1)",
            links=2,
        ),
        80,
    )
    assert [r.split(":")[0] for r in rows] == [
        "site",
        "project",
        "repo",
        "type",
        "parent",
        "assignee",
        "labels",
        "fields",
        "links",
        "sprint",
        "origin",
        "overridden",
        "warnings",
        "plan",
        "title",
        "earlier attempts",
    ]
    assert len(rows) == MAX_FACTS == 16  # the links row is the sixteenth
    assert 'sprint: id 7 board "B\\"1"' in rows
    assert "warnings: body_differs 1, previous_attempt_unknown 2" in rows
    assert "overridden: title, type" in rows
    assert "labels: 2" in rows and "fields: 1" in rows


def test_absent_optional_facts_are_left_out() -> None:
    rows = build_facts(values(), 80)
    assert len(rows) == 10
    assert not any(r.startswith(("parent", "sprint", "warnings", "earlier", "links")) for r in rows)


def test_the_origin_row_is_always_shown() -> None:
    for origin in ("interactive", "headless"):
        assert f"origin: {origin}" in build_facts(values(origin=origin), 80)


def test_type_and_title_are_quoted_and_escaped() -> None:
    rows = build_facts(values(type='We"ird\\', title='say "hi" \\ there'), 80)
    assert 'type: "We\\"ird\\\\"' in rows
    assert 'title: "say \\"hi\\" \\\\ there" (16 chars)' in rows


def test_a_long_title_is_clipped_to_one_row_and_keeps_its_length() -> None:
    title = "t" * 500
    rows = build_facts(values(title=title), 40)
    row = next(r for r in rows if r.startswith("title:"))
    assert cell_width(row) <= 39
    assert row.endswith('" (500 chars)')
    assert "<...>" in row


def title_row(title: str, cols: int) -> str:
    return next(r for r in build_facts(values(title=title), cols) if r.startswith("title:"))


@pytest.mark.parametrize("cols", [40, 80])
@pytest.mark.parametrize(
    "title",
    ['"' * 500, "\\" * 500, "中" * 3 + '"' * 40 + "中\\" * 200, '"中' * 300],
    ids=["quotes", "backslashes", "mixed-wide-start", "mixed-wide-quotes"],
)
def test_an_escape_heavy_title_is_refit_to_one_row(title: str, cols: int) -> None:
    row = title_row(title, cols)
    assert cell_width(row) <= cols - 1
    assert row.endswith(f'" ({len(title)} chars)')
    assert "<...>" in row
    body = row[len('title: "') : -len(f'" ({len(title)} chars)')]
    assert not re.search(r'(?<!\\)(\\\\)*"', body.replace("<...>", ""))  # every quote is escaped


def test_a_two_megabyte_title_is_fitted_from_a_prefix_and_keeps_its_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cols = 80
    big = '"a\\' * 700_000
    same_prefix = big[:cols] + "z" * (len(big) - cols)  # the same length, the same first row
    measured: list[int] = []
    real = review.sanitize

    def spy(text: str, **kw: bool) -> str:
        measured.append(len(text))
        return real(text, **kw)

    monkeypatch.setattr(review, "sanitize", spy)
    row = title_row(big, cols)
    # the whole title is sanitized once; the refit loop works on a prefix of at most one row
    assert sum(1 for n in measured if n > cols) == 1
    assert row.endswith(f"({len(big)} chars)")
    assert row == title_row(same_prefix, cols)


def test_the_closed_prompt_lines_are_the_interface_table() -> None:
    doc = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    closed = [
        READY,
        CUT.format(k=3).replace("3", "K", 1),
        BLOCKED,
        EXISTS_KEY.replace("KEY-1", "KEY"),
        EXISTS_NOKEY,
        ESCALATION,
        SPRINT.replace("KEY-1", "KEY"),
        REFUSED_PROMPT,
    ]
    for line in closed:
        assert f"`{line}`" in doc, line


def test_every_fact_row_is_at_most_c_minus_1_cells_and_single_line() -> None:
    rows = build_facts(
        values(site="s\n" * 100, project="中" * 80, repo="\x1b[2Jr", plan="p" * 200), 40
    )
    assert all(cell_width(r) <= 39 for r in rows)
    assert all("\n" not in r and "\x1b" not in r for r in rows)


# --- build_items -------------------------------------------------------------------------


def test_the_items_come_in_the_fixed_order() -> None:
    items = build_items(
        title="T",
        body="B",
        notes="N",
        fields=(("f1", "v1"), ("f2", "v2")),
        labels=("l1", "l2"),
        assignee="acct-1",
        suggestions=(("type", "Bug"),),
        sprint_name="Sprint 4",
        existing_ticket="Task: Old",
        reason="no good",
        hint="pass --parent",
        hooks=("h1", 'h"2'),
        duplicates=("PRJ-1 one", "PRJ-2 two"),
    )
    assert [i.label for i in items] == [
        "title",
        "body",
        "notes",
        "field f1",
        "field f2",
        "labels",
        "assignee",
        "suggested type",
        "sprint",
        "existing ticket",
        "reason",
        "hooks",
        "possible duplicates",
    ]
    by = {i.label: i.text for i in items}
    assert by["labels"] == "l1, l2"
    assert by["reason"] == "no good\npass --parent"
    assert by["hooks"] == '"h1", "h\\"2"'
    assert by["possible duplicates"] == "PRJ-1 one\nPRJ-2 two"


def test_empty_and_sentinel_items_are_left_out() -> None:
    for assignee in (None, "me", "none"):
        items = build_items(title="T", body="B", assignee=assignee)
        assert [i.label for i in items] == ["title", "body"]
    assert [i.label for i in build_items(title="T", body="B", notes="")] == ["title", "body"]


def test_a_reason_without_a_hint_is_the_provider_text_alone() -> None:
    items = build_items(title="T", body="B", reason="why")
    assert items[-1] == Item("reason", "why")


@pytest.mark.parametrize(
    ("field", "stored", "fixed", "expected"),
    [
        ("type", "Bug", (), "Bug"),
        ("type", None, (), "none"),
        ("parent", "PRJ-3", (), "PRJ-3"),
        ("parent", None, (), "none"),
        ("ticket_labels", ["a", "b"], ("x",), "a, b"),
        ("ticket_labels", None, ("x", "y"), "omitted x, y"),
        ("ticket_labels", None, (), "omitted "),
    ],
)
def test_suggested_values(
    field: str, stored: object, fixed: tuple[str, ...], expected: str
) -> None:
    assert suggested_value(field, stored, fixed) == expected


# --- gutter ------------------------------------------------------------------------------


def test_gutter_folds_any_text_behind_the_bar() -> None:
    rows = gutter("a\x1b[2J\nb" + "c" * 100, 40)
    assert all(r.startswith(GUTTER) and cell_width(r) <= 40 for r in rows)
    assert not any("\x1b" in r for r in rows)


def test_gutter_works_at_five_columns_and_refuses_fewer() -> None:
    rows = gutter("abcdef", 5)
    assert rows == [GUTTER + "ab", GUTTER + "cd", GUTTER + "ef"]
    assert all(cell_width(r) <= 5 for r in rows)
    with pytest.raises(ValueError):
        gutter("abc", 4)


# --- render_screen on the terminal model ---------------------------------------------------


def test_a_ready_screen_has_items_then_facts_then_the_prompt_and_restores_autowrap() -> None:
    items = [Item("title", "T"), Item("body", "B")]
    facts = ["site: s1", "plan: ab"]
    emu, drawn, raw = draw_model(items, facts, READY)
    lines = [ln for ln in emu.lines() if ln]
    assert lines == [GUTTER + "title: T", GUTTER + "body: B", "site: s1", "plan: ab", READY]
    assert drawn.prompt == READY + " "
    assert drawn.refused is False and drawn.cut == 0 and drawn.answers is None
    assert raw.rfind("\x1b[?7h") > raw.rfind("plan: ab")  # autowrap on after the last fact
    assert raw.index("\x1b[?7l") < raw.index("title: T")
    assert emu.autowrap is True
    assert not emu.unhandled


def test_only_clear_and_autowrap_sequences_are_written() -> None:
    _, _, raw = draw_model([Item("title", "T" * 4000)], ["site: s"], READY)
    import re

    seqs = set(re.findall("\x1b\\[[0-9;?]*[A-Za-z]", raw))
    assert seqs <= {"\x1b[?7l", "\x1b[?7h", "\x1b[H", "\x1b[2J"}


def test_the_screen_never_exceeds_the_row_budget() -> None:
    items = [Item(f"field f{i}", "v" * 900) for i in range(5)]
    facts = [f"fact {i}" for i in range(9)]
    for rows in (22, 24, 40):
        emu, drawn, _ = draw_model(items, facts, READY, rows=rows)
        assert not drawn.refused
        used = [ln for ln in emu.lines() if ln]
        assert len(used) <= rows - 1  # one spare row, and nothing scrolled off
        assert used[-1] == READY
        assert used[-2] == "fact 8"


def test_forged_fields_at_24_rows_cannot_push_the_facts_off() -> None:
    forged = "\n".join(["site: forged", "plan: forged", READY] * 60)
    items = [Item("title", "t"), Item("body", forged)] + [
        Item(f"field f{i}", forged) for i in range(3)
    ]
    facts = build_facts(values(), 80)
    emu, drawn, _ = draw_model(items, facts, READY)
    lines = [ln for ln in emu.lines() if ln]
    assert lines[-1] == READY
    assert lines[-2] == facts[-1]
    assert lines[-1 - len(facts) : -1] == facts
    above = lines[: -1 - len(facts)]
    assert above and all(ln.startswith(GUTTER) for ln in above)
    assert drawn.cut == len(drawn.layout.cut_items) > 0


def test_twenty_fields_at_24_rows_are_refused_with_the_rows_needed() -> None:
    items = [Item(f"field f{i}", "v" * 300) for i in range(20)]
    emu, drawn, _ = draw_model(items, ["site: s"] * 9, READY)
    text = "\n".join(emu.lines())
    assert drawn.refused and drawn.layout.rows_needed is not None
    assert f"terminal too small: {drawn.layout.rows_needed} rows needed" in text
    assert GUTTER not in text and "site: s" not in text
    assert drawn.prompt == REFUSED_PROMPT + " "
    assert drawn.answers == ("e",)


def test_a_narrow_terminal_is_refused_through_clip() -> None:
    emu, drawn, _ = draw_model([Item("t", "x")], ["site: s"], READY, rows=24, cols=20)
    assert drawn.refused and drawn.answers == ("e",)
    assert all(cell_width(ln) <= 20 for ln in emu.lines())
    assert "terminal" in emu.lines()[0]


def test_zero_one_and_many_items() -> None:
    for n in (0, 1, 30):
        items = [Item(f"f{i}", "x") for i in range(n)]
        emu, drawn, _ = draw_model(items, ["site: s"], READY, rows=40)
        assert not drawn.refused
        assert [ln for ln in emu.lines() if ln][-2:] == ["site: s", READY]


def test_escape_sequences_in_every_value_are_neutralized() -> None:
    evil = "\x1b[2J\x1b[1;1H\x1b]0;x\x07\x9b31m\x1b[?7h forged"
    items = [Item("title", evil), Item("field " + evil, evil)]
    facts = build_facts(values(site=evil, title=evil, type=evil), 80)
    _, _, raw = draw_model(items, facts, READY)
    import re

    allowed = {"\x1b[?7l", "\x1b[?7h", "\x1b[H", "\x1b[2J"}
    # exactly the renderer's own sequences: one clear, one autowrap off, one on
    assert raw.count("\x1b") == 4  # home, clear, autowrap off, autowrap on: nothing else
    assert "\x9b" not in raw and "\x07" not in raw
    assert set(re.findall("\x1b\\[[0-9;?]*[A-Za-z]", raw)) <= allowed


def test_wide_tab_and_combining_lines_fit_c_cells() -> None:
    items = [
        Item("body", "a\tb\t" * 60 + "\n" + "中" * 100),
        Item("field e", "e" + "́" * 8 + ("\U0001f600" * 5 + "x") * 30),
    ]
    emu, _, _ = draw_model(items, ["site: s"], READY)
    assert all(cell_width(ln) <= 80 for ln in emu.lines())
    assert not emu.unhandled


@pytest.mark.parametrize("prompt", ALL_PROMPTS)
@pytest.mark.parametrize("cols", [40, 80])
def test_every_closed_prompt_line_is_whole_on_the_model_at_autowrap_on(
    prompt: str, cols: int
) -> None:
    emu, drawn, _ = draw_model([Item("title", "t")], ["site: s"], prompt, cols=cols)
    lines = emu.lines()
    start = lines.index("site: s") + 1
    n = len(drawn.prompt) // cols + 1
    shown = "".join(lines[start : start + n])
    assert shown.replace(" ", "") == prompt.replace(" ", "")  # a space at a wrap is not drawn
    assert emu.autowrap is True


def test_the_prompt_row_count_covers_the_prompt_and_the_answer_row() -> None:
    long = EXISTS_KEY
    items = [Item(f"f{i}", "z" * 400) for i in range(4)]
    for cols in (40, 80):
        _, drawn, _ = draw_model(items, ["site: s"] * 5, long, cols=cols)
        assert drawn.layout.budget == 24 - 5 - (len(long + " ") // cols + 1) - 1


def test_the_prompt_for_a_cut_screen_comes_from_the_callback_with_the_cut_count() -> None:
    items = [Item("body", "x" * 3000)]
    tty = RecordingTty()
    seen: list[int] = []

    def prompt_for(k: int) -> str:
        seen.append(k)
        return CUT.format(k=k) if k else READY

    drawn = render_screen(tty, items, ["site: s"], prompt_for, rows=24, cols=80)  # type: ignore[arg-type]
    assert drawn.cut == 1
    assert drawn.prompt == CUT.format(k=1) + " "
    assert 1 in seen


def test_a_cut_prompt_with_more_digits_still_fits_the_budget() -> None:
    items = [Item(f"f{i}", "x" * 3000) for i in range(10)]
    tty = RecordingTty()
    drawn = render_screen(
        tty,  # type: ignore[arg-type]
        items,
        ["site: s"],
        lambda k: CUT.format(k=k) if k else READY,
        rows=40,
        cols=40,
    )
    emu = Emulator(40, 40)
    emu.feed(tty.text + drawn.prompt)
    lines = [ln for ln in emu.lines() if ln]
    assert drawn.cut == 10
    shown = "".join(lines[-(len(drawn.prompt) // 40 + 1) :])
    assert shown.replace(" ", "") == CUT.format(k=10).replace(" ", "")
    assert lines[-(len(drawn.prompt) // 40 + 1) - 1] == "site: s"


def test_render_screen_clips_a_long_fact_itself() -> None:
    emu, _, _ = draw_model([Item("title", "T")], ["x" * 200], READY)
    lines = [ln for ln in emu.lines() if ln]
    fact = lines[-2]
    assert cell_width(fact) <= 79
    assert fact.endswith("<...>")


def test_render_screen_neutralizes_an_escape_in_a_fact_itself() -> None:
    _, _, raw = draw_model([Item("title", "T")], ["site: \x1b[2J forged"], READY)
    assert raw.count("\x1b") == 4  # home, clear, autowrap off and on; none from the fact


def test_render_screen_refuses_no_facts_and_too_many_facts() -> None:
    tty = RecordingTty()
    for facts in ([], ["f"] * (MAX_FACTS + 1)):
        with pytest.raises(ValueError):
            render_screen(tty, [Item("t", "x")], facts, lambda k: READY, rows=24, cols=80)  # type: ignore[arg-type]
    assert tty.data == []  # nothing was drawn
    render_screen(tty, [Item("t", "x")], ["f"] * MAX_FACTS, lambda k: READY, rows=24, cols=80)  # type: ignore[arg-type]


def test_drawn_exposes_the_cut_digests_and_the_refused_answers() -> None:
    _, ready, _ = draw_model([Item("body", "b")], ["site: s"], READY)
    assert ready.cut_digests == frozenset() and ready.answers is None
    _, cut, _ = draw_model([Item("body", "x" * 3000)], ["site: s"], CUT.format(k=1))
    assert len(cut.cut_digests) == 1 and cut.answers is None
    _, refused, _ = draw_model([Item("t", "x")], ["site: s"], READY, cols=20)
    assert refused.answers == ("e",) and refused.cut_digests == frozenset()


def test_a_prompt_with_a_control_and_a_wide_key_is_measured_as_the_terminal_shows_it() -> None:
    key = "\x1b[2J" + "中" * 12
    line = f"A ticket for this draft already exists ({key}). Type accept to record it:"
    items = [Item(f"f{i}", "z" * 400) for i in range(6)]
    for cols in (40, 80):
        tty = RecordingTty()
        drawn = render_screen(tty, items, ["site: s"] * 5, lambda k: line, rows=24, cols=cols)  # type: ignore[arg-type]
        assert "\x1b" not in drawn.prompt and "<U+001B>" in drawn.prompt
        emu = Emulator(24, cols)
        emu.feed(tty.text + drawn.prompt)
        lines = emu.lines()
        assert lines[0].startswith(GUTTER)  # row 0 is still on the screen: nothing scrolled off
        assert emu.scrollback == []
        assert "".join(ln for ln in lines if ln).count("site: s") == 5


def test_an_interrupted_write_still_turns_autowrap_back_on() -> None:
    class Interrupting:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def write(self, text: str) -> None:
            self.calls.append(text)
            if len(self.calls) == 1:
                raise KeyboardInterrupt

    tty = Interrupting()
    with pytest.raises(KeyboardInterrupt):
        render_screen(tty, [Item("t", "x")], ["site: s"], lambda k: READY, rows=24, cols=80)  # type: ignore[arg-type]
    assert tty.calls[-1] == "\x1b[?7h"


def test_at_one_row_the_refusal_and_the_prompt_share_the_only_row() -> None:
    emu, drawn, _ = draw_model([Item("t", "x")], ["site: s"], READY, rows=1, cols=80)
    assert drawn.refused
    lines = emu.lines()
    assert len(lines) == 1
    assert lines[0].startswith("terminal too small")
    assert lines[0].endswith(REFUSED_PROMPT)
    assert emu.scrollback == []
    assert emu.row == 0


def test_at_one_row_a_narrow_prompt_line_alone_is_what_stays() -> None:
    emu, drawn, _ = draw_model([Item("t", "x")], ["site: s"], READY, rows=1, cols=40)
    assert drawn.refused
    assert emu.lines() == [REFUSED_PROMPT]
    assert emu.scrollback == []


# --- pseudo-terminal -------------------------------------------------------------------------


def run(
    pty: Pty,
    tmp_path: Path,
    items: list[tuple[str, str]],
    *,
    facts: list[str] | None = None,
    prompt: str = READY,
    rows: int = 24,
    cols: int = 80,
    ask: bool = True,
    expect: str | None = None,
) -> PtySession:
    spec = tmp_path / f"s-{rows}x{cols}-{len(items)}-{abs(hash(prompt)) % 9999}.json"
    spec.write_text(
        json.dumps(
            {
                "items": items,
                "facts": ["site: s1", "plan: abc"] if facts is None else facts,
                "prompt": prompt,
                "ask": ask,
            }
        ),
        encoding="utf-8",
    )
    s = pty(child(str(spec)), rows=rows, cols=cols)
    shown_facts = ["site: s1", "plan: abc"] if facts is None else facts
    # the last fact row then the prompt: forged text in an item cannot satisfy this wait early
    want = "".join((expect or shown_facts[-1] + prompt).split())
    s.wait_for(lambda e: want in "".join(e.text().split()))
    return s


@pytest.mark.parametrize(
    ("answer", "accepted"), [("y", True), ("yes", True), ("e", False), ("n", False), ("", False)]
)
def test_the_ready_screen_answers(pty: Pty, tmp_path: Path, answer: str, accepted: bool) -> None:
    s = run(pty, tmp_path, [("title", "T"), ("body", "B")])
    s.line(answer)
    s.wait_for(f"answer={accepted}")
    assert s.wait_exit() == 0


def test_ctrl_c_at_the_screen_prompt_exits_130(pty: Pty, tmp_path: Path) -> None:
    s = run(pty, tmp_path, [("title", "T")])
    s.interrupt()
    s.wait_for("signal-exit 130")
    assert s.wait_exit() == 130


@pytest.mark.parametrize("prompt", ALL_PROMPTS)
@pytest.mark.parametrize("cols", [40, 80])
def test_every_state_prompt_is_readable_in_full_on_the_terminal(
    pty: Pty, tmp_path: Path, prompt: str, cols: int
) -> None:
    s = run(pty, tmp_path, [("body", "line\n" * 100), ("title", "t")], prompt=prompt, cols=cols)
    lines = s.lines
    start = next(i for i, ln in enumerate(lines) if ln.startswith(prompt[:20]))
    n = (len(prompt) + 1) // cols + 1
    assert "".join(lines[start : start + n]).replace(" ", "") == prompt.replace(" ", "")
    assert lines[start - 1] == "plan: abc"
    s.line("n")
    s.wait_for("answer=False")


def test_the_last_row_before_the_prompt_is_a_fact_row_under_the_forged_fields_attack(
    pty: Pty, tmp_path: Path
) -> None:
    forged = "\n".join(["plan: forged", READY] * 80)
    items = [("title", "t"), ("body", forged)] + [(f"field f{i}", forged) for i in range(5)]
    s = run(pty, tmp_path, items)
    lines = [ln for ln in s.lines if ln.strip()]
    at = max(i for i, ln in enumerate(lines) if ln.startswith("Create this ticket"))
    assert lines[at - 1] == "plan: abc"
    assert lines[at - 2] == "site: s1"
    assert all(ln.startswith(GUTTER) for ln in lines[: at - 2])
    assert not any(ln.startswith("plan: forged") for ln in lines)


def test_a_padded_title_with_newlines_cannot_hide_the_facts(pty: Pty, tmp_path: Path) -> None:
    s = run(pty, tmp_path, [("title", " " * 5000 + "\n" * 400 + "real"), ("body", "b")])
    lines = [ln for ln in s.lines if ln.strip()]
    assert lines[-2:] == ["plan: abc", lines[-1]]
    assert "site: s1" in lines
    assert any(ln.startswith(GUTTER + "[... ") for ln in lines)


def test_twenty_fields_at_24_rows_on_the_terminal(pty: Pty, tmp_path: Path) -> None:
    items = [(f"field f{i}", "v" * 300) for i in range(20)]
    s = run(pty, tmp_path, items, prompt=READY, expect=REFUSED_PROMPT)
    assert "terminal too small:" in s.screen and "rows needed" in s.screen
    s.line("y")
    s.wait_for("answer=False")


def test_too_small_and_too_narrow_never_offer_y(pty: Pty, tmp_path: Path) -> None:
    # the child passes the state's own prompt; a refusal replaces it with the e-or-cancel line
    s = run(pty, tmp_path, [("body", "x")], prompt=READY, cols=39, expect=REFUSED_PROMPT)
    assert "terminal too narrow: 40 columns needed" in s.screen
    assert "Create this ticket" not in s.screen
    s.line("y")
    s.wait_for("answer=False")


def test_autowrap_off_for_rows_and_on_for_the_prompt(pty: Pty, tmp_path: Path) -> None:
    facts = ["f" * 79, "g" * 79]
    s = run(pty, tmp_path, [("body", "b" * 400)], facts=facts)
    lines = [ln for ln in s.lines if ln.strip()]
    assert "f" * 79 in lines and "g" * 79 in lines
    assert any(cell_width(ln) == 80 for ln in lines if ln.startswith(GUTTER))
    assert s.emulator.autowrap is True
    s.line("n")
    s.wait_for("answer=False")


def test_the_cut_marker_is_clipped_never_folded_at_40_and_80(pty: Pty, tmp_path: Path) -> None:
    for cols in (40, 80):
        s = run(
            pty,
            tmp_path,
            [("body", "x" * 3000), ("notes", "n" * 3000)],
            prompt=CUT.format(k=2),
            cols=cols,
        )
        markers = [ln for ln in s.lines if ln.startswith(GUTTER + "[... ")]
        assert len(markers) == 2 and all(cell_width(m) <= cols for m in markers)
        assert not any(ln.strip().startswith("sha256") for ln in s.lines)


# --- control characters in a prompt line (fix round 2) -------------------------------------


@pytest.mark.parametrize("cols", [40, 80])
def test_a_prompt_with_newlines_and_tabs_is_one_line_and_keeps_row_zero(cols: int) -> None:
    prompt = "k\n" * 30 + "t\t" * 10 + "end:"
    items = [Item(f"f{i}", "z" * 400) for i in range(6)]
    emu, drawn, _ = draw_model(items, ["site: s"] * 5, prompt, cols=cols)
    assert "\n" not in drawn.prompt and "\t" not in drawn.prompt
    assert emu.lines()[0].startswith(GUTTER + "f0")  # nothing scrolled off the top
    # terminal.prompt sanitizes again: what is measured is what is written
    assert sanitize(drawn.prompt) == drawn.prompt


# --- origin ---------------------------------------------------------------------------------


def test_an_empty_origin_is_shown_as_is() -> None:
    assert "origin: " in build_facts(values(origin=""), 80)


# --- the real screen state feeds the renderer -----------------------------------------------


ANSWERS = [ss_ready(), ss_already(), ss_already(None), ss_blocked("empty_body")]


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("big", [False, True])
def test_the_renderer_draws_the_screen_state_prompt(answer: CreatePlan, big: bool) -> None:
    screen = derive_screen(answer, ss_draft())
    items = build_items(title="T", body=("x" * 3000) if big else "B")
    facts = build_facts(values(), 80)
    tty = RecordingTty()
    drawn = render_screen(
        tty,  # type: ignore[arg-type]
        items,
        facts,
        lambda k: prompt_line(screen, k),
        rows=24,
        cols=80,
    )
    cut = drawn.cut if screen.state == "ready" else 0
    assert drawn.prompt == prompt_line(screen, cut) + " "
    assert (cut > 0) is (big and screen.state == "ready")
    sequences = re.findall("\x1b\\[[0-9;?]*[A-Za-z]", tty.text)
    assert sorted(sequences) == sorted(["\x1b[H", "\x1b[2J", "\x1b[?7l", "\x1b[?7h"])
    assert tty.text.count("\x1b") == 4
