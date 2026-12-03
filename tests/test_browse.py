"""``browse`` without Textual: the row model, the child argument vectors, the intent file, the
child runners and the command's checks (design D-41).

The Textual screen is tested in ``test_browse_ui.py``; nothing here imports Textual, which is the
point: the logic that decides what runs, with which arguments and what is written must be
testable (and run in CI) whether or not the ``tui`` extra is installed.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from tests.manage_support import World, did
from ticket_create import browse, grammars
from ticket_create.cli import main
from ticket_create.runtime import Context

HEX = "ab" * 16


def forward(**kw: Any) -> browse.Forward:
    return browse.Forward(
        config=kw.get("config"),
        actor=kw.get("actor"),
        decision_ids=kw.get("decision_ids", ()),
    )


# --- argument vectors ----------------------------------------------------------------------


def test_the_program_never_puts_the_cwd_on_the_import_path() -> None:
    assert browse.child_program()[:4] == [sys.executable, "-P", "-m", "ticket_create"]


@pytest.mark.parametrize(
    ("action", "tail"),
    [
        ("show", ["show", HEX]),
        ("show_body", ["show", HEX, "--body"]),
        ("create", ["create", HEX]),
        ("continue", ["draft", "--continue", HEX]),
        ("discard", ["discard", HEX]),
    ],
)
def test_each_draft_action_is_the_cli_command_of_the_same_name(
    action: str, tail: list[str]
) -> None:
    argv = browse.child_argv(action, HEX, forward())
    assert argv == [*browse.child_program(), *tail]


def test_prune_actions_take_no_draft() -> None:
    assert browse.child_argv("prune_dry_run", None, forward())[-2:] == ["prune", "--dry-run"]
    assert browse.child_argv("prune", None, forward())[-1:] == ["prune"]
    with pytest.raises(ValueError):
        browse.child_argv("show", None, forward())


def test_global_flags_are_forwarded_before_the_command() -> None:
    fwd = forward(config="/c.yaml", actor="human:me", decision_ids=("d1", "d2"))
    argv = browse.child_argv("create", HEX, fwd)
    assert argv[len(browse.child_program()) :] == [
        "--config",
        "/c.yaml",
        "--actor",
        "human:me",
        "--decision-id",
        "d1",
        "--decision-id",
        "d2",
        "create",
        HEX,
    ]


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "abc",
        HEX[:6],  # a prefix is not an id: the picker only uses the full id of a listed row
        HEX.upper(),
        HEX + "0",
        f"{HEX[:-1]}g",
        f"{HEX[:30]} -",
        "--yes" + HEX[:27],
        HEX[:31] + "\n",
        "٠" * 32,  # Arabic-Indic digits are not [0-9]
        "$(id)" + HEX[:28],
    ],
)
def test_an_id_that_is_not_a_full_draft_id_never_reaches_an_argument_vector(bad: str) -> None:
    with pytest.raises(ValueError):
        browse.child_argv("create", bad, forward())


def test_no_action_carries_a_skip_or_json_flag() -> None:
    for name in browse.ACTIONS:
        argv = browse.child_argv(name, HEX if browse.ACTIONS[name].needs_draft else None, forward())
        assert "--yes" not in argv and "--json" not in argv and "-y" not in argv


def test_the_terminal_actions_are_exactly_the_ones_that_ask_a_human() -> None:
    on_terminal = {n for n, a in browse.ACTIONS.items() if a.terminal}
    assert on_terminal == {"create", "continue", "discard"}
    assert {n for n, a in browse.ACTIONS.items() if a.intent} == {"create", "continue"}


def test_keys_are_unique() -> None:
    keys = [a.key for a in browse.ACTIONS.values()]
    assert len(keys) == len(set(keys))


# --- rows ----------------------------------------------------------------------------------


def row(n: int, status: str = "ready", title: str | None = "t", **kw: Any) -> dict[str, Any]:
    return {
        "draft_id": did(n),
        "status": status,
        "agent": kw.get("agent", "none"),
        "updated_at": "2026-01-01T00:00:00.000000Z",
        "site": "s",
        "project": "P",
        "title": title,
    }


def test_rows_keep_every_status_the_list_gives_with_no_list_of_their_own() -> None:
    rows = browse.rows_from_list({"drafts": [row(1, "links_failed"), row(2, "brand_new")]})
    assert [r.status for r in rows] == ["links_failed", "brand_new"]


def test_a_row_whose_id_is_not_a_full_id_is_dropped() -> None:
    bad = row(1)
    bad["draft_id"] = "zz"
    assert browse.rows_from_list({"drafts": [bad, row(2)]}) == browse.rows_from_list(
        {"drafts": [row(2)]}
    )


def test_hostile_text_is_sanitized_to_one_line() -> None:
    hostile = "\x1b[2J\x1b]0;pwned\x07evil\nsecond ‮txt‬ [red]x[/red]"
    (r,) = browse.rows_from_list({"drafts": [row(1, title=hostile)]})
    assert "\x1b" not in r.title and "\x07" not in r.title and "\n" not in r.title
    assert "‮" not in r.title
    assert "<U+001B>" in r.title
    assert "[red]x[/red]" in r.title  # drawn literally: the screen never parses markup


HOSTILE = "\x1b[2J\x1b]0;pwned\x07evil\nsecond ‮txt‬ [red]x[/red]"
ROW_FIELDS = ("status", "agent", "updated_at", "site", "project", "title")


@pytest.mark.parametrize("field", ROW_FIELDS)
def test_every_row_field_is_sanitized_to_one_line(field: str) -> None:
    item = row(1)
    item[field] = HOSTILE
    (r,) = browse.rows_from_list({"drafts": [item]})
    texts = [r.status, r.agent, r.updated_at, r.where, r.title]
    for text in texts:
        assert "\x1b" not in text and "\x07" not in text and "\n" not in text
        assert "‮" not in text
    shown = {
        "status": r.status,
        "agent": r.agent,
        "updated_at": r.updated_at,
        "site": r.where,
        "project": r.where,
        "title": r.title,
    }[field]
    assert "<U+001B>" in shown


def test_the_where_column_is_the_site_and_the_project() -> None:
    (r,) = browse.rows_from_list({"drafts": [row(1)]})
    assert r.where == "s/P"


@pytest.mark.parametrize("text", [HOSTILE, "plain\x00\x1b[31m\nline"])
def test_detail_text_is_sanitized_and_keeps_its_lines(text: str) -> None:
    shown = browse.bounded(text)
    assert "\x1b" not in shown and "\x07" not in shown and "\x00" not in shown
    assert "\n" in shown  # the detail pane is multi-line, unlike a cell


def test_a_missing_title_is_empty() -> None:
    (r,) = browse.rows_from_list({"drafts": [row(1, title=None)]})
    assert r.title == ""


# --- the model -----------------------------------------------------------------------------


def model(*specs: tuple[int, str, str]) -> browse.Model:
    m = browse.Model()
    m.set_rows(
        browse.rows_from_list({"drafts": [row(n, status, title) for n, status, title in specs]})
    )
    return m


def test_the_first_row_is_selected_and_a_refresh_keeps_the_same_draft() -> None:
    m = model((1, "ready", "a"), (2, "failed", "b"), (3, "ready", "c"))
    assert m.selected == did(1)
    m.select(did(2))
    m.set_rows(browse.rows_from_list({"drafts": [row(9), row(2), row(1)]}))
    assert m.selected == did(2)


def test_when_the_selected_draft_is_gone_the_selection_moves_to_the_nearest_row() -> None:
    m = model((1, "ready", "a"), (2, "ready", "b"), (3, "ready", "c"))
    m.select(did(2))
    m.set_rows(browse.rows_from_list({"drafts": [row(1), row(3)]}))
    assert m.selected == did(3)
    m.set_rows(browse.rows_from_list({"drafts": []}))
    assert m.selected is None


def test_move_stays_in_the_visible_rows() -> None:
    m = model((1, "ready", "a"), (2, "ready", "b"))
    m.move(-1)
    assert m.selected == did(1)
    m.move(1)
    m.move(1)
    assert m.selected == did(2)


def test_the_status_filter_cycles_through_the_statuses_that_are_present() -> None:
    m = model((1, "ready", "a"), (2, "links_failed", "b"), (3, "ready", "c"))
    assert m.statuses == ("ready", "links_failed")
    assert m.status_filter is None
    m.cycle_status()
    assert [r.draft_id for r in m.visible] == [did(1), did(3)]
    m.cycle_status()
    assert [r.draft_id for r in m.visible] == [did(2)]
    m.cycle_status()
    assert m.status_filter is None and len(m.visible) == 3


def test_a_status_filter_whose_status_disappeared_is_dropped_on_refresh() -> None:
    m = model((1, "ready", "a"), (2, "failed", "b"))
    m.cycle_status()
    m.cycle_status()
    assert m.status_filter == "failed"
    m.set_rows(browse.rows_from_list({"drafts": [row(1)]}))
    assert m.status_filter is None and len(m.visible) == 1


def test_the_text_filter_matches_title_and_id_case_insensitively_and_escape_clears_it() -> None:
    m = model((1, "ready", "Fix Login"), (2, "ready", "other"))
    m.set_query("login")
    assert [r.draft_id for r in m.visible] == [did(1)]
    m.set_query(did(2)[:6])
    assert [r.draft_id for r in m.visible] == [did(2)]
    m.cycle_status()
    m.clear_filters()
    assert m.query == "" and m.status_filter is None and len(m.visible) == 2


def test_the_selection_leaves_a_filtered_out_row() -> None:
    m = model((1, "ready", "a"), (2, "ready", "b"))
    m.select(did(1))
    m.set_query("b")
    assert m.selected == did(2)
    m.set_query("zzz")
    assert m.selected is None


def test_focus_selects_a_unique_prefix_and_otherwise_only_gives_a_notice() -> None:
    m = model((1, "ready", "a"), (2, "ready", "b"))
    assert m.focus(did(2)[:6]) is None and m.selected == did(2)
    assert m.focus("ffffff") is not None and m.selected == did(2)
    twin = browse.Model()
    twin.set_rows(
        browse.rows_from_list(
            {
                "drafts": [
                    {**row(1), "draft_id": "ab" * 15 + "01"},
                    {**row(2), "draft_id": "ab" * 15 + "02"},
                ]
            }
        )
    )
    assert twin.focus("ababab") is not None and twin.selected == "ab" * 15 + "01"


def test_focus_is_found_even_when_a_filter_hides_it() -> None:
    m = model((1, "ready", "a"), (2, "failed", "b"))
    m.cycle_status()
    assert m.focus(did(2)[:6]) is None
    assert m.selected == did(2)


def test_prune_needs_the_key_twice_and_anything_else_cancels() -> None:
    m = model((1, "ready", "a"))
    assert m.press_prune() is False
    assert m.press_prune() is True
    assert m.press_prune() is False  # the confirmation was used up
    m.cancel_prune()
    assert m.press_prune() is False


def test_the_first_prune_press_expires_after_the_window() -> None:
    now = [100.0]
    m = browse.Model(clock=lambda: now[0])
    assert m.press_prune() is False
    now[0] += browse.PRUNE_WINDOW - 0.1
    assert m.press_prune() is True  # still inside the window


def test_a_late_second_prune_press_only_arms_again() -> None:
    now = [100.0]
    m = browse.Model(clock=lambda: now[0])
    assert m.press_prune() is False
    now[0] += browse.PRUNE_WINDOW + 0.1
    assert m.press_prune() is False  # expired: this press is a first press
    now[0] += 0.5
    assert m.press_prune() is True  # and it armed a new window


# --- the intent ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("intent", "selected"),
    [("create", [HEX]), ("continue", [HEX]), ("back", [])],
)
def test_the_intent_document_matches_its_schema(intent: str, selected: list[str]) -> None:
    doc = browse.intent_document(intent, selected)
    assert doc == {"intent": intent, "selected": selected}
    golden.validator("cli/browse.json").validate(doc)


@pytest.mark.parametrize(
    "doc",
    [
        {"intent": "create", "selected": []},
        {"intent": "continue", "selected": []},
        {"intent": "back", "selected": [HEX]},
        {"intent": "create", "selected": [HEX, HEX]},
        {"intent": "create", "selected": [HEX[:6]]},
        {"intent": "discard", "selected": [HEX]},
        {"intent": "back"},
        {"selected": []},
        {"intent": "back", "selected": [], "extra": 1},
    ],
)
def test_the_schema_rejects_what_the_picker_never_writes(doc: dict[str, Any]) -> None:
    assert not golden.validator("cli/browse.json").is_valid(doc)


def test_the_intent_document_refuses_an_unknown_intent_or_id() -> None:
    with pytest.raises(ValueError):
        browse.intent_document("discard", [HEX])
    with pytest.raises(ValueError):
        browse.intent_document("create", ["nope"])
    with pytest.raises(ValueError):
        browse.intent_document("create", [])


# --- the list ------------------------------------------------------------------------------


def test_load_rows_is_the_data_of_list(world: World) -> None:
    world.listing([])
    world.draft(1, "ready", title="open")
    world.draft(2, "created", title="done")
    ctx = context()
    shown = browse.load_rows(ctx, include_created=False)
    assert [(r.draft_id, r.status) for r in shown] == [(did(1), "ready")]
    both = browse.load_rows(ctx, include_created=True)
    assert {r.draft_id for r in both} == {did(1), did(2)}
    code, doc, _ = world.run("list", "--all", schema="cli/list.json")
    assert [r.draft_id for r in both] == [d["draft_id"] for d in doc["drafts"]]


def test_load_rows_sanitizes_a_hostile_title(world: World) -> None:
    world.listing([])
    world.draft(1, "ready", title="\x1b[31mred\x1b[0m")
    (r,) = browse.load_rows(context(), include_created=False)
    assert "\x1b" not in r.title


def context() -> Context:
    from ticket_create.config import load_config

    env = dict(os.environ)
    ctx = Context(
        json=False,
        quiet=False,
        verbose=False,
        config_path=None,
        actor_arg=None,
        decision_ids=(),
        env=env,
        human_present=lambda: False,
    )
    ctx.loaded = load_config(env=env, config_path=None, flags=None)
    return ctx


# --- child runners -------------------------------------------------------------------------


def test_a_captured_child_is_the_real_command_with_the_picker_env(world: World) -> None:
    world.draft(1, "ready", title="hello picker")
    env = dict(os.environ)
    done = browse.run_captured(browse.child_argv("show", did(1), forward()), env=env)
    assert done.code == 0 and "hello picker" in done.text and not done.timed_out


def test_a_captured_child_has_no_terminal_and_cannot_ask(world: World) -> None:
    world.draft(1, "ready")
    env = dict(os.environ)
    done = browse.run_captured(browse.child_argv("discard", did(1), forward()), env=env)
    assert done.code == 13  # needs_human: stdin is closed, so nothing could be answered


def test_a_captured_child_output_is_sanitized_and_bounded(tmp_path: Path) -> None:
    script = tmp_path / "noisy.py"
    script.write_text(
        "import sys\n"
        "sys.stdout.write('\\x1b[2Jhello\\x07' + 'x' * 200000)\n"
        "sys.stderr.write('err')\n"
    )
    done = browse.run_captured([sys.executable, str(script)], env=dict(os.environ))
    assert "\x1b" not in done.text and "\x07" not in done.text
    assert done.text.startswith("<U+001B>")
    assert len(done.text) <= browse.SHOWN_TEXT_MAX + 64


def test_a_captured_child_is_stopped_by_the_cancel_event(tmp_path: Path) -> None:
    script = tmp_path / "sleepy.py"
    script.write_text("import time\ntime.sleep(60)\n")
    before = sorted(p.name for p in tmp_path.iterdir())
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    try:
        done = browse.run_captured(
            [sys.executable, str(script)], env=dict(os.environ), cancel=cancel
        )
    finally:
        timer.cancel()
    # the gateway ends the group and reports it as it does a time limit: no exit code
    assert done.code is None and done.timed_out
    assert done.text == ""
    assert sorted(p.name for p in tmp_path.iterdir()) == before  # nothing was written


def test_a_missing_program_is_a_result_not_an_exception() -> None:
    done = browse.run_captured(["/nonexistent/program"], env={})
    assert done.code is None and done.text


# --- the command ---------------------------------------------------------------------------


def run_cli(*argv: str, human: bool = True) -> tuple[int, str]:
    import io
    from contextlib import redirect_stderr, redirect_stdout

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(["--json", *argv], human_present=lambda: human)
    return code, out.getvalue()


def test_without_textual_it_exits_2_with_a_hint_before_anything_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browse, "textual_available", lambda: False)
    result = tmp_path / "intent.json"
    state = Path(os.environ["XDG_STATE_HOME"])
    code, out = run_cli("browse", "--result-file", str(result))
    err = json.loads(out)["error"]
    assert code == 2 and err["code"] == "usage" and err["reason"] == "tui_missing"
    assert "ticket-create[tui]" in err["message"]
    assert not result.exists() and not state.exists()


def test_without_a_terminal_it_exits_2_before_anything_is_written(tmp_path: Path) -> None:
    pytest.importorskip("textual")
    result = tmp_path / "intent.json"
    state = Path(os.environ["XDG_STATE_HOME"])
    code, out = run_cli("browse", "--result-file", str(result), human=False)
    err = json.loads(out)["error"]
    assert code == 2 and err["reason"] == "no_terminal"
    assert not result.exists() and not state.exists()


def test_under_pytest_stdin_and_stdout_are_not_terminals_even_when_a_tty_opens(
    tmp_path: Path,
) -> None:
    pytest.importorskip("textual")
    code, out = run_cli("browse", human=True)
    assert code == 2 and json.loads(out)["error"]["reason"] == "no_terminal"


def test_the_missing_textual_check_comes_before_the_terminal_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browse, "textual_available", lambda: False)
    code, out = run_cli("browse", human=False)
    assert json.loads(out)["error"]["reason"] == "tui_missing" and code == 2


def test_focus_must_be_a_draft_reference() -> None:
    code, out = run_cli("browse", "--focus", "xyz")
    assert code == 2 and json.loads(out)["error"]["reason"] == "invalid_argument"


def test_an_error_never_writes_the_result_file(tmp_path: Path) -> None:
    result = tmp_path / "intent.json"
    code, _ = run_cli("browse", "--focus", "xyz", "--result-file", str(result))
    assert code == 2 and not result.exists()


def test_browse_is_registered_with_its_flags() -> None:
    from ticket_create.cli import build_parser

    ns = build_parser().parse_args(["browse", "--focus", HEX[:8], "--result-file", "/x"])
    assert (ns.command, ns.focus, ns.result_file) == ("browse", HEX[:8], "/x")
    assert grammars.draft_ref(ns.focus) == ns.focus
