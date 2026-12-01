"""The editor step: the command, the file, the terminal hand-over and the abort cases (#30)."""

from __future__ import annotations

import shlex
import signal
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from ticket_create.config import Config, load_config
from ticket_create.editor import (
    EditorCommandError,
    resolve_command,
)

from .pty_session import PtySession

CHILD = str(Path(__file__).parent / "pty_child.py")
Pty = Callable[..., PtySession]


def fake(mode: str, *args: str) -> str:
    """An editor command (a string, as the config holds it) running a fake editor mode."""
    return shlex.join([sys.executable, "-I", CHILD, "editor", mode, *args])


def start(pty: Pty, tmp_path: Path, command: str, **extra: str) -> PtySession:
    tmp_root = tmp_path / "state-tmp"
    tmp_root.mkdir(exist_ok=True)
    env = {"TC_EDITOR": command, "TC_TMP": str(tmp_root), "TC_GRACE": "0.5", **extra}
    return pty([sys.executable, "-I", CHILD, "tc-edit"], env=env, cols=200)


def finish(s: PtySession) -> str:
    s.wait_for("leftover=")
    return s.screen


@pytest.fixture
def base_config(tmp_path: Path) -> Config:
    home = tmp_path / "cfg-home"
    home.mkdir()
    return load_config(env={"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}).resolve(
        None
    )


# --- the command ------------------------------------------------------------------


def test_the_config_editor_wins_over_the_environment(base_config: Config) -> None:
    config = replace(base_config, editor="vim -n")
    env = {"VISUAL": "visual", "EDITOR": "editor"}
    assert resolve_command(config, env) == ["vim", "-n"]


def test_visual_then_editor_then_vi(base_config: Config) -> None:
    assert resolve_command(base_config, {"VISUAL": "v1", "EDITOR": "e1"}) == ["v1"]
    assert resolve_command(base_config, {"EDITOR": "e1"}) == ["e1"]
    assert resolve_command(base_config, {"VISUAL": "", "EDITOR": "  "}) == ["vi"]
    assert resolve_command(base_config, {}) == ["vi"]


def test_the_command_is_split_like_a_shell_word_list_and_never_run_by_a_shell(
    base_config: Config,
) -> None:
    config = replace(base_config, editor="ed 'a b' \"c d\" ; $(touch x) `y` | z")
    assert resolve_command(config, {}) == [
        "ed",
        "a b",
        "c d",
        ";",
        "$(touch",
        "x)",
        "`y`",
        "|",
        "z",
    ]


@pytest.mark.parametrize("bad", ["ed 'unterminated", "   ", "ed \x00 x"])
def test_an_unusable_command_is_refused(base_config: Config, bad: str) -> None:
    with pytest.raises(EditorCommandError):
        resolve_command(replace(base_config, editor=bad), {})


def test_a_bad_environment_command_is_refused_not_replaced_by_vi(base_config: Config) -> None:
    with pytest.raises(EditorCommandError):
        resolve_command(base_config, {"VISUAL": "ed 'x"})


def test_a_repo_override_of_the_editor_is_rejected_by_the_config_loader(tmp_path: Path) -> None:
    from ticket_create.config import ConfigError

    home = tmp_path / "h"
    (home / ".config" / "ticket-create").mkdir(parents=True)
    repo = "git.example.test/team/service"
    (home / ".config" / "ticket-create" / "config.yaml").write_text(
        f"repos:\n  {repo}:\n    editor: evil\n"
    )
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    with pytest.raises(ConfigError):
        load_config(env=env).resolve(repo)


# --- a good edit ------------------------------------------------------------------


def test_an_edit_returns_the_new_title_and_body_and_cleans_up(pty: Pty, tmp_path: Path) -> None:
    s = start(pty, tmp_path, fake("write", "New title\\n\\nline one\\nline two\\n"))
    out = finish(s)
    assert "edited title='New title' body='line one\\nline two\\n'" in out
    assert "restored=True fg-after=True" in out
    assert "leftover=0" in out
    assert s.wait_exit() == 0


def test_the_file_holds_the_draft_text_in_a_private_directory(pty: Pty, tmp_path: Path) -> None:
    s = start(pty, tmp_path, fake("inspect"))
    out = finish(s)
    assert "file=0o600 dir=0o700" in out
    assert "tty=True" in out


def test_the_editor_has_the_terminal_in_its_own_foreground_group(pty: Pty, tmp_path: Path) -> None:
    s = start(pty, tmp_path, fake("inspect"))
    out = finish(s)
    assert "fg=True own=True" in out


def test_credential_env_is_scrubbed_and_other_variables_are_kept(pty: Pty, tmp_path: Path) -> None:
    s = start(pty, tmp_path, fake("inspect"), TC_SECRET="not-printed", TC_KEEP="1")
    out = finish(s)
    assert "cred=False keep=True" in out
    assert "not-printed" not in out


def test_the_edit_text_round_trips_the_title_and_body_into_the_file(tmp_path: Path) -> None:
    from ticket_create.editor import render

    assert render("A title", "body\nmore") == "A title\n\nbody\nmore"
    assert render("A title", "") == "A title\n\n"


# --- abort cases: the draft stays unchanged ---------------------------------------


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        (fake("exit", "3"), "editor_failed"),
        (fake("delete"), "file_unusable"),
        (fake("truncate"), "empty"),
        (fake("spaces"), "empty"),
        (fake("big"), "file_unusable"),
        (fake("symlink"), "file_unusable"),
        (fake("fifo"), "file_unusable"),
        (fake("badutf8"), "file_unusable"),
        (fake("bom"), "file_unusable"),
        (fake("longtitle"), "title_invalid"),
        (fake("ctrltitle"), "title_invalid"),
        (fake("write", "\\nbody only\\n"), "title_invalid"),
        ("/nonexistent/editor-binary", "editor_not_started"),
    ],
)
def test_abort_cases_keep_the_draft_and_restore_the_terminal(
    pty: Pty, tmp_path: Path, command: str, reason: str
) -> None:
    s = start(pty, tmp_path, command)
    out = finish(s)
    assert f"aborted {reason}" in out
    assert "edited" not in out
    assert "restored=True fg-after=True" in out
    assert "leftover=0" in out


def test_an_unusable_command_aborts_without_starting_anything(pty: Pty, tmp_path: Path) -> None:
    s = start(pty, tmp_path, "ed 'unterminated")
    assert "aborted editor_command_invalid" in finish(s)


def test_a_shell_metacharacter_command_is_looked_up_literally(pty: Pty, tmp_path: Path) -> None:
    s = start(pty, tmp_path, "/nonexistent/ed ; echo hi")
    out = finish(s)
    assert "aborted editor_not_started" in out
    assert "hi" not in out.replace("aborted", "")


def test_an_editor_killed_by_a_signal_aborts_and_the_terminal_is_restored(
    pty: Pty, tmp_path: Path
) -> None:
    s = start(pty, tmp_path, fake("die"))
    out = finish(s)
    assert "aborted editor_signaled" in out
    assert "restored=True fg-after=True" in out
    e = s.emulator
    assert not e.bracketed_paste and not e.alternate_screen and e.mouse_modes == set()
    assert e.cursor_visible and e.autowrap
    assert "leftover=0" in out


# --- keys and signals while the editor runs ---------------------------------------


def test_ctrl_c_goes_to_the_editor_not_to_us(pty: Pty, tmp_path: Path) -> None:
    s = start(pty, tmp_path, fake("hold"))
    s.wait_for("editing pid=")
    s.interrupt()
    out = finish(s)
    assert "got SIGINT" in out
    assert "aborted editor_failed" in out
    assert "restored=True fg-after=True" in out


def test_sigint_sent_to_us_is_ignored_while_the_editor_runs(pty: Pty, tmp_path: Path) -> None:
    s = start(pty, tmp_path, fake("wait-line"))
    s.wait_for("editing")
    s.send_signal(signal.SIGINT)
    s.line("go")
    out = finish(s)
    assert "edited title='After wait'" in out
    assert "signal-exit" not in out
    assert s.wait_exit() == 0


@pytest.mark.parametrize(
    ("sig", "name", "code"), [(signal.SIGTERM, "SIGTERM", 143), (signal.SIGHUP, "SIGHUP", 129)]
)
def test_a_signal_is_forwarded_to_the_editor_then_we_exit_with_its_code(
    pty: Pty, tmp_path: Path, sig: signal.Signals, name: str, code: int
) -> None:
    s = start(pty, tmp_path, fake("hold"))
    s.wait_for("editing pid=")
    s.send_signal(sig)
    out = finish(s)
    assert f"got {name}" in out
    assert f"signal-exit {code}" in out
    assert "restored=True fg-after=True" in out
    assert "leftover=0" in out
    assert s.wait_exit() == code


def test_an_editor_that_ignores_the_signal_is_killed_after_the_grace(
    pty: Pty, tmp_path: Path
) -> None:
    s = start(pty, tmp_path, fake("hold-stubborn"))
    s.wait_for("editing pid=")
    pid = int(s.screen.split("editing pid=")[1].split()[0])
    s.send_signal(signal.SIGTERM)
    out = finish(s)
    assert "signal-exit 143" in out
    assert "restored=True fg-after=True" in out
    assert not _alive(pid)
    assert s.wait_exit() == 143


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


# --- the gateway entry point ------------------------------------------------------


def test_start_interactive_refuses_bad_arguments_before_starting_anything() -> None:
    from ticket_create.gateway import InteractiveStartError, start_interactive

    with pytest.raises(ValueError):
        start_interactive([], env={}, tty_fd=0)
    with pytest.raises(TypeError):
        start_interactive(["x", 3], env={}, tty_fd=0)  # type: ignore[list-item]  # pyright: ignore
    with pytest.raises(TypeError):
        start_interactive(["x"], env=None, tty_fd=0)  # type: ignore[arg-type]  # pyright: ignore
    with pytest.raises(InteractiveStartError):
        start_interactive(["no-such-program"], env={"PATH": ""}, tty_fd=0)
    with pytest.raises(InteractiveStartError):
        start_interactive(["/nonexistent/prog"], env={}, tty_fd=0)
