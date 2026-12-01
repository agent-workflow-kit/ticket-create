"""``export --audit | --log [--after-seq N]``: the public records as JSON lines.

Reads the file through the bounded reader (``records.read_records``): a line that is not a valid
record is skipped and only counted, a symlink, a FIFO, a directory, a file with an extra hard link
or a foreign file is exit 1 ``internal``, a missing file (or state directory) prints nothing. The
command is read-only: it creates no directory, opens the file read-only and never changes a mode.
It checks the state directory only as far as that allows (not a symlink, a directory, owned by the
caller); it does not tighten its mode. At most ``EXPORT_LIMIT`` records are printed; a longer tail
is cut with a notice that names the ``--after-seq`` value to continue from. The command takes no
lease and never writes. Output is the same with and without ``--json``; ``--quiet`` hides only
the notice.
"""

from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path

from . import audit, log
from .errors import CliError
from .records import ReadResult, RecordWriteError
from .runtime import Context, Outcome
from .state import StateError, state_dir

EXPORT_LIMIT = 10_000


def _notice(result: ReadResult, after_seq: int) -> str:
    lines: list[str] = []
    if result.skipped:
        lines.append(f"warning: skipped {result.skipped} unreadable line(s)")
    if result.truncated:
        last = result.records[-1]["seq"] if result.records else after_seq
        lines.append(
            f"warning: output cut at {len(result.records)} records; "
            f"continue with --after-seq {last}"
        )
    return "".join(f"ticket-create: {line}\n" for line in lines)


def _check_root(root: Path) -> bool:
    """False when the state directory does not exist; refuses an unsafe one (never creates)."""
    try:
        st = os.lstat(root)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise CliError("internal", f"cannot open ticket-create: {exc.strerror}") from None
    if stat.S_ISLNK(st.st_mode):
        raise CliError("internal", "cannot open ticket-create (a symlink is refused)")
    if not stat.S_ISDIR(st.st_mode):
        raise CliError("internal", "ticket-create is not a directory")
    if st.st_uid != os.geteuid():
        raise CliError("internal", "ticket-create is not owned by the current user")
    return True


def run(ctx: Context, args: argparse.Namespace) -> Outcome:
    after_seq = args.after_seq or 0
    try:
        root = state_dir(ctx.env)
        if not _check_root(root):
            return Outcome(result={}, records=(), notice="")
        reader = audit.read if args.audit else log.read
        result = reader(root, after_seq=after_seq, limit=EXPORT_LIMIT)
    except StateError as exc:
        raise CliError(exc.code, exc.message) from None
    except RecordWriteError as exc:
        raise CliError("internal", exc.message) from None
    return Outcome(result={}, records=tuple(result.records), notice=_notice(result, after_seq))
