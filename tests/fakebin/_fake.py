"""Shared engine of the fake ``ticketctl`` and ``agent-spawn`` (one copy per repo).

Run as ``_fake.py TOOL ARGS...`` by the two wrapper scripts next to it. The
scenario file named by ``TC_FAKE_SCENARIO`` scripts the calls; see
``tests/support.py`` (``Scenario``) for the writer and the format:

    {"ticketctl": [entry, ...], "agent-spawn": [entry, ...]}

An entry is ``{"match": [token, ...], "times": 1, "exit": 0, "stdout": "",
"stdout_json": <any>, "stderr": "", "delay": 0.0, "schema": "<pinned schema>"}``.
Every key is optional. ``match`` lists argv tokens that must all be present;
``times`` is how often the entry may answer (``null`` for unlimited). The first
entry that matches and still has calls left answers. A call no entry answers
exits 99 with a message on stderr. Every call, answered or not, is appended to
``<scenario>.calls.jsonl`` with its argv and stdin, so a test can read back
what the code under test sent.

Only the standard library is used. The fake never reads the environment beyond
the two ``TC_FAKE_*`` names and never prints it.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time

NO_ENTRY_EXIT = 99


def main(argv: list[str]) -> int:
    tool, args = argv[0], argv[1:]
    path = os.environ.get("TC_FAKE_SCENARIO")
    if not path:
        print(f"fake {tool}: TC_FAKE_SCENARIO is not set", file=sys.stderr)
        return NO_ENTRY_EXIT
    stdin = "" if sys.stdin.isatty() else sys.stdin.read()
    with open(path) as fh:
        entries = json.load(fh).get(tool, [])

    with open(path + ".calls.jsonl", "a+") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.seek(0)
        used: dict[int, int] = {}
        for line in log:
            rec = json.loads(line)
            if rec["tool"] == tool and rec["entry"] is not None:
                used[rec["entry"]] = used.get(rec["entry"], 0) + 1
        chosen = None
        for i, entry in enumerate(entries):
            if not all(tok in args for tok in entry.get("match", [])):
                continue
            times = entry.get("times", 1)
            if times is not None and used.get(i, 0) >= times:
                continue
            chosen = i
            break
        log.write(json.dumps({"tool": tool, "argv": args, "stdin": stdin, "entry": chosen}) + "\n")
        log.flush()

    if chosen is None:
        print(f"fake {tool}: no scenario entry for argv {args!r}", file=sys.stderr)
        return NO_ENTRY_EXIT
    entry = entries[chosen]
    delay = float(entry.get("delay", 0))
    if delay > 0:
        time.sleep(delay)
    out = entry.get("stdout", "")
    if "stdout_json" in entry:
        out = json.dumps(entry["stdout_json"])
    sys.stdout.write(out)
    sys.stdout.flush()
    sys.stderr.write(entry.get("stderr", ""))
    sys.stderr.flush()
    return int(entry.get("exit", 0))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
