"""Shared engine of the fake ``ticketctl`` and ``agent-spawn`` (one copy per repo).

Run as ``_fake.py TOOL ARGS...`` by the two wrapper scripts next to it. The
scenario file named by ``TC_FAKE_SCENARIO`` scripts the calls; see
``tests/support.py`` (``Scenario``) for the writer and the format:

    {"ticketctl": [entry, ...], "agent-spawn": [entry, ...]}

An entry is ``{"match": [token, ...], "forbid": [token, ...], "times": 1,
"exit": 0, "stdout": "", "stdout_json": <any>, "stderr": "", "delay": 0.0,
"schema": "<pinned schema>", "signal": "SIGINT"}``. Every key is optional.

``match`` is an ordered prefix of the call's positional tokens (the arguments
that do not start with ``-``; the subcommand words come first) plus flags by
presence (``--flag`` or ``--flag=value``). A flag's value after the subcommand is
positional too, so an entry for ``create`` never answers ``search --text create``.
Because the fake does not know which flags take a value, a flag with a value must
come after the subcommand tokens: ``ticketctl --site S create`` counts ``S`` as the
first positional token, never matches ``match=["create"]`` and fails loudly with
exit 99 and a stderr line naming the argv.
``forbid`` lists tokens that must be absent, so a ``create --dry-run`` entry can
refuse ``--yes``. ``times`` is how often the entry may answer (``null`` for
unlimited). The first entry that matches and still has calls left answers. A
call no entry answers exits 99 with a message on stderr. Every call, answered or
not, is appended to ``<scenario>.calls.jsonl`` with its argv and stdin, so a test
can read back what the code under test sent (and the fake's own ``pid``, so a test can end
exactly that process).

Output: ``stdout_json`` is printed as JSON plus a newline; ``stdout`` is printed
exactly. ``stderr`` is written whatever the exit code. For ``agent-spawn``
``launch``, ``resume`` and ``wait``, a ``--result-file PATH`` argument receives
the same text as stdout, written atomically (mode 0600), and only when something
is printed; a failure to write it is a warning on stderr and changes no exit code.

Signals: SIGINT ends the fake with exit 130 and the line ``TOOL: interrupted`` on
stderr and no output (ticketctl's documented behavior); ``agent-spawn`` also
handles SIGTERM with exit 143. ``ticketctl`` leaves SIGTERM at its default. An
entry's ``signal`` makes the fake send that signal to itself after the delay
instead of printing, which is how a test models an interrupted call. Signals are
held back while the call is recorded, so the consumption accounting is never cut.

Only the standard library is used. The fake never reads the environment beyond
the two ``TC_FAKE_*`` names and never prints it.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import sys
import time

NO_ENTRY_EXIT = 99
RESULT_FILE_COMMANDS = {"launch", "resume", "wait"}
SIGNAL_BY_NAME = {"SIGINT": signal.SIGINT, "SIGTERM": signal.SIGTERM}
HANDLED_SIGNALS = {"ticketctl": (signal.SIGINT,), "agent-spawn": (signal.SIGINT, signal.SIGTERM)}


def has_token(args: list[str], token: str) -> bool:
    """A token is present exactly, or as ``--flag=value`` when it is a long flag."""
    if token in args:
        return True
    return token.startswith("--") and any(a.startswith(token + "=") for a in args)


def matches(entry: dict, args: list[str]) -> bool:
    positional = [a for a in args if not a.startswith("-")]
    wanted = [t for t in entry.get("match", []) if not t.startswith("-")]
    flags = [t for t in entry.get("match", []) if t.startswith("-")]
    if positional[: len(wanted)] != wanted:
        return False
    if not all(has_token(args, f) for f in flags):
        return False
    return not any(has_token(args, t) for t in entry.get("forbid", []))


def install_handlers(tool: str) -> None:
    code = {signal.SIGINT: 130, signal.SIGTERM: 143}

    def interrupted(signum: int, frame: object) -> None:
        sys.stderr.write(f"{tool}: interrupted\n")
        sys.stderr.flush()
        os._exit(code[signal.Signals(signum)])

    for sig in HANDLED_SIGNALS[tool]:
        signal.signal(sig, interrupted)


def result_file(args: list[str]) -> str | None:
    if not args or args[0] not in RESULT_FILE_COMMANDS:
        return None
    for i, a in enumerate(args):
        if a == "--result-file" and i + 1 < len(args):
            return args[i + 1]
        if a.startswith("--result-file="):
            return a.split("=", 1)[1]
    return None


def write_result_file(path: str, text: str) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv: list[str]) -> int:
    tool, args = argv[0], argv[1:]
    install_handlers(tool)
    path = os.environ.get("TC_FAKE_SCENARIO")
    if not path:
        print(f"fake {tool}: TC_FAKE_SCENARIO is not set", file=sys.stderr)
        return NO_ENTRY_EXIT
    stdin = "" if sys.stdin.isatty() else sys.stdin.read()
    with open(path) as fh:
        entries = json.load(fh).get(tool, [])

    # A signal that arrives while the call is recorded waits until the record is complete.
    blocked = {signal.SIGINT, signal.SIGTERM}
    signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
    try:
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
                if not matches(entry, args):
                    continue
                times = entry.get("times", 1)
                if times is not None and used.get(i, 0) >= times:
                    continue
                chosen = i
                break
            log.write(
                json.dumps(
                    {
                        "tool": tool,
                        "argv": args,
                        "stdin": stdin,
                        "entry": chosen,
                        "pid": os.getpid(),
                    }
                )
                + "\n"
            )
            log.flush()
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, blocked)

    if chosen is None:
        print(
            f"fake {tool}: no scenario entry for argv {args!r} "
            "(flags with values must come after the subcommand tokens)",
            file=sys.stderr,
        )
        return NO_ENTRY_EXIT
    entry = entries[chosen]
    delay = float(entry.get("delay", 0))
    if delay > 0:
        time.sleep(delay)
    if "signal" in entry:
        signal.raise_signal(SIGNAL_BY_NAME[entry["signal"]])
        time.sleep(30)  # a handled signal has already exited; an unhandled one ends the process
    out = entry.get("stdout", "")
    if "stdout_json" in entry:
        out = json.dumps(entry["stdout_json"]) + "\n"
    sys.stdout.write(out)
    sys.stdout.flush()
    sys.stderr.write(entry.get("stderr", ""))
    sys.stderr.flush()
    target = result_file(args)
    if target is not None and out:
        try:
            write_result_file(target, out)
        except OSError as exc:
            sys.stderr.write(f"fake {tool}: warning: --result-file not written: {exc}\n")
            sys.stderr.flush()
    return int(entry.get("exit", 0))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
