"""The command-line skeleton: flags, dispatch, exit codes, the envelope and --result-file."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from ticket_create import __version__
from ticket_create.cli import main
from ticket_create.terminal import Tty

SCHEMAS = Path(__file__).parent.parent / "schemas"
ID_A = "a" * 32
ID_B = "b" * 32


def _registry() -> Registry:
    reg: Registry = Registry()
    for path in sorted(SCHEMAS.rglob("*.json")):
        doc = json.loads(path.read_text())
        reg = reg.with_resource(doc["$id"], Resource.from_contents(doc))
    return reg


def assert_envelope(doc: Any) -> None:
    """The document matches schemas/cli/error.json (closed details keys included)."""
    reg = _registry()
    schema = reg.get_or_retrieve("ticket-create/cli/error.json").value.contents
    Draft202012Validator(schema, registry=reg).validate(doc)


Run = Callable[..., tuple[int, str, str]]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str]) -> Run:
    def go(*argv: str, human: bool = True, **kw: Any) -> tuple[int, str, str]:
        code = main(list(argv), human_present=lambda: human, **kw)
        out = capsys.readouterr()
        return code, out.out, out.err

    return go


def err_of(out: str) -> dict[str, Any]:
    doc = json.loads(out)
    assert_envelope(doc)
    return doc["error"]


# --- version, help, no command -------------------------------------------------


def test_version_prints_version_and_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"ticket-create {__version__}"


def test_version_and_help_need_no_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "broken.yaml"
    broken.write_text("{{{ not yaml")
    for flag in ("--version", "--help"):
        with pytest.raises(SystemExit) as exc:
            main(["--config", str(broken), flag])
        assert exc.value.code == 0
    out = capsys.readouterr().out
    for name in ("draft", "create", "list", "show", "discard", "prune", "validate", "export"):
        assert name in out


def test_every_command_has_help(capsys: pytest.CaptureFixture[str]) -> None:
    for name in ("draft", "create", "list", "show", "discard", "prune", "validate", "export"):
        with pytest.raises(SystemExit) as exc:
            main([name, "--help"])
        assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--result-file" in out and "--idea-file" in out and "--after-seq" in out


def test_no_command_is_usage_error_with_help_on_stderr(run: Run) -> None:
    code, out, err = run()
    assert code == 2
    assert out == ""
    assert "usage:" in err and "a command is required" in err


def test_no_command_with_json_is_an_envelope(run: Run) -> None:
    code, out, err = run("--json")
    assert code == 2
    body = err_of(out)
    assert (body["code"], body["reason"]) == ("usage", "missing_option")
    assert err == ""


# --- argument errors -----------------------------------------------------------


def test_unknown_command_and_flag_exit_2(run: Run) -> None:
    for argv in (("frobnicate",), ("list", "--nope"), ("--nope", "list")):
        code, out, err = run(*argv)
        assert code == 2, argv
        assert out == "" and "error:" in err


def test_json_parse_error_prints_the_envelope_only(run: Run) -> None:
    code, out, err = run("list", "--limit", "0", "--json")
    assert code == 2
    body = err_of(out)
    assert (body["code"], body["reason"], body["details"]) == ("usage", "invalid_argument", {})
    assert err == ""


def test_abbreviations_are_refused(run: Run) -> None:
    assert run("prune", "--dry")[0] == 2
    assert run("--js", "list")[0] == 2


def test_create_has_no_yes_flag(run: Run) -> None:
    code, _, err = run("create", ID_A, "--yes")
    assert code == 2 and "--yes" in err


def test_yes_exists_on_discard(run: Run) -> None:
    code, _, _ = run("discard", ID_A, "--yes")
    assert code == 10  # parsed; the draft does not exist


@pytest.mark.parametrize(
    "argv",
    [
        ("create", "abc12"),  # shorter than 6
        ("create", "ABCDEF"),  # uppercase
        ("create", "abcdef\n"),  # trailing newline
        ("show", "xyzxyz"),
        ("discard", ID_A, "abc"),
        ("draft", "--continue", "abc"),
        ("draft", "--project", "abc"),
        ("draft", "--project", "ABC\n"),
        ("draft", "--type", "Bug\n"),
        ("draft", "--parent", "AB-1\n"),
        ("draft", "--repo", "Host/x/y"),
        ("draft", "--site", "a b"),
        ("draft", "--ticket-label", "a b"),
        ("draft", "--mode", "both"),
        ("draft", "--skill", "a\n"),
        ("create", ID_A, "--assign", "me\n"),
        ("create", ID_A, "--sprint", "open\n"),
        ("create", ID_A, "--board", "x\ty"),
        ("create", ID_A, "--set", "Title=x"),
        ("create", ID_A, "--set", "noequals"),
        ("create", ID_A, "--type", ""),
        ("list", "--status", "discarded"),
        ("list", "--origin", "other"),
        ("list", "--limit", "501"),
        ("export", "--audit", "--after-seq", "-1"),
        ("--actor", "robot:x", "list"),
        ("--actor", "human:a\n", "list"),
        ("list", "--decision-id", "a b"),
        ("list", "--result-file", "x"),
    ],
)
def test_invalid_arguments_exit_2(run: Run, argv: tuple[str, ...]) -> None:
    code, out, _ = run(*argv, "--json")
    assert code == 2, argv
    body = err_of(out)
    assert (body["code"], body["reason"]) == ("usage", "invalid_argument")


@pytest.mark.parametrize(
    "argv",
    [
        ("draft", "--project", "ABC", "--type", "Bug", "--parent", "AB-1", "--repo", "h/a/b"),
        ("draft", "--ticket-label", "", "--ticket-label", "x"),
    ],
)
def test_valid_arguments_reach_the_handler(
    run: Run, argv: tuple[str, ...], stub_draft: None
) -> None:
    code, _, err = run(*argv)
    assert code == 1 and "not implemented" in err


@pytest.mark.parametrize(
    "argv",
    [
        (
            "create",
            ID_A[:6],
            "--assign",
            "none",
            "--sprint",
            "next",
            "--set",
            "F x=v",
            "--set",
            "G=",
        ),
        ("create", ID_A, "--board", "My Board", "--site", "s1", "--again", "--dry-run"),
    ],
)
def test_valid_create_arguments_reach_the_handler(
    run: Run, argv: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handler looks the draft up (there is none: exit 10); a terminal that opens is stubbed."""
    monkeypatch.setattr("ticket_create.create.open_tty", _devnull_tty)
    code, _, err = run(*argv)
    assert code == 10 and "no such draft" in err


def _devnull_tty() -> Tty:
    return Tty(os.open(os.devnull, os.O_RDWR))


def test_valid_list_and_discard_arguments_reach_their_handlers(run: Run) -> None:
    assert run("discard", ID_A[:6], ID_B, human=False)[0] == 13  # no --yes and no human
    assert (
        run("list", "--status", "orphan", "--status", "ready", "--limit", "500", "--no-agents")[0]
        == 0
    )


# --- global flags --------------------------------------------------------------


def test_global_flags_work_before_and_after_the_command(run: Run, stub_draft: None) -> None:
    for argv in (("--json", "draft"), ("draft", "--json")):
        code, out, _ = run(*argv)
        assert code == 1
        assert err_of(out)["code"] == "internal"


def test_verbose_and_quiet_conflict(run: Run) -> None:
    code, out, _ = run("--verbose", "list", "--quiet", "--json")
    assert code == 2
    assert err_of(out)["reason"] == "invalid_combination"


def test_decision_ids_from_both_positions_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    from ticket_create import commands

    seen: list[tuple[str, ...]] = []

    def spy(ctx: Any, args: Any) -> Any:
        seen.append(ctx.decision_ids)
        raise commands.CliError("internal", "stop")

    from dataclasses import replace

    table = tuple(replace(c, run=spy) if c.name == "list" else c for c in commands.COMMANDS)
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)
    main(["--decision-id", "d1", "list", "--decision-id", "d2"], human_present=lambda: True)
    assert seen == [("d1", "d2")]


def test_more_than_sixteen_decision_ids_is_refused(run: Run) -> None:
    argv: list[str] = []
    for i in range(17):
        argv += ["--decision-id", f"d{i}"]
    code, out, _ = run(*argv, "list", "--json")
    assert code == 2 and err_of(out)["reason"] == "invalid_argument"


@pytest.fixture
def stub_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    """``draft`` as a command whose handler is not written: these tests are about the CLI shell
    (argument checks, ``--result-file``, the error output), not about the Draft order, which
    ``tests/test_draft.py`` covers."""
    from dataclasses import replace

    from ticket_create import commands

    table = tuple(
        replace(c, run=commands.not_implemented("draft")) if c.name == "draft" else c
        for c in commands.COMMANDS
    )
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)


def _spy_table(monkeypatch: pytest.MonkeyPatch, name: str) -> list[Any]:
    from dataclasses import replace

    from ticket_create import commands

    seen: list[Any] = []

    def spy(ctx: Any, args: Any) -> Any:
        seen.append(ctx)
        return commands.Outcome({"ok": True}, "done\n")

    table = tuple(replace(c, run=spy) if c.name == name else c for c in commands.COMMANDS)
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)
    return seen


def test_default_actor_is_human_user_when_a_human_is_present(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("me:\n  name: Alex Qü\n")
    seen = _spy_table(monkeypatch, "list")
    assert run("--config", str(cfg), "list", human=True)[0] == 0
    assert seen[0].actor == "human:Alex_Q_"
    assert run("--config", str(cfg), "list", human=False)[0] == 0
    assert seen[1].actor == "auto:unknown"


def test_actor_name_is_cut_to_64_characters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("me:\n  name: " + "n" * 100 + "\n")
    seen = _spy_table(monkeypatch, "list")
    main(["--config", str(cfg), "list"], human_present=lambda: True)
    assert seen[0].actor == "human:" + "n" * 64


def test_explicit_actor_wins(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _spy_table(monkeypatch, "list")
    run("--actor", "auto:bot", "list", human=True)
    assert seen[0].actor == "auto:bot"


def test_success_prints_the_result_or_the_text(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    _spy_table(monkeypatch, "list")
    assert run("list") == (0, "done\n", "")
    assert run("list", "--quiet") == (0, "done\n", "")  # --quiet hides only stderr warnings
    code, out, err = run("list", "--json")
    assert (code, json.loads(out), err) == (0, {"ok": True}, "")


def test_success_text_is_sanitized(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    from ticket_create import commands

    def spy(ctx: Any, args: Any) -> Any:
        return commands.Outcome({}, "a\x1b[31mred‮\n")

    table = tuple(replace(c, run=spy) if c.name == "list" else c for c in commands.COMMANDS)
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)
    main(["list"], human_present=lambda: True)
    out = capsys.readouterr().out
    assert "\x1b" not in out and "‮" not in out and "<U+001B>" in out


# --- config wiring -------------------------------------------------------------


def test_explicit_missing_config_is_exit_2_invalid_config(run: Run, tmp_path: Path) -> None:
    code, out, err = run("--config", str(tmp_path / "nope.yaml"), "list", "--json")
    assert code == 2
    body = err_of(out)
    assert (body["code"], body["reason"]) == ("invalid_config", "invalid_config")
    assert body["details"] == {"config_key": "config"}
    assert err == ""


def test_invalid_config_value_names_only_the_key(run: Run, tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("mode: sideways\n")
    code, out, _ = run("list", "--config", str(cfg), "--json")
    assert code == 2
    body = err_of(out)
    assert body["details"] == {"config_key": "mode"}
    assert "sideways" not in out


def test_invalid_config_human_output_goes_to_stderr(run: Run, tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("mode: sideways\n")
    code, out, err = run("--config", str(cfg), "list", "--verbose")
    assert code == 2 and out == ""
    assert "mode" in err and "invalid_config" in err and "sideways" not in err


def test_config_flag_disables_the_drop_ins(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stub_draft: None
) -> None:
    xdg = tmp_path / "xdg"
    (xdg / "ticket-create" / "config.d").mkdir(parents=True)
    (xdg / "ticket-create" / "config.d" / "a.yaml").write_text("mode: sideways\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert err_of(run("list", "--json")[1])["details"] == {"config_key": "mode"}
    cfg = tmp_path / "ok.yaml"
    cfg.write_text("mode: headless\n")
    assert run("draft", "--config", str(cfg))[0] == 1  # reaches the stub handler


def test_draft_flags_feed_the_flag_layer(run: Run) -> None:
    code, out, _ = run("draft", "--model", "-bad", "--json")
    assert code == 2  # argparse: option-looking value
    code, out, _ = run("draft", "--model=-bad", "--json")
    assert code == 2 and err_of(out)["details"] == {"config_key": "model"}
    code, out, _ = run("draft", "--timeout", "0", "--json")
    assert code == 2 and err_of(out)["details"] == {"config_key": "timeout"}


# --- command checks ------------------------------------------------------------


def test_create_with_auto_actor_is_human_only(run: Run) -> None:
    code, out, _ = run("create", ID_A, "--actor", "auto:bot", "--json")
    assert code == 2
    body = err_of(out)
    assert (body["code"], body["reason"]) == ("usage", "human_only")


def test_create_with_default_actor_and_no_human_is_needs_human(run: Run) -> None:
    code, out, _ = run("create", ID_A, "--json", human=False)
    assert code == 13 and err_of(out)["code"] == "needs_human"


def test_create_dry_run_skips_the_human_and_actor_checks(run: Run) -> None:
    code, _, err = run("create", ID_A, "--dry-run", "--actor", "auto:bot", human=False)
    assert code == 10 and "no such draft" in err


def test_create_with_a_human_actor_passes_the_checks(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ticket_create.create.open_tty", _devnull_tty)
    assert run("create", ID_A, "--actor", "human:alex")[0] == 10


@pytest.mark.parametrize("argv", [("export",), ("export", "--audit", "--log")])
def test_export_needs_exactly_one_of_audit_and_log(run: Run, argv: tuple[str, ...]) -> None:
    code, out, _ = run(*argv, "--json")
    assert code == 2
    assert err_of(out)["reason"] == "missing_option"


@pytest.mark.parametrize("flag", ["--audit", "--log"])
def test_export_with_one_flag_passes(run: Run, flag: str) -> None:
    assert run("export", flag)[0] == 0


def test_show_field_cannot_be_combined_with_json(run: Run) -> None:
    code, out, _ = run("show", ID_A, "--field", "title", "--json")
    assert code == 2 and err_of(out)["reason"] == "invalid_combination"
    assert run("show", ID_A, "--field", "title")[0] == 10  # parsed; no such draft


def test_draft_stdin_idea_needs_headless(run: Run, stub_draft: None) -> None:
    code, out, _ = run("draft", "--idea-file", "-", "--json")
    assert code == 2 and err_of(out)["reason"] == "stdin_conflict"
    assert run("draft", "--idea-file", "-", "--mode", "headless")[0] == 1


def test_draft_idea_and_idea_file_conflict(run: Run) -> None:
    code, out, _ = run("draft", "--idea", "x", "--idea-file", "f", "--json")
    assert code == 2 and err_of(out)["reason"] == "invalid_combination"


@pytest.mark.parametrize(
    "extra",
    [
        ("--idea", "x"),
        ("--project", "ABC"),
        ("--type", "Bug"),
        ("--ticket-label", "x"),
        ("--site", "s"),
        ("--parent", "AB-1"),
    ],
)
def test_draft_continue_refuses_seed_and_fixed_fields(run: Run, extra: tuple[str, ...]) -> None:
    code, out, _ = run("draft", "--continue", ID_A, *extra, "--json")
    assert code == 2 and err_of(out)["reason"] == "invalid_combination"
    code, out, _ = run("draft", "--continue", ID_A, "--mode", "headless", "--json")
    assert code == 1 and "not implemented yet" in err_of(out)["message"]


# --- the unfinished handlers and unexpected errors -----------------------------


def test_unfinished_command_is_exit_1_internal(run: Run, stub_draft: None) -> None:
    code, out, _ = run("draft", "--json")
    body = err_of(out)
    assert code == 1 and body["code"] == "internal" and body["reason"] is None


def test_an_unexpected_exception_is_internal_without_its_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    from ticket_create import commands

    def boom(ctx: Any, args: Any) -> Any:
        raise ValueError("secret-value-123")

    table = tuple(replace(c, run=boom) if c.name == "list" else c for c in commands.COMMANDS)
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)
    code = main(["list", "--json"], human_present=lambda: True)
    out = capsys.readouterr().out
    assert code == 1 and "secret-value-123" not in out
    assert err_of(out)["message"] == "internal error (ValueError)"


def test_keyboard_interrupt_is_exit_130(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from ticket_create import commands

    def interrupt(ctx: Any, args: Any) -> Any:
        raise KeyboardInterrupt

    table = tuple(replace(c, run=interrupt) if c.name == "list" else c for c in commands.COMMANDS)
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)
    assert main(["list"], human_present=lambda: True) == 130


def test_error_with_a_result_prints_the_result_with_an_error_member(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    from ticket_create import commands

    def plan(ctx: Any, args: Any) -> Any:
        raise commands.CliError(
            "refused", "blocked", reason="declined", result={"draft_id": ID_A, "state": "blocked"}
        )

    table = tuple(replace(c, run=plan) if c.name == "list" else c for c in commands.COMMANDS)
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)
    assert main(["list", "--json"], human_present=lambda: True) == 20
    doc = json.loads(capsys.readouterr().out)
    assert doc["draft_id"] == ID_A and doc["error"]["reason"] == "declined"


def test_candidates_are_listed_in_human_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    from ticket_create import commands
    from ticket_create.draft_ids import resolve_draft_id

    def amb(ctx: Any, args: Any) -> Any:
        resolve_draft_id("aaaaaa", [ID_A, "aaaaaa" + "b" * 26])

    table = tuple(replace(c, run=amb) if c.name == "list" else c for c in commands.COMMANDS)
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)
    assert main(["list"], human_present=lambda: True) == 21
    err = capsys.readouterr().err
    assert f"candidate: {ID_A}" in err


# --- --result-file -------------------------------------------------------------


def test_result_file_holds_the_error_envelope_with_mode_0600(run: Run, tmp_path: Path) -> None:
    target = tmp_path / "r.json"
    target.write_text("old")
    code, out, _ = run("create", ID_A, "--actor", "auto:x", "--result-file", str(target), "--json")
    assert code == 2
    assert json.loads(target.read_text()) == json.loads(out)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir() if p.name != "home") == ["r.json"]


def test_result_file_is_written_without_json_too(
    run: Run, tmp_path: Path, stub_draft: None
) -> None:
    target = tmp_path / "r.json"
    code, out, _ = run("draft", "--result-file", str(target))
    assert code == 1 and out == ""
    assert err_of(target.read_text())["code"] == "internal"


def test_result_file_holds_the_success_result(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = _spy_table(monkeypatch, "draft")
    target = tmp_path / "r.json"
    code, out, _ = run("draft", "--result-file", str(target))
    assert code == 0 and seen and out == "done\n"
    assert json.loads(target.read_text()) == {"ok": True}


def test_result_file_failure_is_a_warning_and_keeps_the_exit_code(
    run: Run, tmp_path: Path, stub_draft: None
) -> None:
    target = tmp_path / "no-such-dir" / "r.json"
    code, out, err = run("draft", "--result-file", str(target), "--json")
    assert code == 1  # the handler's own exit code, not changed by the write failure
    assert err_of(out)["code"] == "internal"
    assert "warning" in err and "result file" in err and str(tmp_path) not in err


def test_result_file_failure_on_success_keeps_exit_0(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _spy_table(monkeypatch, "draft")
    code, _, err = run("draft", "--result-file", str(tmp_path / "x" / "r.json"))
    assert code == 0 and "warning" in err


def test_result_file_never_follows_a_planted_temp_symlink(
    run: Run, tmp_path: Path, stub_draft: None
) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep")
    target = tmp_path / "r.json"
    os.symlink(victim, target)
    run("draft", "--result-file", str(target), "--json")
    assert victim.read_text() == "keep"  # the symlink itself was replaced, not written through
    assert not target.is_symlink()


def test_result_file_is_a_directory_is_a_warning(
    run: Run, tmp_path: Path, stub_draft: None
) -> None:
    target = tmp_path / "d"
    target.mkdir()
    code, _, err = run("draft", "--result-file", str(target), "--json")
    assert code == 1 and "warning" in err
    assert sorted(p.name for p in tmp_path.iterdir() if p.name != "home") == [
        "d"
    ]  # no temp file left behind


# --- round 1 review ------------------------------------------------------------


def _spy_result(monkeypatch: pytest.MonkeyPatch, name: str, result: Any, text: str = "") -> None:
    from dataclasses import replace

    from ticket_create import commands

    def spy(ctx: Any, args: Any) -> Any:
        return commands.Outcome(result, text)

    table = tuple(replace(c, run=spy) if c.name == name else c for c in commands.COMMANDS)
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)


def test_json_output_is_sanitized_ascii_in_values_and_keys(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hostile = "a\u202eb\u2028c\x1bd\ud800e"
    _spy_result(monkeypatch, "draft", {"title": hostile, hostile: [hostile]})
    target = tmp_path / "r.json"
    code, out, _ = run("draft", "--json", "--result-file", str(target))
    assert code == 0 and out.isascii() and out.endswith("}\n") and not out.endswith("\n\n")
    doc = json.loads(out)
    for text in (doc["title"], *doc, *doc[next(k for k in doc if k != "title")]):
        assert all(c not in text for c in "\u202e\u2028\x1b\ud800")
    assert "<U+202E>" in doc["title"] and "<U+D800>" in doc["title"]
    assert target.read_text() == out


def test_nan_in_a_result_is_internal_not_a_warning(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _spy_result(monkeypatch, "draft", {"n": float("nan")})
    target = tmp_path / "r.json"
    code, out, err = run("draft", "--json", "--result-file", str(target))
    assert code == 1 and err_of(out)["code"] == "internal"
    assert "warning" not in err
    assert target.read_text() == out


def test_error_result_with_sanitized_and_nan_members(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from ticket_create import commands

    def plan(ctx: Any, args: Any) -> Any:
        raise commands.CliError("refused", "x", reason="declined", result={"k\u202e": "v\x1b"})

    table = tuple(replace(c, run=plan) if c.name == "list" else c for c in commands.COMMANDS)
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)
    code, out, _ = run("list", "--json")
    assert code == 20 and "\\u202e" not in out and "\\u001b" not in out
    assert json.loads(out)["k<U+202E>"] == "v<U+001B>"


class _BrokenOut:
    def write(self, text: str) -> int:
        raise BrokenPipeError

    def flush(self) -> None:
        raise BrokenPipeError

    def fileno(self) -> int:
        raise OSError("no fd")


def test_output_failure_keeps_a_success_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    _spy_result(monkeypatch, "list", {"ok": True}, "done\n")
    monkeypatch.setattr("sys.stdout", _BrokenOut())
    assert main(["list", "--json"], human_present=lambda: True) == 0
    assert main(["list"], human_present=lambda: True) == 0


def test_output_failure_keeps_an_error_exit_code(
    monkeypatch: pytest.MonkeyPatch, stub_draft: None
) -> None:
    monkeypatch.setattr("sys.stdout", _BrokenOut())
    monkeypatch.setattr("sys.stderr", _BrokenOut())
    assert main(["draft", "--json"], human_present=lambda: True) == 1
    assert main(["draft"], human_present=lambda: True) == 1


def test_result_file_is_written_when_the_parse_fails(run: Run, tmp_path: Path) -> None:
    for form in (["--result-file", str(tmp_path / "a.json")], [f"--result-file={tmp_path}/b.json"]):
        code, out, _ = run("draft", "--project", "bad", *form, "--json")
        assert code == 2
    assert json.loads((tmp_path / "a.json").read_text())["error"]["reason"] == "invalid_argument"
    assert json.loads((tmp_path / "b.json").read_text())["error"]["reason"] == "invalid_argument"


def test_result_file_is_written_when_the_flag_merge_fails(run: Run, tmp_path: Path) -> None:
    target = tmp_path / "r.json"
    code, out, _ = run("--verbose", "draft", "--quiet", "--result-file", str(target), "--json")
    assert code == 2
    assert json.loads(target.read_text()) == json.loads(out)
    assert err_of(out)["reason"] == "invalid_combination"


def test_result_file_is_written_for_too_many_decision_ids(run: Run, tmp_path: Path) -> None:
    target = tmp_path / "r.json"
    argv: list[str] = []
    for i in range(17):
        argv += ["--decision-id", f"d{i}"]
    code, _, _ = run(*argv, "create", ID_A, "--result-file", str(target))
    assert code == 2
    assert err_of(target.read_text())["reason"] == "invalid_argument"


def test_result_file_prescan_ignores_commands_without_it_and_stops_at_double_dash(
    run: Run, tmp_path: Path
) -> None:
    target = tmp_path / "r.json"
    assert run("list", "--result-file", str(target), "--json")[0] == 2
    assert run("create", "--", "--result-file", str(target))[0] == 2
    assert list(tmp_path.iterdir()) == [] or [p.name for p in tmp_path.iterdir()] == ["home"]


def test_json_scan_stops_at_double_dash_and_skips_option_values(run: Run) -> None:
    code, out, err = run("show", "--", "--json")
    assert code == 2 and out == "" and "error:" in err
    code, out, err = run("draft", "--idea", "--json")
    assert code == 2 and out == "" and "error:" in err


@pytest.mark.parametrize(
    "flag,a,b", [("--config", "x.yaml", "y.yaml"), ("--actor", "human:a", "human:b")]
)
def test_conflicting_global_flags_in_two_positions_are_refused(
    run: Run, flag: str, a: str, b: str
) -> None:
    code, out, _ = run(flag, a, "list", flag, b, "--json")
    assert code == 2 and err_of(out)["reason"] == "invalid_combination"


def test_equal_global_flags_in_two_positions_are_fine(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("mode: headless\n")
    seen = _spy_table(monkeypatch, "list")
    code = run(
        "--config", str(cfg), "--actor", "auto:a", "list", "--config", str(cfg), "--actor", "auto:a"
    )[0]
    assert code == 0 and seen[0].actor == "auto:a" and seen[0].config_path == cfg


def test_config_and_actor_in_one_position_each_are_used(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("mode: headless\n")
    seen = _spy_table(monkeypatch, "list")
    assert run("--actor", "auto:a", "list", "--config", str(cfg))[0] == 0
    assert run("--config", str(cfg), "list", "--actor", "auto:b")[0] == 0
    assert (seen[0].actor, seen[0].config_path) == ("auto:a", cfg)
    assert (seen[1].actor, seen[1].config_path) == ("auto:b", cfg)


def test_create_with_auto_actor_and_no_human_is_needs_human(run: Run) -> None:
    code, out, _ = run("create", ID_A, "--actor", "auto:bot", "--json", human=False)
    assert code == 13 and err_of(out)["code"] == "needs_human"


def test_draft_idea_file_other_than_stdin_is_not_a_stdin_conflict(
    run: Run, stub_draft: None
) -> None:
    assert run("draft", "--idea-file", "notes.txt")[0] == 1


def test_list_default_limit_is_100(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from ticket_create import commands

    seen: list[int] = []

    def spy(ctx: Any, args: Any) -> Any:
        seen.append(args.limit)
        return commands.Outcome({}, "")

    table = tuple(replace(c, run=spy) if c.name == "list" else c for c in commands.COMMANDS)
    monkeypatch.setattr("ticket_create.cli.COMMANDS", table)
    main(["list"], human_present=lambda: True)
    assert seen == [100]


def test_result_file_temp_symlink_is_never_followed(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stub_draft: None
) -> None:
    monkeypatch.setattr("ticket_create.result_file.secrets.token_hex", lambda n: "f" * 16)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    os.symlink(victim, tmp_path / ".tc-ffffffffffffffff.tmp")
    code, _, err = run("draft", "--result-file", str(tmp_path / "r.json"), "--json")
    assert code == 1 and victim.read_text() == "keep"
    assert "warning" in err and not (tmp_path / "r.json").exists()


def test_result_file_with_a_very_long_basename(run: Run, tmp_path: Path, stub_draft: None) -> None:
    target = tmp_path / ("n" * 250)
    run("draft", "--result-file", str(target), "--json")
    assert err_of(target.read_text())["code"] == "internal"


# --- _emit and _prescan ---------------------------------------------------------


class _FailingStream:
    def __init__(self, fileno: int) -> None:
        self._fileno = fileno

    def write(self, text: str) -> int:
        raise BrokenPipeError

    def flush(self) -> None:
        raise BrokenPipeError

    def fileno(self) -> int:
        return self._fileno


def _open_fds() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_emit_on_a_stream_that_is_not_a_process_stream_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_create import cli

    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "dup2", lambda a, b: calls.append((a, b)))
    before = _open_fds()
    cli._emit(_FailingStream(7), "x")  # type: ignore[arg-type]
    assert calls == [] and _open_fds() == before


@pytest.mark.parametrize("target", [1, 2])
def test_emit_on_a_failed_process_stream_redirects_and_closes_the_opened_fd(
    monkeypatch: pytest.MonkeyPatch, target: int
) -> None:
    from ticket_create import cli

    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "dup2", lambda a, b: calls.append((a, b)))
    before = _open_fds()
    cli._emit(_FailingStream(target), "x")  # type: ignore[arg-type]
    assert [b for _, b in calls] == [target] and _open_fds() == before


def test_result_file_value_that_starts_with_a_dash_is_not_a_path(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    code, out, _ = run("draft", "--result-file", "--json")
    assert code == 2 and err_of(out)["code"] == "usage"
    assert not (tmp_path / "--json").exists()
