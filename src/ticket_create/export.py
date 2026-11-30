"""``export --audit | --log [--after-seq N]``: the public records as JSON lines.

Reads the file through the bounded reader (``records.read_records``): a line that is not a valid
record is skipped and only counted, a symlinked or foreign file is exit 1 ``internal``, a missing
file prints nothing. At most ``EXPORT_LIMIT`` records are printed; a longer tail is cut with a
notice that names the ``--after-seq`` value to continue from. The command takes no lease and never
writes. Output is the same with and without ``--json``; ``--quiet`` hides only the notice.
"""

from __future__ import annotations

import argparse

from . import audit, log
from .errors import CliError
from .records import ReadResult, RecordWriteError
from .runtime import Context, Outcome
from .state import StateError, ensure_state_dir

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


def run(ctx: Context, args: argparse.Namespace) -> Outcome:
    after_seq = args.after_seq or 0
    try:
        paths = ensure_state_dir(ctx.env)
        reader = audit.read if args.audit else log.read
        result = reader(paths.root, after_seq=after_seq, limit=EXPORT_LIMIT)
    except StateError as exc:
        raise CliError(exc.code, exc.message) from None
    except RecordWriteError as exc:
        raise CliError("internal", exc.message) from None
    return Outcome(result={}, records=tuple(result.records), notice=_notice(result, after_seq))
