"""The command table: every command, its flags, its argument checks and its handler.

How to add or finish a command
------------------------------

``COMMANDS`` is the one place commands are registered. Each ``Command`` names its
flags (``add_arguments``), the config keys a flag may override (``config_flags``), an
optional ``check`` that raises ``CliError`` for argument problems that need no store,
and its ``run`` handler. ``cli.main`` parses, loads the config, runs ``check`` and then
``run``; it owns the output, the ``--result-file`` and the exit code.

A later issue finishes its command in three small steps:

1. write the handler in its own module, ``run(ctx, args) -> Outcome``;
   return the result object (``schemas/cli/<command>.json``) and the human text, or raise
   ``CliError``;
2. replace ``run=not_implemented(...)`` of its row below with that handler;
3. add flags or checks only inside that command's ``_add_<command>`` and ``_check_<command>``.

A handler never prints, never calls ``sys.exit`` and never writes the result file.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from . import browse, create, draft, export, grammars, manage, prune, validate
from .errors import CliError, usage_error
from .runtime import Context, Outcome

Handler = Callable[[Context, argparse.Namespace], Outcome]
Check = Callable[[Context, argparse.Namespace], None]

LIST_STATUSES = (
    "drafting",
    "ready",
    "failed",
    "abandoned",
    "created",
    "sprint_failed",
    "unknown",
    "orphan",
)
ORIGINS = ("interactive", "headless")
MODES = ("interactive", "headless")
PLACEMENTS = ("here", "window")


@dataclass(frozen=True)
class Command:
    name: str
    help: str
    add_arguments: Callable[[argparse.ArgumentParser], None]
    run: Handler
    check: Check | None = None
    # Config keys (config.FLAG_KEYS) this command's flags may override, read from the parsed args.
    config_flags: Callable[[argparse.Namespace], Mapping[str, object]] | None = None
    # True when the command takes --result-file (draft, create and browse).
    result_file: bool = False
    # False for a result file that holds something other than the command's result or its error
    # envelope (browse's intent): an error, a usage error included, never writes it.
    result_on_error: bool = True
    # Turns the exit-2 error of a config that does not load into the error that carries the
    # command's own result document (validate prints its document whatever the exit code).
    on_config_error: Callable[[argparse.Namespace, CliError], CliError] | None = None
    # True when a flag may sit between the values of a repeated positional (``discard A --yes B``).
    intermixed: bool = False


def not_implemented(name: str) -> Handler:
    """The handler of a command whose issue has not landed: exit 1, nothing is written."""

    def run(ctx: Context, args: argparse.Namespace) -> Outcome:
        raise CliError("internal", f"the {name} command is not implemented yet")

    return run


def _result_file(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--result-file",
        metavar="PATH",
        type=grammars.path_arg,
        help="also write the --json document here (atomic, mode 0600; not on a signal exit)",
    )


def _ticket_label(parser: argparse.ArgumentParser, help_text: str) -> None:
    parser.add_argument(
        "--ticket-label",
        metavar="L",
        action="append",
        type=grammars.ticket_label,
        help=help_text,
    )


# --- draft ---------------------------------------------------------------------


def _add_draft(p: argparse.ArgumentParser) -> None:
    p.add_argument("--idea", metavar="TEXT", help="a short seed note (untrusted text)")
    p.add_argument(
        "--idea-file", metavar="F", type=grammars.path_arg, help="seed file, or - for stdin"
    )
    p.add_argument("--project", metavar="P", type=grammars.project)
    p.add_argument("--type", metavar="T", type=grammars.type_name)
    p.add_argument("--parent", metavar="KEY", type=grammars.parent)
    p.add_argument("--repo", metavar="R", type=grammars.repo)
    p.add_argument("--site", metavar="S", type=grammars.site)
    _ticket_label(p, "fixed ticket label (repeatable)")
    p.add_argument("--mode", choices=MODES)
    p.add_argument(
        "--placement",
        choices=PLACEMENTS,
        help="where an interactive session runs: here (this terminal) or window (a tmux window)",
    )
    p.add_argument(
        "--term-placement",
        metavar="NAME",
        type=grammars.term_placement,
        help="the termctl placement name for a window (only with --placement window)",
    )
    p.add_argument("--skill", metavar="NAME", type=grammars.skill)
    p.add_argument("--model", metavar="M")
    p.add_argument("--timeout", metavar="D")
    p.add_argument("--continue", dest="continue_id", metavar="DRAFT_ID", type=grammars.draft_ref)
    p.add_argument("--no-review", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    _result_file(p)


def _draft_config_flags(args: argparse.Namespace) -> Mapping[str, object]:
    return {
        "mode": args.mode,
        "model": args.model,
        "timeout": args.timeout,
        "skill": args.skill,
        "placement": args.placement,
        "term_placement": args.term_placement,
    }


def _check_draft(ctx: Context, args: argparse.Namespace) -> None:
    if args.idea is not None and args.idea_file is not None:
        raise usage_error("invalid_combination", "--idea and --idea-file cannot be combined")
    if args.continue_id is not None:
        seed_and_fixed = (
            args.idea,
            args.idea_file,
            args.project,
            args.type,
            args.parent,
            args.repo,
            args.site,
            args.ticket_label,
        )
        if any(v is not None for v in seed_and_fixed):
            raise usage_error(
                "invalid_combination",
                "--continue cannot be combined with the seed or the fixed-field flags",
            )
    if args.idea_file == "-" and ctx.config().mode != "headless":
        raise usage_error("stdin_conflict", "--idea-file - needs --mode headless")
    _check_placement_flags(ctx, args)


def _check_placement_flags(ctx: Context, args: argparse.Namespace) -> None:
    """A placement flag needs an interactive run, and a term placement needs a window. For a
    continuation the placement may come from the stored draft, so that is decided when it is
    prepared (a term placement with a stored ``here`` is refused there)."""
    if args.placement is None and args.term_placement is None:
        return
    if ctx.config().mode == "headless":
        raise usage_error(
            "invalid_combination", "--placement and --term-placement need an interactive run"
        )
    if args.continue_id is None and args.term_placement is not None:
        if ctx.config().placement != "window":
            raise usage_error("invalid_combination", "--term-placement needs the placement window")


# --- create --------------------------------------------------------------------


def _add_create(p: argparse.ArgumentParser) -> None:
    p.add_argument("draft_id", metavar="DRAFT_ID", type=grammars.draft_ref)
    p.add_argument("--type", metavar="T", type=grammars.type_name)
    p.add_argument("--project", metavar="P", type=grammars.project)
    p.add_argument("--parent", metavar="KEY", type=grammars.parent)
    p.add_argument("--assign", metavar="me|none|ACCOUNT", type=grammars.assign)
    _ticket_label(p, "replace the draft's ticket labels (repeatable; '' clears)")
    p.add_argument(
        "--set",
        dest="set_fields",
        metavar="NAME=VALUE|@FILE",
        action="append",
        type=grammars.field_assignment,
        help="set a field; NAME= removes it",
    )
    p.add_argument("--sprint", metavar="open|next|ID", type=grammars.sprint)
    p.add_argument("--board", metavar="B", type=grammars.board)
    p.add_argument("--site", metavar="S", type=grammars.site)
    p.add_argument("--again", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    _result_file(p)


def create_arguments(draft_id: str) -> argparse.Namespace:
    """The arguments of ``create DRAFT_ID`` with no flag, for a caller that runs it in-process."""
    parser = argparse.ArgumentParser(add_help=False)
    _add_create(parser)
    return parser.parse_args([draft_id])


def check_create(ctx: Context, args: argparse.Namespace) -> None:
    """The gate's first two steps (interface: Create order); ``--dry-run`` skips both."""
    if args.dry_run:
        return
    if not ctx.human_present():
        raise CliError("needs_human", "create needs a human at a terminal")
    if ctx.actor.startswith("auto:"):
        raise usage_error("human_only", "create is human-only: use a human: actor")


# --- list, show, discard, prune ------------------------------------------------


def _add_list(p: argparse.ArgumentParser) -> None:
    p.add_argument("--status", action="append", choices=LIST_STATUSES)
    p.add_argument("--origin", choices=ORIGINS)
    p.add_argument("--all", action="store_true", help="include created drafts")
    p.add_argument("--limit", type=grammars.limit, default=100, metavar="N")
    p.add_argument("--no-agents", action="store_true", help="offline: skip the agent lookup")


def _add_show(p: argparse.ArgumentParser) -> None:
    p.add_argument("draft_id", metavar="DRAFT_ID", type=grammars.draft_ref)
    p.add_argument("--body", action="store_true")
    p.add_argument("--field", metavar="NAME")


def _check_show(ctx: Context, args: argparse.Namespace) -> None:
    if args.field is not None and ctx.json:
        raise usage_error("invalid_combination", "--field cannot be combined with --json")
    if args.field is not None and args.body:
        raise usage_error("invalid_combination", "--field cannot be combined with --body")


def _add_discard(p: argparse.ArgumentParser) -> None:
    p.add_argument("draft_ids", metavar="DRAFT_ID", nargs="+", type=grammars.draft_ref)
    p.add_argument("--yes", action="store_true", help="skip the question")


def _check_discard(ctx: Context, args: argparse.Namespace) -> None:
    """Without ``--yes`` a human must be present (exit 13 before anything is read)."""
    if not args.yes and not ctx.human_present():
        raise CliError("needs_human", "discard needs a human at a terminal or --yes")


def _add_prune(p: argparse.ArgumentParser) -> None:
    p.add_argument("--dry-run", action="store_true")


# --- validate, export ----------------------------------------------------------


def _add_validate(p: argparse.ArgumentParser) -> None:
    p.add_argument("--probe", action="store_true")


def _add_export(p: argparse.ArgumentParser) -> None:
    p.add_argument("--audit", action="store_true")
    p.add_argument("--log", action="store_true")
    p.add_argument("--after-seq", metavar="N", type=grammars.sequence_number)


def _check_export(ctx: Context, args: argparse.Namespace) -> None:
    if args.audit == args.log:
        raise usage_error("missing_option", "export needs exactly one of --audit and --log")


# --- browse --------------------------------------------------------------------------------


def _add_browse(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--focus", metavar="DRAFT_ID", type=grammars.draft_ref, help="open on this draft"
    )
    p.add_argument(
        "--result-file",
        metavar="PATH",
        type=grammars.path_arg,
        help="write the chosen intent here (create, continue or back) instead of running it",
    )


# Each issue swaps its ``run`` and keeps the rest of its row.
COMMANDS: tuple[Command, ...] = (
    Command(
        "draft",
        "draft a ticket with a Claude session",
        _add_draft,
        run=draft.run,
        check=_check_draft,
        config_flags=_draft_config_flags,
        result_file=True,
    ),
    Command(
        "create",
        "review a draft and create the ticket",
        _add_create,
        run=create.run,
        check=check_create,
        result_file=True,
    ),
    Command("list", "list drafts", _add_list, run=manage.run_list),
    Command("show", "show one draft", _add_show, run=manage.run_show, check=_check_show),
    Command(
        "discard",
        "delete drafts",
        _add_discard,
        run=manage.run_discard,
        check=_check_discard,
        intermixed=True,
    ),
    Command("prune", "delete expired drafts", _add_prune, run=prune.run),
    Command(
        "validate",
        "check the setup offline",
        _add_validate,
        run=validate.run,
        on_config_error=validate.config_failure,
    ),
    Command(
        "export",
        "print the audit or log file",
        _add_export,
        run=export.run,
        check=_check_export,
    ),
    Command(
        "browse",
        "pick a draft in a terminal screen (needs the tui extra)",
        _add_browse,
        run=browse.run,
        check=browse.check,
        result_file=True,
        result_on_error=False,
    ),
)
