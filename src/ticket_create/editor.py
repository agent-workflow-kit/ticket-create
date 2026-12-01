"""The editor step (interface: Editor).

``edit_text`` writes the title and body to a private file, runs the user's editor on the
human's terminal and reads the result back through the Artifact reader. Anything that is
not a clean edit is an :class:`EditorAbort`, and the caller keeps the draft unchanged.
The command comes only from config ``editor`` (never from a repo override or a draft),
``$VISUAL``, ``$EDITOR`` or ``vi``; it is split with ``shlex`` and never run by a shell.
"""

from __future__ import annotations

import os
import secrets
import shlex
import shutil
import signal
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import NoReturn

from . import artifact
from .config import Config, scrub_credential_env
from .gateway import InteractiveProcess, InteractiveStartError, start_interactive
from .sanitize import sanitize
from .slot import MAX_BODY_CHARS, bad_text
from .terminal import SignalExit, Tty, terminal_session

DEFAULT_GRACE = 5.0
"""Seconds an editor gets to end after a forwarded SIGTERM or SIGHUP before SIGKILL."""
_POLL = 0.05
_SIGNAL_CODES = {signal.SIGHUP: 129, signal.SIGTERM: 143}


ABORT_REASONS = frozenset(
    {
        "editor_command_invalid",
        "editor_not_started",
        "editor_failed",
        "editor_signaled",
        "file_unusable",
        "empty",
        "title_invalid",
        "body_invalid",
    }
)
"""The closed set of :attr:`EditorAbort.reason` values (interface: Editor)."""


class EditorCommandError(ValueError):
    """The configured editor command cannot be used (the message says why, never the text)."""


@dataclass(frozen=True)
class Edited:
    title: str
    body: str
    size: int
    sha256: str


@dataclass(frozen=True)
class EditorAbort:
    """The edit was abandoned; ``reason`` is one of a closed set and the draft is unchanged."""

    reason: str
    message: str


def resolve_command(config: Config, env: Mapping[str, str]) -> list[str]:
    """The editor argv: config ``editor``, else ``$VISUAL``, ``$EDITOR``, else ``vi``."""
    text = config.editor
    if text is None:
        text = next((v for v in (env.get("VISUAL", ""), env.get("EDITOR", "")) if v.strip()), "vi")
    if "\0" in text:
        raise EditorCommandError("the editor command holds a NUL character")
    try:
        argv = shlex.split(text)
    except ValueError as exc:
        raise EditorCommandError(f"the editor command cannot be split: {exc}") from None
    if not argv:
        raise EditorCommandError("the editor command is empty")
    return argv


def render(title: str, body: str) -> str:
    """The file's first content: the title, a blank line, then the body."""
    return f"{title}\n\n{body}"


def parse(text: str, title_chars: int) -> Edited | EditorAbort:
    """Title (first line) and body (the rest, after one blank separator line) of an edited file."""
    if not text.strip():
        return EditorAbort("empty", "the edited file is empty")
    first, _, rest = text.replace("\r\n", "\n").partition("\n")
    title = first.strip(" ")  # only ASCII spaces are trimmed; tabs and other spaces abort
    if not title or bad_text(title, "", title_chars):
        return EditorAbort("title_invalid", "the first line is not a valid title")
    body = rest[1:] if rest.startswith("\n") else rest
    if bad_text(body, "\n\t", MAX_BODY_CHARS):
        return EditorAbort("body_invalid", "the body is not valid text or is too long")
    return Edited(title, body, 0, "")


@contextmanager
def _forwarded_signals() -> Iterator[list[int]]:
    """Collect SIGHUP and SIGTERM for forwarding to the editor and ignore SIGINT.

    The editor owns the terminal, so a Ctrl-C reaches it and not us; a SIGINT sent to us
    is ignored (interface: Signals). The ignore is a no-op Python handler, not ``SIG_IGN``:
    ``SIG_IGN`` survives an exec and would make an editor with no handler of its own deaf
    to Ctrl-C, while a Python handler is reset to the default across the exec. The
    previous handlers come back on exit.
    """
    pending: list[int] = []
    if threading.current_thread() is not threading.main_thread():
        yield pending
        return

    def note(signum: int, _frame: FrameType | None) -> None:
        pending.append(signum)

    def ignore(_signum: int, _frame: FrameType | None) -> None:
        pass

    previous = {
        signal.SIGINT: signal.signal(signal.SIGINT, ignore),
        signal.SIGHUP: signal.signal(signal.SIGHUP, note),
        signal.SIGTERM: signal.signal(signal.SIGTERM, note),
    }
    try:
        yield pending
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


def _end_for_signal(proc: InteractiveProcess, pending: list[int], grace: float) -> NoReturn:
    """Forward the first signal, give the editor ``grace`` seconds, then raise the signal exit.

    A second signal while the editor is still running ends the wait at once (the group is
    killed); the exit code stays the one of the first signal.
    """
    first = pending[0]
    seen = len(pending)
    proc.send_signal(first)
    deadline = time.monotonic() + grace
    while not proc.wait(_POLL):
        if len(pending) > seen or time.monotonic() >= deadline:
            proc.close()
            break
    raise SignalExit(_SIGNAL_CODES[signal.Signals(first)], first)


def run_editor(
    config: Config,
    path: str | os.PathLike[str],
    *,
    tty: Tty,
    env: Mapping[str, str] | None = None,
    grace: float = DEFAULT_GRACE,
) -> Edited | EditorAbort:
    """Run the editor on ``path`` with the human's terminal and read the result back.

    The editor gets ``path`` as its last argument, the environment without the names in
    ``credential_env`` and its own process group as the terminal's foreground group. The
    terminal is restored afterwards on every exit. A SIGTERM or SIGHUP sent to us while it
    runs is forwarded to the editor (SIGKILL after ``grace`` seconds), the terminal is
    restored and :class:`SignalExit` (143 or 129) is raised, also when the editor ended
    first; a second signal during the grace kills the group at once; SIGINT is ignored.
    """
    source = os.environ if env is None else env
    try:
        argv = resolve_command(config, source)
    except EditorCommandError as exc:
        return EditorAbort("editor_command_invalid", str(exc))
    child_env = scrub_credential_env(source, config.credential_env)
    with terminal_session(tty), _forwarded_signals() as pending:
        try:
            proc = start_interactive([*argv, str(path)], env=child_env, tty_fd=tty.fd)
        except InteractiveStartError as exc:
            return EditorAbort("editor_not_started", sanitize(str(exc)))
        try:
            while True:
                exited = proc.wait(_POLL)
                if pending:  # also when the editor ended first: a signal is never lost
                    _end_for_signal(proc, pending, grace)
                if exited:
                    break
        finally:
            proc.close()
    code = proc.returncode
    if code is not None and code < 0:
        return EditorAbort("editor_signaled", f"the editor was ended by signal {-code}")
    if code != 0:
        return EditorAbort("editor_failed", f"the editor exited with status {code}")
    read = artifact.read_text(path, cap=artifact.EDITOR_FILE_CAP)
    if isinstance(read, artifact.Failure):
        return EditorAbort("file_unusable", sanitize(read.message))
    result = parse(read.text, config.title_chars)
    if isinstance(result, EditorAbort):
        return result
    return Edited(result.title, result.body, read.size, read.sha256)


def edit_text(
    config: Config,
    *,
    tty: Tty,
    tmp_root: Path,
    title: str,
    body: str,
    env: Mapping[str, str] | None = None,
    grace: float = DEFAULT_GRACE,
) -> Edited | EditorAbort:
    """Edit ``title`` and ``body``: a random 0600 file in a 0700 directory under ``tmp_root``.

    The directory and file are removed before returning, whatever happens.
    """
    workdir = Path(tempfile.mkdtemp(prefix="edit-", dir=tmp_root))  # mode 0700
    try:
        path = workdir / f"{secrets.token_hex(16)}.md"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(render(title, body))
        return run_editor(config, path, tty=tty, env=env, grace=grace)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
