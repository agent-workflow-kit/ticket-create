"""Command-line entry point for ticket-create.

``main`` parses the arguments, loads the config, runs the command's check and handler
(``commands.py``) and owns every output and the exit code: the human text, the
``--json`` document, the ``--result-file`` and the error envelope. Handlers return an
``Outcome`` or raise ``CliError``; they never print or exit.

Stdout and stderr: with ``--json`` stdout holds exactly one JSON document (the result
object, or the error envelope on failure) and stderr only warnings. Without it, a
result's text goes to stdout (unless ``--quiet``) and an error to stderr.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NoReturn

from . import __version__, grammars
from .commands import COMMANDS, Command
from .config import ConfigError, load_config
from .errors import (
    CliError,
    envelope,
    from_config_error,
    internal_error,
    invalid_argument,
    usage_error,
)
from .result_file import render, write_result_file
from .runtime import Context, Outcome
from .sanitize import sanitize
from .terminal import human_present as tty_present

PROG = "ticket-create"
DESCRIPTION = "Skill-wrapper that drafts tickets with Claude and creates them after confirmation."

EXIT_SIGINT = 130


class _Parser(argparse.ArgumentParser):
    """A parser whose errors raise exit 2 ``invalid_argument`` instead of exiting itself."""

    def error(self, message: str) -> NoReturn:
        raise invalid_argument(message)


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
        child = sub.add_parser(command.name, help=command.help, allow_abbrev=False)
        _add_globals(child, "sub_")
        command.add_arguments(child)
    return parser


def _merge_globals(args: argparse.Namespace) -> Context:
    """Combine the two copies of each global flag into a ``Context`` (no config loaded yet)."""
    verbose = args.verbose or args.sub_verbose
    quiet = args.quiet or args.sub_quiet
    if verbose and quiet:
        raise usage_error("invalid_combination", "--verbose and --quiet cannot be combined")
    decision_ids = tuple((args.decision_id or []) + (args.sub_decision_id or []))
    if len(decision_ids) > grammars.MAX_DECISION_IDS:
        raise invalid_argument(f"at most {grammars.MAX_DECISION_IDS} --decision-id values")
    config = args.sub_config if args.sub_config is not None else args.config
    actor = args.sub_actor if args.sub_actor is not None else args.actor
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


def _wants_json(argv: Sequence[str]) -> bool:
    """Whether ``--json`` was given, for an error that happens before the parse finished."""
    for arg in argv:
        if arg == "--":
            return False
        if arg == "--json":
            return True
    return False


def _error_text(err: CliError, verbose: bool) -> str:
    lines = [f"{PROG}: error: {sanitize(err.message)}"]
    candidates = err.details.get("candidates")
    if isinstance(candidates, list):
        lines.extend(f"  candidate: {sanitize(str(c))}" for c in candidates)
    if verbose:
        reason = f"/{err.reason}" if err.reason else ""
        lines.append(f"  ({err.code}{reason}, exit {err.exit_code})")
    return "\n".join(lines) + "\n"


def _report_error(
    err: CliError, ctx: Context | None, json_mode: bool, result_file: str | None
) -> int:
    document = envelope(err, sanitize)
    if result_file is not None:
        write_result_file(result_file, document)
    if json_mode:
        sys.stdout.write(render(document))
    else:
        sys.stderr.write(_error_text(err, bool(ctx and ctx.verbose)))
    return err.exit_code


def _report_success(outcome: Outcome, ctx: Context, result_file: str | None) -> int:
    if result_file is not None:
        write_result_file(result_file, outcome.result)
    if ctx.json:
        sys.stdout.write(render(outcome.result))
    elif outcome.text and not ctx.quiet:
        sys.stdout.write(sanitize(outcome.text))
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
    result_file: str | None = None
    try:
        args = parser.parse_args(args_list)
        if args.command is None:
            if not args.json:
                parser.print_help(sys.stderr)
            raise usage_error("missing_option", "a command is required")
        ctx = _merge_globals(args)
        if env is not None:
            ctx.env = env
        if human_present is not None:
            ctx.human_present = human_present
        command = _command(args.command)
        if command.result_file:
            result_file = args.result_file
        flags = command.config_flags(args) if command.config_flags else None
        try:
            ctx.loaded = load_config(env=ctx.env, config_path=ctx.config_path, flags=flags)
        except ConfigError as exc:
            raise from_config_error(exc) from None
        if command.check is not None:
            command.check(ctx, args)
        return _report_success(command.run(ctx, args), ctx, result_file)
    except CliError as err:
        return _report_error(err, ctx, ctx.json if ctx else _wants_json(args_list), result_file)
    except KeyboardInterrupt:
        return EXIT_SIGINT  # TODO(#36): signal handling and the exit-code rule of create
    except Exception as exc:
        return _report_error(
            internal_error(exc), ctx, ctx.json if ctx else _wants_json(args_list), result_file
        )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
