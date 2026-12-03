"""Command-line entry point for ticket-create.

``main`` parses the arguments, loads the config, runs the command's check and handler
(``commands.py``) and owns every output and the exit code: the human text, the
``--json`` document, the ``--result-file`` and the error envelope. Handlers return an
``Outcome`` or raise ``CliError``; they never print or exit.

Stdout and stderr: with ``--json`` stdout holds exactly one JSON document (the result
object, or the error envelope on failure) and stderr only warnings. Without it, a
result's text goes to stdout and an error to stderr; ``--quiet`` hides only stderr warnings.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any, NoReturn, TextIO, TypeVar, overload

from . import __version__, grammars
from .commands import COMMANDS, Command
from .config import ConfigError, load_config
from .errors import (
    CliError,
    clean,
    envelope,
    from_config_error,
    internal_error,
    invalid_argument,
    usage_error,
)
from .result_file import render, write_result_file
from .runtime import Context, Outcome
from .sanitize import sanitize
from .terminal import SignalExit, raise_on_signals
from .terminal import human_present as tty_present

PROG = "ticket-create"
DESCRIPTION = "Skill-wrapper that drafts tickets with Claude and creates them after confirmation."

EXIT_SIGINT = 130

_N = TypeVar("_N")


class _Parser(argparse.ArgumentParser):
    """A parser whose errors raise exit 2 ``invalid_argument`` instead of exiting itself."""

    _intermixing = False

    def __init__(self, *args: Any, intermixed: bool = False, **kwargs: Any) -> None:
        # A command whose positionals take several values (``discard A --yes B``) sets this.
        self.intermixed = intermixed
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        raise invalid_argument(message)

    @overload
    def parse_known_args(
        self, args: Iterable[str] | None = None, namespace: None = None
    ) -> tuple[argparse.Namespace, list[str]]: ...

    @overload
    def parse_known_args(
        self, args: Iterable[str] | None, namespace: _N
    ) -> tuple[_N, list[str]]: ...

    @overload
    def parse_known_args(self, *, namespace: _N) -> tuple[_N, list[str]]: ...

    def parse_known_args(
        self, args: Iterable[str] | None = None, namespace: Any = None
    ) -> tuple[Any, list[str]]:
        if not self.intermixed or self._intermixing:
            return super().parse_known_args(args, namespace)
        self._intermixing = True  # parse_known_intermixed_args calls back into this method
        try:
            return self.parse_known_intermixed_args(args, namespace)
        finally:
            self._intermixing = False


def _add_globals(parser: argparse.ArgumentParser, prefix: str) -> None:
    """The global flags. The main parser and every subcommand parser take them, so
    ``ticket-create --json list`` and ``ticket-create list --json`` both work; the
    subcommand copies use a prefixed ``dest`` so ``_merge_globals`` can combine them."""
    parser.add_argument(
        "--json", dest=f"{prefix}json", action="store_true", help="machine-readable JSON output"
    )
    parser.add_argument(
        "--config",
        dest=f"{prefix}config",
        metavar="PATH",
        type=grammars.path_arg,
        help="use this config file (disables config.d)",
    )
    parser.add_argument("--verbose", dest=f"{prefix}verbose", action="store_true")
    parser.add_argument("--quiet", dest=f"{prefix}quiet", action="store_true")
    parser.add_argument(
        "--actor",
        dest=f"{prefix}actor",
        metavar="STRING",
        type=grammars.actor,
        help="human:<name> or auto:<name> (default human:<user>, or auto:unknown with no human)",
    )
    parser.add_argument(
        "--decision-id",
        dest=f"{prefix}decision_id",
        metavar="ID",
        action="append",
        type=grammars.decision_id,
        help="repeatable; recorded in the audit and forwarded to lower tools",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog=PROG, description=DESCRIPTION, allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    _add_globals(parser, "")
    sub = parser.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)
    for command in COMMANDS:
        child = sub.add_parser(
            command.name, help=command.help, allow_abbrev=False, intermixed=command.intermixed
        )
        _add_globals(child, "sub_")
        command.add_arguments(child)
    return parser


def _single(flag: str, before: str | None, after: str | None) -> str | None:
    """One value of a flag given before and/or after the command; two different values conflict."""
    if before is not None and after is not None and before != after:
        raise usage_error("invalid_combination", f"{flag} was given twice with different values")
    return after if after is not None else before


def _merge_globals(args: argparse.Namespace) -> Context:
    """Combine the two copies of each global flag into a ``Context`` (no config loaded yet)."""
    verbose = args.verbose or args.sub_verbose
    quiet = args.quiet or args.sub_quiet
    if verbose and quiet:
        raise usage_error("invalid_combination", "--verbose and --quiet cannot be combined")
    decision_ids = tuple((args.decision_id or []) + (args.sub_decision_id or []))
    if len(decision_ids) > grammars.MAX_DECISION_IDS:
        raise invalid_argument(f"at most {grammars.MAX_DECISION_IDS} --decision-id values")
    config = _single("--config", args.config, args.sub_config)
    actor = _single("--actor", args.actor, args.sub_actor)
    return Context(
        json=args.json or args.sub_json,
        quiet=quiet,
        verbose=verbose,
        config_path=Path(config) if config is not None else None,
        actor_arg=actor,
        decision_ids=decision_ids,
        env=os.environ,
        human_present=tty_present,
    )


def _command(name: str) -> Command:
    for command in COMMANDS:
        if command.name == name:
            return command
    raise AssertionError(f"parser accepted unknown command {name!r}")


def _value_options(parser: argparse.ArgumentParser) -> frozenset[str]:
    """Every option of the main parser and of the subcommand parsers that takes a value."""
    parsers = [parser]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            parsers.extend(action.choices.values())
    return frozenset(
        opt
        for p in parsers
        for action in p._actions
        if action.nargs != 0
        for opt in action.option_strings
    )


def _prescan(argv: Sequence[str], parser: argparse.ArgumentParser) -> tuple[bool, str | None]:
    """``--json`` and ``--result-file`` read from the raw arguments, for an error that happens
    before the parse finished. Stops at ``--``; a token that is the value of a value-taking
    option is not an option. The result file counts only for a command that takes it."""
    value_options = _value_options(parser)
    wants_json = False
    result_file: str | None = None
    command: str | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            break
        if arg == "--json":
            wants_json = True
        elif arg.startswith("--result-file="):
            result_file = arg.partition("=")[2]
        elif arg in value_options:
            if arg == "--result-file" and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                result_file = argv[i + 1]
                i += 1
            elif arg != "--result-file":
                i += 1
        elif not arg.startswith("-") and command is None:
            command = arg
        i += 1
    takes_it = any(c.name == command and c.result_file and c.result_on_error for c in COMMANDS)
    try:
        usable = takes_it and result_file is not None and grammars.path_arg(result_file)
    except argparse.ArgumentTypeError:
        usable = False
    return wants_json, (result_file if usable else None)


def _error_text(err: CliError, verbose: bool) -> str:
    lines = [f"{PROG}: error: {sanitize(err.message)}"]
    if err.text:
        lines.append(sanitize(err.text.rstrip("\n")))
    candidates = err.details.get("candidates")
    if isinstance(candidates, list):
        lines.extend(f"  candidate: {sanitize(str(c))}" for c in candidates)
    if verbose:
        reason = f"/{err.reason}" if err.reason else ""
        lines.append(f"  ({err.code}{reason}, exit {err.exit_code})")
    return "\n".join(lines) + "\n"


def _emit(stream: TextIO, text: str) -> None:
    """Write and flush; an output failure (closed pipe, full disk) never changes the exit code.

    After a failure the descriptor is pointed at the null device so the flush at exit does not
    print "Exception ignored" either."""
    try:
        stream.write(text)
        stream.flush()
    except (OSError, ValueError):
        try:
            target = stream.fileno()
        except (OSError, ValueError, AttributeError):
            return
        if target not in (1, 2):  # not the process's own stdout or stderr: nothing to protect
            return
        try:
            null = os.open(os.devnull, os.O_WRONLY)
        except OSError:
            return
        try:
            os.dup2(null, target)
        except OSError:
            pass
        finally:
            os.close(null)


def _render_error(err: CliError) -> tuple[CliError, dict[str, Any], str]:
    """The error, its document and the document text; a document that cannot be rendered
    (NaN, an unserializable value) is replaced by an ``internal`` error."""
    try:
        document = envelope(err, sanitize)
        return err, document, render(document)
    except (ValueError, TypeError, RecursionError) as exc:
        err = internal_error(exc)
        document = envelope(err, sanitize)
        return err, document, render(document)


def _report_error(
    err: CliError, ctx: Context | None, json_mode: bool, result_file: str | None
) -> int:
    err, document, text = _render_error(err)
    if result_file is not None:
        write_result_file(result_file, document)
    if json_mode:
        _emit(sys.stdout, text)
    else:
        if err.text and not (ctx and ctx.quiet):
            _emit(sys.stdout, sanitize(err.text))
        _emit(sys.stderr, _error_text(err, bool(ctx and ctx.verbose)))
    return err.exit_code


def _report_records(outcome: Outcome, ctx: Context) -> int:
    """JSON lines (export): one compact sanitized record per line, with or without ``--json``."""
    lines = [
        json.dumps(clean(r, sanitize), separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        for r in outcome.records or ()
    ]
    if outcome.notice and not ctx.quiet:
        _emit(sys.stderr, sanitize(outcome.notice))
    _emit(sys.stdout, "".join(f"{line}\n" for line in lines))
    return 0


def _report_success(outcome: Outcome, ctx: Context, result_file: str | None) -> int:
    if outcome.records is not None:
        return _report_records(outcome, ctx)
    result = clean(outcome.result, sanitize)
    text = render(result)  # raises ValueError for NaN: main reports it as internal
    if result_file is not None:
        write_result_file(result_file, result)
    if ctx.json:
        _emit(sys.stdout, text)
    elif outcome.text:  # data, not a warning: --quiet hides only stderr warnings
        _emit(sys.stdout, sanitize(outcome.text))
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    human_present: Callable[[], bool] | None = None,
) -> int:
    """Run one command; return the exit code. ``--help`` and ``--version`` exit through argparse."""
    args_list = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    ctx: Context | None = None
    wants_json, result_file = _prescan(args_list, parser)
    error_file = result_file  # what an error writes: the prescan's, then the command's own
    try:
        args = parser.parse_args(args_list)
        if args.command is None:
            if not args.json:
                _emit(sys.stderr, parser.format_help())
            raise usage_error("missing_option", "a command is required")
        command = _command(args.command)
        result_file = args.result_file if command.result_file else None
        error_file = result_file if command.result_on_error else None
        ctx = _merge_globals(args)
        if env is not None:
            ctx.env = env
        if human_present is not None:
            ctx.human_present = human_present
        flags = command.config_flags(args) if command.config_flags else None
        try:
            ctx.loaded = load_config(env=ctx.env, config_path=ctx.config_path, flags=flags)
        except ConfigError as exc:
            err = from_config_error(exc)
            if command.on_config_error is not None:
                err = command.on_config_error(args, err)
            raise err from None
        if command.check is not None:
            command.check(ctx, args)
        outcome = command.run(ctx, args)
        if outcome.follow_up is None:
            return _report_success(outcome, ctx, result_file)
        # The handler's own signal handling has ended; a follow-up (the review offer) must still
        # exit 130, 129 or 143 on a signal, from the printing of the result on. The handlers are
        # put back by the finalizer (the follow-up may install its own on top, as create does, and
        # they must come off first), or right away when the follow-up did nothing.
        stack = ExitStack()
        stack.enter_context(raise_on_signals())
        ctx.finalizers.append(stack.close)
        code = _report_success(outcome, ctx, result_file)
        after = outcome.follow_up()
        if after is None:
            stack.close()
            return code
        return _report_success(after, ctx, None)
    except CliError as err:
        return _report_error(err, ctx, ctx.json if ctx else wants_json, error_file)
    except SignalExit as sig:  # Ctrl-C at a prompt, SIGHUP, SIGTERM: nothing is printed
        return sig.code  # 130, 129 or 143 after the command's own cleanup
    except KeyboardInterrupt:
        return EXIT_SIGINT  # a Ctrl-C where no command handler was installed yet
    except Exception as exc:
        return _report_error(internal_error(exc), ctx, ctx.json if ctx else wants_json, error_file)
    finally:
        if ctx is not None:
            ctx.finalize()  # create: the signal deferral ends only after the output is written


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
