"""A hook command for the tests: records what it was given, then behaves as told.

Run as ``python hook_probe.py OUTDIR [exit=N] [sleep=S] [stdout=TEXT] [stderr=TEXT] [flood=N]
``. It writes ``OUTDIR/<n>.json`` (``n`` counts the runs of this directory) with
the argv after the program, the standard input text, the environment NAMES and the three
documented hook variables; it never writes an environment value other than those three.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HOOK_VARS = ("TICKET_CREATE_HOOK", "TICKET_CREATE_ID", "TICKET_CREATE_OBJECT_TYPE")


def main() -> int:
    out = Path(sys.argv[1])
    opts = dict(a.split("=", 1) for a in sys.argv[2:])
    n = len(list(out.glob("*.json"))) + 1
    record = {
        "argv": sys.argv[1:],
        "pid": os.getpid(),
        "pgid": os.getpgrp(),
        "stdin": sys.stdin.read(),
        "env_names": sorted(os.environ),
        "hook_vars": {k: os.environ.get(k) for k in HOOK_VARS},
        "time": time.time(),
    }
    (out / f"{n}.json").write_text(json.dumps(record))
    if "stdout" in opts:
        sys.stdout.write(opts["stdout"].replace("\\n", "\n"))
        sys.stdout.flush()
    if "stderr" in opts:
        sys.stderr.write(
            opts["stderr"].replace("\\x1b", "\x1b").replace("\\x07", "\x07").replace("\\n", "\n")
        )
        sys.stderr.flush()
    if "flood" in opts:
        chunk = b"x" * 65536
        for _ in range(int(opts["flood"])):
            sys.stdout.buffer.write(chunk)
            sys.stderr.buffer.write(chunk)
        sys.stdout.flush()
        sys.stderr.flush()
    time.sleep(float(opts.get("sleep", "0")))
    return int(opts.get("exit", "0"))


if __name__ == "__main__":
    raise SystemExit(main())
