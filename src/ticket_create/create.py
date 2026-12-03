"""``create``: the gate, the overrides, the plan round and the review loop (Create order, 1 to 5).

``run`` is the handler. It enters the gate, applies the flags to a copy of the draft, checks the
freeze, and then, per round, builds the work directory, runs ``ticketctl create --dry-run`` as the
human actor, derives the screen state and looks for near-duplicates (first round, and again only
when the title changed). ``--dry-run`` stops there and prints the screen's facts. Otherwise the
review loop saves the overrides this call gave (transition T9, once, when the prompt is reached),
draws the screen on ``/dev/tty`` and reads one answer:

* ``e`` edits the title and body in the editor, saves the new text to the draft (T9, listed in
  ``overrides``) and plans again; the set of cut items already shown is cleared;
* ``v`` shows the cut items and draws again;
* ``y`` or ``yes`` (only when the screen offered it: nothing cut, or every cut item shown, and the
  terminal still the size it was drawn at) ends the loop with :class:`Approved`;
* ``accept`` (``already_created`` with a known key) ends it with :class:`AcceptChosen`;
* anything else ends it with :class:`Cancelled` (exit 20, or 22 for a blocked screen).

The human is the only authority: ``y`` is read from the terminal only, never from argv, stdin or
the environment, and nothing the model wrote reaches the screen except through the row allocator.

What this module does not do, and who does:

The sprint (issue #39) is :mod:`ticket_create.sprint`: ``Review.plan`` resolves ``--sprint`` before
the screen, ``_landed`` runs the sprint step after a create and ``_sprint_only_run`` is the
sprint-only run. ``accept`` (T15) is :func:`accept_step` (issue #38).

The write (step 6, issue #37) is :func:`write_step`: see its section below. The finish step, the
deferral of signals in the write window and the exit-code rule are
:mod:`ticket_create.finish` (issue #36); ``run`` below hands it the parts of this module's
cleanup: the work directory, the lease, the hook runner, the terminal and the store.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import signal
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from typing import Any, NoReturn

from . import (
    audit,
    drafts,
    gate,
    hooks,
    links,
    log,
    overrides,
    prefetch,
    screen_state,
    siblings,
    sprint,
    transitions,
)
from . import ticketctl_client as tc
from .config import Config
from .drafts import Draft
from .editor import Edited, EditorAbort, edit_text
from .errors import CliError, internal_error
from .finish import AttemptFacts, CreateCall, OpenRecord, Parts
from .grammars import MAX_DECISION_IDS
from .records import RecordInvalid
from .review import FactValues, Item, build_facts, build_items, render_screen, suggested_value
from .runtime import Context, Outcome, normalize_actor_name
from .sanitize import CUT_MARKER, sanitize
from .screen_state import ScreenState, check_freeze, existing_ticket, plan_and_screen, prompt_line
from .state import StateError, Store, open_store
from .terminal import (
    SignalExit,
    Tty,
    deferred_signals,
    open_tty,
    raise_on_signals,
    read_answer,
    signal_exit,
    terminal_session,
    window_size,
)
from .viewer import Seen, may_accept, size_guard, view_cut
from .workdir import Workdir

MAX_DOCUMENT_WARNINGS = 100
FACTS_COLUMNS = 80
"""The width a dry-run's facts are printed at (there is no terminal to ask)."""


# --- what a round hands over ---------------------------------------------------------------


@dataclass(frozen=True)
class Planned:
    """One plan round: the draft planned, ticketctl's answer, the screen state and the files."""

    draft: Draft
    request: tc.CreateRequest
    answer: tc.CreatePlan
    screen: ScreenState
    workdir: Workdir
    duplicates: tuple[dict[str, str], ...]
    existing: tc.Ticket | None
    generation: int
    dedupe_key: str
    others: tuple[links.Other | None, ...] = ()
    """The other ticket of each of the draft's links as this round read it (provider text)."""

    @property
    def plan(self) -> tc.Plan | None:
        return self.answer.plan


@dataclass(frozen=True)
class Approved:
    """The human said yes to a ``ready`` screen that showed everything and has not changed size.

    The hand-off to the write (issue #37): ``plan_sha256`` is the hash the answer was given for
    (``--expect-plan``), ``request`` and ``workdir`` are what the plan call used (the write calls
    ``workdir.verify()`` and sends the same arguments with ``--yes``), ``draft`` is the draft as
    planned (overrides applied and saved), ``again`` and ``dedupe_key`` the generation's key.
    """

    planned: Planned
    plan_sha256: str
    actor: str
    again: bool
    pre_create_override: bool = False  # the human overrode an escalation of a pre-create hook


@dataclass(frozen=True)
class AcceptChosen:
    """The human typed ``accept`` on an ``already_created`` screen (issue #38 records it)."""

    planned: Planned
    actor: str
    again: bool


@dataclass(frozen=True)
class Cancelled:
    """Any other answer (or none): exit 20 ``declined``, or 22 for a blocked screen."""

    planned: Planned


Decision = Approved | AcceptChosen | Cancelled


# --- display helpers -----------------------------------------------------------------------


def _field_display(value: Any) -> str:
    """A stored field value as the gutter item shows it (text, a number or the items of a list)."""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)  # pyright: ignore[reportUnknownVariableType]
    return str(value)


def _suggestions(draft: Draft) -> list[tuple[str, str]]:
    """The suggestions of ``fixed_field_changed`` warnings the draft has not adopted yet."""
    out: list[tuple[str, str]] = []
    fixed = draft.seed.ticket_labels or ()
    for w in draft.warnings:
        if w.code != "fixed_field_changed":
            continue
        if w.field in ("type", "parent"):
            current = draft.type if w.field == "type" else draft.parent
            if current == w.value:
                continue  # adopted with `create --type` or `--parent`
            stored: object = w.value
        else:
            labels: list[str] | None = None if w.value is None else w.value.split(", ")
            if tuple(labels or ()) == draft.ticket_labels and w.value is not None:
                continue
            stored = labels
        out.append((w.field, suggested_value(w.field, stored, fixed)))
    return out


def _assignee_row(assignee: str | None) -> str:
    if assignee in (None, "none"):
        return "none"
    return "me" if assignee == "me" else "account id (see above)"


def _warning_counts(planned: Planned) -> tuple[tuple[str, int], ...]:
    counts = dict(planned.screen.warning_counts)
    draft = planned.draft
    if draft.assignee not in (None, "me", "none"):
        counts["assignee_account"] = counts.get("assignee_account", 0) + 1
    if planned.duplicates:
        counts["duplicate_candidates"] = len(planned.duplicates)
    return tuple(counts.items())


def fact_values(planned: Planned) -> FactValues:
    """The facts block of the screen (``site``, ``project``, ... ``plan``, ``title``)."""
    draft, screen, plan = planned.draft, planned.screen, planned.plan
    sprint_id = int(draft.sprint.id) if draft.sprint.id and draft.sprint.id.isdigit() else None
    earlier = screen.earlier_attempts
    return FactValues(
        site=draft.site,
        project=draft.project,
        repo=draft.repo or "none",
        type=draft.type or "",
        parent=draft.parent,
        assignee=_assignee_row(draft.assignee),
        labels=len(draft.ticket_labels),
        fields=len(draft.fields),
        sprint_id=sprint_id,
        sprint_board=draft.sprint.board if sprint_id is not None else None,
        origin=draft.origin,
        overridden=draft.overrides,
        warnings=_warning_counts(planned),
        plan=plan.plan_sha256 if plan is not None else "none",
        title=draft.title or "",
        earlier_attempts=earlier.fact if earlier is not None else None,
        links=len(draft.links),
    )


def screen_items(planned: Planned) -> list[Item]:
    """The gutter zone: every model- or provider-written text, in the interface's order."""
    draft, screen, plan = planned.draft, planned.screen, planned.plan
    existing = planned.existing
    existing_text = None
    if existing is not None:
        existing_text = f"{existing.type or ''}: {existing.title or ''}"
    return build_items(
        title=draft.title or "",
        body=plan.description
        if plan is not None and plan.description is not None
        else draft.body_md or "",
        notes=draft.notes,
        fields=[(name, _field_display(value)) for name, value in draft.fields.items()],
        labels=draft.ticket_labels,
        assignee=draft.assignee,
        links=links.item_texts(draft.links, planned.others),
        suggestions=_suggestions(draft),
        sprint_name=draft.sprint.name,
        existing_ticket=existing_text,
        reason=screen.provider_text or None,
        hint=screen.hint,
        duplicates=[w["message"] for w in planned.duplicates],
    )


# --- the result document --------------------------------------------------------------------


def _warning_list(planned: Planned) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    plan = planned.plan
    if plan is not None:
        out += [{"code": c} for c in plan.warnings]
    out += [
        {"code": w.code, "message": f"the artifact changed the fixed field {w.field}"}
        for w in planned.draft.warnings
    ]
    out += [
        {"code": w.code, **({"message": w.message} if w.message is not None else {})}
        for w in planned.screen.warnings
    ]
    if planned.draft.assignee not in (None, "me", "none"):
        out.append({"code": "assignee_account"})
    out += list(planned.duplicates)
    return out[:MAX_DOCUMENT_WARNINGS]


def _sprint_doc(sprint: drafts.Sprint) -> dict[str, Any] | None:
    if sprint.selector is None:
        return None
    return {
        "selector": sprint.selector,
        "id": sprint.id,
        "name": sprint.name,
        "board": sprint.board,
        "step": sprint.step,
    }


def document(
    planned: Planned,
    *,
    dry_run: bool,
    link_plans: Mapping[int, tuple[str, str | None]] | None = None,
) -> dict[str, Any]:
    """The ``schemas/cli/create.json`` document of a round (ticket and attempt are null).

    ``link_plans`` are the plans a link step made (number -> hash and phrase): before the ticket
    exists a link has neither."""
    draft, screen, plan = planned.draft, planned.screen, planned.plan
    shown = drafts.draft_json(draft)
    blocked: dict[str, Any] | None = None
    if screen.blocked is not None:
        blocked = {"reason": screen.reason_code}
        if screen.blocked.required_fields:
            blocked["required_fields"] = [dict(f) for f in screen.blocked.required_fields]
    existing = planned.existing
    plan_links: dict[str, Any] = {}
    if draft.links:
        plan_links["links"] = links.plan_links(draft.links, planned.others, dict(link_plans or {}))
    return {
        "draft": {
            **{k: shown[k] for k in ("draft_id", "status", "origin", "site", "project", "type")},
            "created_key": draft.created_key,
            "created_url": draft.created_url,
            "attempts": shown["attempts"],
        },
        "ticket": None,
        "sprint_step": draft.sprint.step,
        "link_step": links.aggregate(draft.links),
        "links": shown["links"],
        "sprint": _sprint_doc(draft.sprint),
        "attempt": None,
        "dry_run": dry_run,
        "plan": {
            "state": screen.state,
            "plan_sha256": plan.plan_sha256 if plan is not None else None,
            "site": draft.site,
            "project": draft.project,
            "repo": draft.repo,
            "type": draft.type,
            "title": draft.title,
            "parent": draft.parent,
            "assignee": draft.assignee,
            "ticket_labels": list(draft.ticket_labels),
            "field_names": list(draft.fields),
            "sprint": _sprint_doc(draft.sprint),
            "overridden": list(draft.overrides),
            "origin": draft.origin,
            "generation": planned.generation,
            "dedupe_key": planned.dedupe_key,
            "existing_key": screen.existing_key,
            "existing_ticket": (
                None
                if existing is None
                else {"type": existing.type or "", "title": existing.title or ""}
            ),
            "blocked": blocked,
            **plan_links,
        },
        "warnings": _warning_list(planned),
    }


def facts_text(planned: Planned) -> str:
    """What a dry-run prints: the state, the facts, the reason of a blocked screen."""
    lines = [f"state: {planned.screen.state}"]
    lines += build_facts(fact_values(planned), FACTS_COLUMNS)
    if planned.screen.provider_text:
        # one line: line breaks in provider text must not forge a `state:` or `plan:` line
        lines.append(f"reason: {' '.join(planned.screen.provider_text.split())}")
    if planned.screen.hint:
        lines.append(f"hint: {planned.screen.hint}")
    lines += [f"duplicate: {w['message']}" for w in planned.duplicates]
    return "\n".join(lines) + "\n"


# --- the round ------------------------------------------------------------------------------


def _state_error(exc: StateError, draft_id: str) -> CliError:
    """A state or transition failure as the error the CLI prints."""
    reason = getattr(exc, "reason", None)
    return CliError(exc.code, exc.message, reason=reason, draft_id=draft_id)


class Review:
    """One ``create`` call after the gate: the rounds and, with a terminal, the loop."""

    def __init__(
        self,
        ctx: Context,
        args: argparse.Namespace,
        *,
        store: Store,
        entered: gate.Entered,
        flags: overrides.Flags,
        actor: str,
        config: Config,
    ) -> None:
        self.ctx = ctx
        self.again: bool = args.again
        self.flags = flags
        self.dry_run: bool = args.dry_run
        self.store = store
        self.entered = entered
        self.actor = actor
        self.config = config
        self.tmp_root = store.paths.subdir("tmp")
        env = tc.build_env(ctx.env, config.credential_env)
        self.client = tc.Client(env, config=config.ticketctl_config)
        self.make_client = prefetch.client_factory(env, config=config.ticketctl_config)
        applied = overrides.apply(
            entered.row, flags, artifact_bytes=config.artifact_bytes, again=self.again
        )
        try:
            check_freeze(
                entered.row,
                site=applied.draft.site,
                project=applied.draft.project,
                again=self.again,
                sprint_changed="sprint" in applied.edits,
            )
        except transitions.Refused as exc:
            raise _state_error(exc, entered.row.draft_id) from None
        self.draft = applied.draft
        self.edits = dict(applied.edits)
        self.link_plan: tuple[drafts.Link, ...] | None = applied.links
        """The links the call's ``--link`` plans with (``None``: not given); under ``--again``
        T10 or T21 sets them, never T9."""
        self.others: tuple[links.Other | None, ...] = ()
        if self.draft.links:
            # Before the screen, also with --dry-run: nothing is written when ticketctl is too
            # old for `link add`. A draft without a link never makes the check.
            too_old = siblings.link_minimum_error(siblings.child_env(ctx.env))
            if too_old is not None:
                raise too_old
        self.saved = False
        self.workdir: Workdir | None = None
        self.tty: Tty | None = None  # set by the handler: the second question of a write needs it
        self.title_searched: str | None = None
        self.duplicates: tuple[dict[str, str], ...] = ()
        self.seen = Seen()
        self.sprint: sprint.Resolved | None = None  # the sprint ``--sprint`` resolved to

    # -- one round (steps 3 and 4)

    def plan(self) -> Planned:
        """Make a fresh work directory, run the dry-run and derive the screen state."""
        if self.workdir is not None:
            self.workdir.delete()  # the previous round's directory goes first
            self.workdir = None
        draft = self._with_links(self._with_sprint(self.draft))
        with deferred_signals():  # no signal between the new directory and its owner
            workdir = Workdir.create(self.tmp_root, draft)
            self.workdir = workdir
        inputs = screen_state.dedupe_inputs(draft, again=self.again)
        request = tc.CreateRequest(
            site=draft.site,
            project=draft.project,
            actor=self.actor,
            type=draft.type,
            title_file=workdir.title_file,
            body_file=workdir.body_file,
            parent=draft.parent,
            assign=draft.assignee,
            labels=draft.ticket_labels,
            set_files=workdir.field_files,
            dedupe_key=inputs.key,
        )
        answer, screen = plan_and_screen(self.client, request, draft, again=self.again)
        self.others = ()
        if draft.links and screen.state != "blocked":
            # Every round reads each other ticket (a read; provider text, shown above the line).
            # A missing one is the blocked state `link_not_found`; any other failure is exit 12
            # before the screen, because the screen cannot show what would be written.
            self.others = links.read_others(self.client, draft.links, site=draft.site)
            if any(o is None for o in self.others):
                answer = tc.CreatePlan("blocked", blocked=links.not_found_blocked())
                screen = screen_state.derive_screen(answer, draft, generation=inputs.generation)
        return Planned(
            draft=draft,
            request=request,
            answer=answer,
            screen=screen,
            workdir=workdir,
            duplicates=self._duplicates(draft),
            existing=self._existing(screen, draft),
            generation=inputs.generation,
            dedupe_key=inputs.key,
            others=self.others,
        )

    def _with_links(self, draft: Draft) -> Draft:
        """The draft as this call plans it: under ``--again`` the links are the call's (or the
        stored ones) with every step ``none``; the new generation never inherits a ``done``."""
        if not self.again:
            return draft
        chosen = self.link_plan if self.link_plan is not None else self.entered.row.links
        return replace(draft, links=links.reset(chosen))

    def call_sprint(self) -> drafts.Sprint | None:
        """The sprint this call's flags ask for, or ``None`` (``--again`` plans with this one, T10
        resets the sprint to its selector). A selector equal to the stored one is no override, so
        the edits cannot tell: the flags can.
        """
        given, board = self.flags.sprint, self.flags.board
        if given is None and board is None:
            return None
        stored = self.entered.row.sprint
        return drafts.Sprint(
            selector=given if given is not None else stored.selector,
            board=board if board is not None else stored.board,
        )

    def _with_sprint(self, draft: Draft) -> Draft:
        """The draft as this call plans it: the sprint of the call, resolved (Create order, 2).

        Under ``--again`` T10 resets the sprint to the call's own selector, so the old
        generation's sprint never carries over. The id and name are shown, never saved (the sprint
        step records them).
        """
        if self.again:
            draft = replace(draft, sprint=self.call_sprint() or drafts.Sprint())
        wanted = draft.sprint
        if wanted.selector is None:
            self.sprint = None
            return draft
        if self.sprint is None or (self.sprint.selector, self.sprint.board) != (
            wanted.selector,
            wanted.board,
        ):
            self.sprint = sprint.resolve(
                self.client,
                selector=wanted.selector,
                board=wanted.board,
                site=draft.site,
                project=draft.project,
            )
        return replace(draft, sprint=replace(wanted, id=str(self.sprint.id), name=self.sprint.name))

    def _duplicates(self, draft: Draft) -> tuple[dict[str, str], ...]:
        """The near-duplicate search: the first round, and again only when the title changed."""
        if self.title_searched == draft.title:
            return self.duplicates
        self.title_searched = draft.title
        self.duplicates = prefetch.duplicate_warnings(
            self.make_client,
            site=draft.site,
            project=draft.project,
            title=draft.title or "",
            limit=self.config.duplicates_limit,
            enabled=self.config.duplicates_enabled,
            tmp_dir=self.tmp_root,
        )
        return self.duplicates

    def _existing(self, screen: ScreenState, draft: Draft) -> tc.Ticket | None:
        try:
            return existing_ticket(self.client, screen, site=draft.site)
        except CliError:
            return None  # a screen without the existing ticket's lines; accept reads it again

    # -- the dry-run

    def dry(self) -> Outcome:
        planned = self.plan()
        doc = document(planned, dry_run=True)
        text = facts_text(planned)
        if planned.screen.state == "blocked":
            assert planned.screen.blocked is not None
            err = planned.screen.blocked.as_error()
            raise CliError(
                err.code,
                err.message,
                reason=err.reason,
                details=err.details,
                draft_id=self.draft.draft_id,
                result=doc,
                text=text,
            )
        return Outcome(result=doc, text=text)

    # -- saving (T9)

    def _apply_edits(self, edits: Mapping[str, object]) -> None:
        """Transition T9 under the lease: the saved row becomes the draft this call plans with."""
        row = self.entered.row
        try:
            applied = transitions.apply(
                self.store.conn,
                row.draft_id,
                "T9",
                check_lease=self.entered.check_lease,
                expect_status=row.status,
                expect_generation=row.generation,
                edits=edits,
                again=self.again,
            )
        except StateError as exc:
            raise _state_error(exc, row.draft_id) from None
        assert applied.draft is not None
        self.draft = applied.draft
        if self.again and self.link_plan is not None:
            # T9 left the stored links alone (T10 or T21 sets them); this call plans the new
            # generation with the links it gave, listed as overridden.
            names = tuple(dict.fromkeys((*self.draft.overrides, "links")))
            self.draft = replace(self.draft, overrides=names)
        sprint = edits.get("sprint")
        if isinstance(sprint, drafts.Sprint) and self.draft.sprint.step != "none":
            # `--again` only: T9 left the stored sprint of the old generation alone (T10 resets
            # it); this call still plans the new generation with the selector it gave, as the
            # dry-run does.
            names = tuple(dict.fromkeys((*self.draft.overrides, "sprint")))
            self.draft = replace(self.draft, sprint=sprint, overrides=names)

    def save_overrides(self) -> None:
        """Save the overrides this call gave, once, when the prompt is reached (a decline too)."""
        if self.saved:
            return
        self.saved = True
        if self.edits:
            self._apply_edits(self.edits)

    # -- the loop

    def interactive(self, tty: Tty) -> Decision:
        with terminal_session(tty):
            while True:
                planned = self.plan()
                self.save_overrides()
                outcome = self._ask(tty, planned)
                if outcome is not None:
                    return outcome
                # `e` ended with a saved edit: plan again with the new text

    def _offered(
        self, planned: Planned, drawn_cut: int, accepted: bool, refused: bool
    ) -> tuple[str, ...]:
        if refused:
            return ("e",)
        screen = planned.screen
        offered = screen.offered(drawn_cut)
        if screen.state == "ready" and drawn_cut and accepted:
            return ("y", "yes", "v", "e")  # every cut item was shown: y is offered again
        if screen.state == "already_created" and screen.links and drawn_cut and accepted:
            return ("accept", "v", "e")  # accept writes the links: it follows the same rule
        return offered

    def _ask(self, tty: Tty, planned: Planned) -> Decision | None:
        """Draw, read one answer; ``None`` means an edit was saved and the plan must be redone."""
        screen = planned.screen
        items = screen_items(planned)
        drawn_size: tuple[int, int] | None = None
        while True:
            size = window_size(tty)
            size_guard(drawn_size, size, self.seen)  # a change since the last draw clears seen
            rows, cols = size
            facts = build_facts(fact_values(planned), cols)
            drawn = render_screen(
                tty, items, facts, lambda k: prompt_line(screen, k), rows=rows, cols=cols
            )
            drawn_size = size
            accepted = not drawn.refused and may_accept(drawn.layout, self.seen)
            question = drawn.prompt
            if (screen.state == "ready" or screen.links) and drawn.cut and accepted:
                question = prompt_line(screen, 0) + " "
            answer = read_answer(tty, question)
            if not size_guard(drawn_size, window_size(tty), self.seen):
                continue  # the size changed while the human typed: drop the answer, draw again
            offered = self._offered(planned, drawn.cut, accepted, drawn.refused)
            if answer is None or answer not in (*offered,):
                return Cancelled(planned)
            if answer == "v":
                view_cut(tty, drawn.layout, self.seen, rows=rows, cols=cols)
                continue
            if answer == "e":
                self.seen.clear()
                if self._edit(tty):
                    return None
                continue
            if answer == "accept":
                return AcceptChosen(planned, self.actor, self.again)
            assert answer in ("y", "yes")
            assert planned.plan is not None
            return Approved(planned, planned.plan.plan_sha256, self.actor, self.again)

    # -- e (the editor)

    def _edit(self, tty: Tty) -> bool:
        """Run the editor; True when the draft changed (the loop plans again)."""
        draft = self.draft
        done = edit_text(
            self.config,
            tty=tty,
            tmp_root=self.tmp_root,
            title=draft.title or "",
            body=draft.body_md or "",
            env=self.ctx.env,
        )
        if isinstance(done, EditorAbort):
            self._note(tty, f"edit abandoned: {done.message}")
            return False
        assert isinstance(done, Edited)
        changes: dict[str, object] = {}
        if done.title != draft.title:
            changes["title"] = done.title
        if done.body != draft.body_md:
            changes["body_md"] = done.body
        if not changes:
            self._note(tty, "nothing changed")
            return False
        self._apply_edits(changes)
        return True

    @staticmethod
    def _note(tty: Tty, message: str) -> None:
        """One line the human reads before the screen is drawn again."""
        read_answer(tty, f"\n{sanitize(message)}\nPress Enter to go back: ")

    # -- every exit

    def delete_workdir(self) -> None:
        """Delete the work directory of the last round (a part of the finish step)."""
        if self.workdir is not None:
            self.workdir.delete()
            self.workdir = None


# --- the handler ----------------------------------------------------------------------------


def _actor(ctx: Context, config: Config) -> str:
    """``human:<user>`` for every call to ticketctl; a ``human:`` actor the caller gave is kept."""
    if ctx.actor_arg is not None and ctx.actor_arg.startswith("human:"):
        return ctx.actor_arg
    return f"human:{normalize_actor_name(config.me_name)}"


def _declined(decision: Cancelled, draft_id: str) -> CliError:
    planned = decision.planned
    doc = document(planned, dry_run=False)
    if planned.screen.state == "blocked":
        assert planned.screen.blocked is not None
        err = planned.screen.blocked.as_error()
        return CliError(
            err.code,
            err.message,
            reason=err.reason,
            details=err.details,
            draft_id=draft_id,
            result=doc,
        )
    return CliError(
        "refused", "declined: nothing was created", reason="declined", draft_id=draft_id, result=doc
    )


@dataclass
class _Resources:
    """What a call opened, for the finish step to close (any of it may be missing)."""

    tty: Tty | None = None
    store: Store | None = None
    logger: log.LogWriter | None = None
    entered: gate.Entered | None = None
    runner: hooks.HookRunner | None = None
    review: Review | None = None

    def delete_workdir(self) -> None:
        if self.review is not None:
            self.review.delete_workdir()

    def release_lease(self) -> None:
        if self.entered is not None and self.store is not None:
            try:
                self.entered.release(self.store.conn)
            except StateError:
                pass  # an unreleased lease expires; the call's own result is what the caller needs

    def hold(self) -> Any:
        """Renew the lease while ``post-create`` runs (a slow hook must not outlast it)."""
        lease = self.entered.lease if self.entered is not None else None
        return lease.renewing() if lease is not None else nullcontext()

    def wait_hooks(self, cancel: bool) -> None:
        """Wait for the async hooks and log them; ``cancel`` (a signal or an internal error) kills
        them instead, as leaving the runner by an exception does."""
        if self.runner is not None:
            self.runner.__exit__(SignalExit if cancel else None, None, None)

    def close_terminal(self) -> None:
        if self.tty is not None:
            self.tty.close()

    def close_store(self) -> None:
        if self.store is not None:
            self.store.close()


# --- the write (Create order, step 6; issue #37) --------------------------------------------

OVERRIDE_PROMPT = "A hook asked for review. Override and create? [y/N]"
MAX_WRITES = 2
"""One call writes at most twice: the plan's confirmation, and one override of an escalation."""
_FAILED_CODES = {  # the fixed ``code`` of the audit outcome record of a definite failure
    "vetoed": "vetoed",
    "lower_failed": "lower_failed",
    "escalated": "escalated",
    "already_exists": "already_exists",
    "ambiguous": "ambiguous",
    "blocked": "blocked",
    "internal": "internal",
    "tool_missing": "tool_missing",
}


class _Escalated(Exception):
    """A ticketctl hook asked for review of a write that wrote nothing (the second question)."""

    def __init__(self, error: CliError, escalation: tc.Escalation) -> None:
        super().__init__(error.message)
        self.error = error
        self.escalation = escalation


def _log_state(call: CreateCall, draft_id: str, before: str | None, after: str, why: str) -> None:
    if call.logger is None:
        return
    try:
        call.logger.try_append(
            "draft_state",
            level="info",
            draft_id=draft_id,
            reason=why,
            to=after,
            **{"from": before},
        )
    except RecordInvalid:
        pass


def _log_lower_call(
    call: CreateCall, draft_id: str, written: tc.CreateWrite, started: float
) -> None:
    if call.logger is None:
        return
    try:
        call.logger.try_append(
            "lower_call",
            level="info",
            tool="ticketctl",
            call="create",
            exit_code=written.exit_code,
            duration_ms=int((time.monotonic() - started) * 1000),
            draft_id=draft_id,
        )
    except RecordInvalid:
        pass


def _result_doc(
    review: Review,
    planned: Planned,
    *,
    attempt_n: int | None = None,
    ticket: Mapping[str, Any] | None = None,
    call_plans: Mapping[int, tuple[str, str | None]] | None = None,
) -> dict[str, Any] | None:
    """The result document of a write that got as far as T10 (the stored row, as it is now)."""
    try:
        row = drafts.get_draft(review.store.conn, planned.draft.draft_id)
        if row is None:
            return None
        doc = document(replace(planned, draft=row), dry_run=False, link_plans=call_plans)
        if attempt_n is not None:
            shown = drafts.draft_json(row)["attempts"]
            doc["attempt"] = next((a for a in shown if a["n"] == attempt_n), None)
        doc["ticket"] = None if ticket is None else dict(ticket)
        return doc
    except Exception:  # noqa: BLE001 - the document is a convenience; the exit does not depend on it
        return None


def _with(err: CliError, review: Review, doc: dict[str, Any] | None) -> CliError:
    err.draft_id = review.entered.row.draft_id
    if doc is not None:
        err.result = doc
    return err


def _decision_ids(call: CreateCall, escalation: tc.Escalation | None) -> tuple[str, ...] | None:
    """The audit ids of an override record: the call's own and the escalation's (None: none)."""
    if escalation is None:
        return None
    merged = dict.fromkeys((*call.decision_ids, *escalation.decision_ids))
    return tuple(merged)[:MAX_DECISION_IDS]


def _plan_inputs(
    row: Draft, planned: Planned, approved: Approved, override: bool
) -> dict[str, Any]:
    body = row.body_md or ""
    return {
        "draft_id": row.draft_id,
        "dedupe_key": planned.dedupe_key,
        "plan_sha256": approved.plan_sha256,
        "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "origin": row.origin,
        "overrides": list(row.overrides),
        "override_count": len(row.overrides),
        "override_escalation": "ticketctl" if override else None,
        **({"pre_create_override": True} if approved.pre_create_override else {}),
    }


def _check_plan_still_holds(row: Draft, planned: Planned, again: bool, approved: Approved) -> None:
    """The stored draft is the one that was planned (the files were made from it): else exit 1
    before anything is written."""
    stored, wanted = row, planned.draft
    if (
        row.generation + (1 if again else 0) != planned.generation
        or (stored.site, stored.project) != (wanted.site, wanted.project)
        or (stored.title, stored.body_md, stored.type)
        != (wanted.title, wanted.body_md, wanted.type)
        or (stored.parent, stored.assignee) != (wanted.parent, wanted.assignee)
        or (stored.ticket_labels, stored.fields) != (wanted.ticket_labels, wanted.fields)
        or (not again and stored.links != wanted.links)
    ):
        raise CliError("internal", "the draft changed after the plan was made; nothing was sent")
    links.check_stored(wanted.links)
    if row.status not in ("ready", "unknown", "created", "sprint_failed", "links_failed"):
        raise CliError("internal", "the draft cannot be written in its status; nothing was sent")
    if not approved.plan_sha256:
        raise CliError("internal", "there is no plan hash to write against")


def _write_once(
    call: CreateCall,
    review: Review,
    approved: Approved,
    escalation: tc.Escalation | None,
    *,
    first: bool,
) -> Outcome:
    """One ``create --yes`` call with its attempt: steps 6 of the Create order, T10 to T14."""
    planned = approved.planned
    entered = review.entered
    lease = entered.lease
    if lease is None:
        raise CliError("internal", "the write holds no lease")
    conn = review.store.conn
    draft_id = entered.row.draft_id
    row = drafts.get_draft(conn, draft_id)
    if row is None:
        raise CliError("draft_not_found", "the draft is gone", draft_id=draft_id)
    again = approved.again and first  # a second attempt of this call keeps the new generation
    _check_plan_still_holds(row, planned, again, approved)
    planned.workdir.verify()  # input_changed: nothing sent, no record written
    try:
        record = call.open_write(
            "create",
            f"{row.site}/{row.project}",
            _plan_inputs(row, planned, approved, escalation is not None),
            decision_ids=_decision_ids(call, escalation),
        )
    except audit.AuditWriteError:
        raise CliError(
            "internal", "the audit record could not be written; nothing was sent"
        ) from None
    except RecordInvalid:
        raise CliError("internal", "the audit record was refused; nothing was sent") from None
    # From here signals are deferred. Until the call starts, a refusal wrote nothing: end_write.
    selector = review.call_sprint()
    try:
        lease.check_fresh()
        applied = transitions.apply(
            conn,
            draft_id,
            "T25" if row.status == "links_failed" else "T10",
            check_lease=entered.check_lease,
            expect_status=row.status,
            expect_generation=row.generation,
            plan_sha256=approved.plan_sha256,
            again=again,
            sprint_selector=selector.selector if again and selector is not None else None,
            attempt_id=record.attempt_id,
            links=review.link_plan if again else None,
        )
    except Exception as exc:  # noqa: BLE001 - nothing was written: signals work again
        err = _state_error(exc, draft_id) if isinstance(exc, StateError) else internal_error(exc)
        call.end_write(record)
        raise err from None
    assert applied.attempt is not None and applied.draft is not None
    attempt = applied.attempt
    _log_state(call, draft_id, row.status, "unknown", "create_started")
    facts_of = lambda outcome, key=None: AttemptFacts(  # noqa: E731
        outcome=outcome,
        n=attempt.n,
        plan_sha256=approved.plan_sha256,
        dedupe_key=planned.dedupe_key,
        key=key,
    )
    call.mark_sent(record)  # the write may have landed from here on
    started = time.monotonic()
    try:
        with lease.renewing():  # the call may outlast the lease's time to live
            written = review.client.create_write(
                planned.request,
                expect_plan=approved.plan_sha256,
                decision_ids=escalation.decision_ids if escalation is not None else (),
                override_escalation=escalation is not None,
            )
    except CliError as exc:  # the request failed its grammar: nothing was sent
        call.answer(record, "failed", code="internal")
        call.attempt_made(facts_of("failed"))
        _resolve_failed(call, review, attempt.n, "internal", None)
        call.end_write(record)
        raise _with(exc, review, _result_doc(review, planned, attempt_n=attempt.n)) from None
    _log_lower_call(call, draft_id, written, started)
    if written.outcome in ("created", "reused"):
        return _landed(call, review, approved, record, attempt.n, written, facts_of)
    if written.outcome == "unknown":
        _unknown(call, review, approved, record, attempt.n, written, facts_of)
    return _definite_failure(call, review, approved, record, attempt.n, written, facts_of)


def _resolve_failed(
    call: CreateCall, review: Review, n: int, kind: str, ticketctl_attempt_id: str | None
) -> None:
    """T12 (``already_exists``) or T13: the attempt is ``failed`` and the status falls back.

    A transition that cannot be applied (a lost lease) leaves the attempt ``unknown``, which is
    the safe side: the answer is still reported as the definite failure it was.
    """
    entered = review.entered
    draft_id = entered.row.draft_id
    try:
        applied = transitions.apply(
            review.store.conn,
            draft_id,
            "T12" if kind == "already_exists" else "T13",
            check_lease=entered.check_lease,
            attempt_n=n,
            ticketctl_attempt_id=ticketctl_attempt_id,
        )
    except (StateError, ValueError, TypeError, sqlite3.Error, OSError):
        call.note("attempt_not_resolved")  # a busy or full database is the same safe side
        return
    if applied.draft is not None:
        _log_state(call, draft_id, "unknown", applied.draft.status, "create_failed")


def _definite_failure(
    call: CreateCall,
    review: Review,
    approved: Approved,
    record: OpenRecord,
    n: int,
    written: tc.CreateWrite,
    facts_of: Callable[..., AttemptFacts],
) -> NoReturn:
    """A definite answer (the call wrote nothing): T12 or T13, ``end_write``, the mapped error."""
    err = written.error or CliError("lower_failed", "ticketctl did not create the ticket")
    code = _FAILED_CODES.get(written.kind, "lower_failed")
    call.answer(record, "failed", ticketctl_attempt_id=written.ticketctl_attempt_id, code=code)
    call.attempt_made(facts_of("failed"))
    _resolve_failed(call, review, n, written.kind, written.ticketctl_attempt_id)
    doc = _result_doc(review, approved.planned, attempt_n=n)
    call.end_write(record)  # a signal remembered meanwhile is raised here: nothing was written
    err = _with(err, review, doc)
    if written.kind == "escalated" and written.escalation is not None:
        raise _Escalated(err, written.escalation)
    raise err


def _unknown(
    call: CreateCall,
    review: Review,
    approved: Approved,
    record: OpenRecord,
    n: int,
    written: tc.CreateWrite,
    facts_of: Callable[..., AttemptFacts],
) -> NoReturn:
    """The answer is not known (T14): the attempt stays ``unknown`` and nothing is retried."""
    call.answer(record, "unknown", ticketctl_attempt_id=written.ticketctl_attempt_id)
    call.attempt_made(facts_of("unknown"))
    doc = _result_doc(review, approved.planned, attempt_n=n)
    details: dict[str, Any] = {}
    if written.error is not None and written.error.code == "outcome_unknown":
        details.update(written.error.details)
    if doc is not None and doc["attempt"] is not None:
        details["attempt"] = doc["attempt"]
    raise _with(
        CliError(
            "outcome_unknown",
            "ticketctl could not tell whether the create landed; run create again (same key)",
            details=details,
        ),
        review,
        doc,
    )


def _landed(
    call: CreateCall,
    review: Review,
    approved: Approved,
    record: OpenRecord,
    n: int,
    written: tc.CreateWrite,
    facts_of: Callable[..., AttemptFacts],
) -> Outcome:
    """Exit 0 (T11): the ticket exists. The audit answer and the key come first, so a refused
    transaction still reports the ticket."""
    entered = review.entered
    draft_id = entered.row.draft_id
    key, url = written.key, written.url
    assert key is not None and url is not None
    reused = written.kind == "reused"
    call.ticket_key = key
    call.answer(
        record,
        written.kind,
        key=key,
        reused=reused,
        ticketctl_attempt_id=written.ticketctl_attempt_id,
    )
    call.attempt_made(facts_of(written.kind, key))
    try:
        stored = drafts.get_draft(review.store.conn, draft_id)
        applied = transitions.apply(
            review.store.conn,
            draft_id,
            "T20" if stored is not None and stored.links else "T11",
            check_lease=entered.check_lease,
            attempt_n=n,
            outcome=written.kind,
            ticket_key=key,
            ticket_url=url,
            ticketctl_attempt_id=written.ticketctl_attempt_id,
        )
    except (StateError, ValueError, TypeError, sqlite3.Error, OSError) as exc:
        lost = getattr(exc, "reason", None) == "locked"  # a busy database is not a lost lease
        raise _with(
            CliError(
                "unavailable",
                # the key is in the text: --json carries it in details, the human reads this line
                f"the ticket {sanitize(key)} was created but the draft could not be updated",
                reason="locked" if lost else None,
                details={"key": key},
            ),
            review,
            None,
        ) from None
    assert applied.draft is not None
    _log_state(call, draft_id, "unknown", applied.draft.status, "created")
    call.links_total, call.links_done = links.counts(applied.draft.links)
    ticket = {"key": key, "url": url, "reused": reused}
    failed = None
    if applied.draft.sprint.step == "pending":
        failed = sprint_after_create(call, review, key, url)
    if failed is None and applied.draft.links:
        failed = links_after_create(call, review, key, url, applied.draft.status)
    doc = _result_doc(
        review, approved.planned, attempt_n=n, ticket=ticket, call_plans=call.link_plans
    )
    if failed is not None:
        failed.draft_id = draft_id
        if doc is not None:
            failed.result = doc
        raise failed
    lines = [sanitize(key), sanitize(url)]
    if reused:
        lines.append("an existing ticket matched the dedupe key")
    if call.sprint_step == "done":
        lines.append("sprint: done")
    if call.link_step == "done":
        lines.append("links: done")
    return Outcome(
        result=doc if doc is not None else {"ticket": ticket}, text="\n".join(lines) + "\n"
    )


def _sprint_partial(
    key: str,
    why: str,
    extra: Mapping[str, Any] | None = None,
    stage: str = "sprint_add",
    accepted: bool = False,
) -> CliError:
    """Exit 12 ``partial``: the ticket exists and only the sprint step failed (``stage`` is the
    call that failed: ``sprint_dry_run`` or ``sprint_add``). After an ``accept`` nothing was
    created, so the message says the existing ticket was recorded."""
    details: dict[str, Any] = {"key": key, "step": stage}
    # not `hook`: the schema names ticket-create's own hooks there, and this one is ticketctl's
    for name in ("lower_error", "hook_stderr", "candidates"):
        if extra is not None and name in extra:
            details[name] = extra[name]
    subject = (
        f"the existing ticket {sanitize(key)} was recorded"
        if accepted
        else f"the ticket {sanitize(key)} was created"
    )
    return CliError(
        "partial",
        f"{subject} but adding it to the sprint failed ({why}); "
        "run create again to retry the sprint step",
        details=details,
    )


def sprint_after_create(
    call: CreateCall, review: Review, key: str, url: str, accepted: bool = False
) -> CliError | None:
    """The sprint step after a create (and after ``accept``, issue #38): ``None`` when the ticket is
    in the sprint, else the exit 12 ``partial`` error that carries the key.

    A sprint failure never hides the created key and never changes the ticket's exit into a
    signal exit or an internal error: whatever goes wrong here is a ``partial``.
    """
    resolved = review.sprint
    lease = review.entered.lease
    if resolved is None:
        call.sprint_ran, call.sprint_step = True, "failed"
        return _sprint_partial(key, "no sprint was resolved", accepted=accepted)
    session = sprint.Session(
        call=call,
        client=review.client,
        conn=review.store.conn,
        check_lease=review.entered.check_lease,
        lease=lease,
        tty=review.tty,
        actor=review.actor,
        draft_id=review.entered.row.draft_id,
    )
    target = sprint.Target(key, url, review.draft.site, review.draft.project, resolved)
    try:
        ended = sprint.after_create(session, target)
    except Exception:  # noqa: BLE001 - the ticket exists: never lose its key to a sprint bug
        call.sprint_ran, call.sprint_step = True, "failed"
        return _sprint_partial(key, "unexpected error", accepted=accepted)
    if ended.step == "done":
        if ended.recorded:
            return None
        return _sprint_partial(key, "the draft could not be updated", accepted=accepted)
    err = ended.error
    why = (err.reason or err.code) if err is not None else "failed"
    return _sprint_partial(
        key, why, err.details if err is not None else None, ended.stage, accepted=accepted
    )


def _link_partial(
    key: str,
    row_links: tuple[drafts.Link, ...],
    why: str,
    extra: Mapping[str, Any] | None,
    stage: str,
    accepted: bool = False,
) -> CliError:
    """Exit 12 ``partial``: the ticket exists and a link step failed. The message names the links
    done and the links not done (the partial-failure report); ``stage`` is ``link_dry_run`` or
    ``link_add``. The details are the closed keys only (never ``hook``: it is ticketctl's)."""
    details: dict[str, Any] = {"key": key, "step": stage}
    for name in ("lower_error", "hook_stderr", "candidates"):
        if extra is not None and name in extra:
            details[name] = extra[name]
    done = [n for n, link in enumerate(row_links, 1) if link.step == "done"]
    rest = [n for n, link in enumerate(row_links, 1) if link.step != "done"]
    subject = (
        f"the existing ticket {sanitize(key)} was recorded"
        if accepted
        else f"the ticket {sanitize(key)} was created"
    )
    report = (
        f"links done: {', '.join(map(str, done)) or 'none'}; not done: {', '.join(map(str, rest))}"
    )
    return CliError(
        "partial",
        f"{subject} but adding a link failed ({why}); {report}; "
        "run create again to retry the link step",
        details=details,
    )


def links_after_create(
    call: CreateCall, review: Review, key: str, url: str, before: str, accepted: bool = False
) -> CliError | None:
    """The link step after a create and after ``accept`` (and after the sprint step): ``None``
    when every link is done, else the exit 12 ``partial`` error that carries the key.

    A link failure never hides the created key and never turns the ticket's exit into a signal
    exit or an internal error: whatever goes wrong here is a ``partial``.
    """
    draft_id = review.entered.row.draft_id
    session = links.Session(
        call=call,
        client=review.client,
        conn=review.store.conn,
        check_lease=review.entered.check_lease,
        lease=review.entered.lease,
        tty=review.tty,
        actor=review.actor,
        draft_id=draft_id,
        site=review.draft.site,
        project=review.draft.project,
        key=key,
        url=url,
    )

    def now() -> tuple[drafts.Link, ...]:
        row = drafts.get_draft(review.store.conn, draft_id)
        return row.links if row is not None else ()

    try:
        ended = links.after_create(session, review.others, before=before)
    except Exception:  # noqa: BLE001 - the ticket exists: never lose its key to a link bug
        call.link_ran, call.link_step = True, "failed"
        return _link_partial(key, now(), "unexpected error", None, "link_add", accepted)
    if ended.step == "done":
        if ended.recorded:
            return None
        return _link_partial(
            key, now(), "the draft could not be updated", None, "link_add", accepted
        )
    err = ended.error
    why = (err.reason or err.code) if err is not None else "failed"
    return _link_partial(
        key, now(), why, err.details if err is not None else None, ended.stage, accepted
    )


def _override_question(
    review: Review, planned: Planned, escalation: tc.Escalation, *, cut: bool = False
) -> bool:
    """The second question; ``y`` only when the whole reason and the hook names were shown.

    The screen holds the hook names and the reason (a gutter item each) and the facts; the
    prompt line is the closed text. A size change since the draw drops the answer and draws again,
    a refused or cut layout offers no ``y``, and anything but ``y`` or ``yes`` declines. ``cut``
    says the reason was already cut before the screen was made (a hook's long stderr): ``y`` is
    refused then too.
    """
    tty = review.tty
    if tty is None:
        return False
    items = [
        item
        for item in build_items(
            title="", body="", reason=escalation.reason or None, hooks=escalation.hooks
        )
        if item.label in ("reason", "hooks")
    ]
    with terminal_session(tty):
        while True:
            size = window_size(tty)
            rows, cols = size
            facts = build_facts(fact_values(planned), cols)
            drawn = render_screen(
                tty, items, facts, lambda _cut: OVERRIDE_PROMPT, rows=rows, cols=cols
            )
            answer = read_answer(tty, drawn.prompt)
            if window_size(tty) == size:
                break
    return answer in ("y", "yes") and not cut and not drawn.refused and drawn.cut == 0


def _ask_override(review: Review, approved: Approved, asked: _Escalated) -> bool:
    """The second question, with the lease renewed while the human reads and answers it."""
    lease = review.entered.lease
    with lease.renewing() if lease is not None else nullcontext():
        return _override_question(review, approved.planned, asked.escalation)


def write_step(call: CreateCall, review: Review, approved: Approved) -> Outcome:
    """Step 6: the write (issue #37). The step ``run`` takes after the human's yes.

    Per attempt (:func:`_write_once`): the work directory's digests, the audit ``attempted`` record
    (``call.open_write``: signals are deferred from here), the lease's freshness, T10, the call
    (``call.mark_sent``), then T11, T12/T13 or nothing (T14) and the answer for the audit pair.
    A ticketctl hook that asks for review gets one second question; on yes the same call runs
    again once, as a new attempt with the same key, ``--override-escalation=ticketctl`` and the
    decision ids ticketctl returned. A write whose outcome is not known is never repeated.
    """
    escalation: tc.Escalation | None = None
    for round_ in range(MAX_WRITES):
        try:
            return _write_once(call, review, approved, escalation, first=round_ == 0)
        except _Escalated as asked:
            if round_ + 1 == MAX_WRITES or not _ask_override(review, approved, asked):
                raise asked.error from None
            escalation = asked.escalation
    raise CliError("internal", "the write ended without a result")  # pragma: no cover


# --- the pre-create hook (D-39; Create order, step 5a; issue #51) ----------------------------

_WARNING_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_MAX_PRIOR_OUTCOMES = 16
_MAX_PAYLOAD_WARNINGS = 32


def _pre_create_fields(review: Review, approved: Approved) -> dict[str, Any]:
    """The closed field set of a ``pre-create`` payload: draft state, never ticket text."""
    planned = approved.planned
    draft_id = review.entered.row.draft_id
    stored = drafts.get_draft(review.store.conn, draft_id)
    if stored is None:
        raise CliError("draft_not_found", "the draft is gone", draft_id=draft_id)
    draft = planned.draft
    codes = {w["code"] for w in _warning_list(planned) if _WARNING_CODE.fullmatch(w["code"])}
    return {
        "origin": draft.origin,
        "site": draft.site,
        "project": draft.project,
        "type": draft.type,
        "generation": planned.generation,
        "again": approved.again,
        "attempt_count": len(stored.attempts),
        "prior_outcomes": [a.outcome for a in stored.attempts][-_MAX_PRIOR_OUTCOMES:],
        "plan_sha256": approved.plan_sha256,
        "dedupe_key": planned.dedupe_key,
        "overrides": list(draft.overrides),
        "warnings": sorted(codes)[:_MAX_PAYLOAD_WARNINGS],
        "sprint_requested": draft.sprint.selector is not None,
        "actor": approved.actor,
    }


def _pre_create_step(res: _Resources, review: Review, approved: Approved) -> Approved:
    """Step 5a: run the ``pre-create`` hooks once, after the human's yes and before the write.

    Nothing exists to undo: no work-directory check, no ``attempted`` record, no signal deferral
    and no attempt yet. A veto exits 11 and an escalation the human does not override exits 13,
    both with the draft as it was. An escalation asks the second question once and, on yes,
    returns the approval marked ``pre_create_override`` (audited on the call's records). Any other
    error (a payload that fails its field set, a lost draft) ends the call before the write too:
    the hook cannot be skipped.
    """
    runner = res.runner
    if runner is None:  # the runner is made before this step: a missing one must not skip a gate
        raise CliError("internal", "the hook runner is missing; nothing was written")
    if not runner.configured("pre-create"):
        return approved
    draft_id = review.entered.row.draft_id
    lease = review.entered.lease
    try:
        fields = _pre_create_fields(review, approved)
        with lease.renewing() if lease is not None else nullcontext():
            runner.pre("pre-create", draft_id, fields)
    except CliError as err:
        doc = _result_doc(review, approved.planned)
        if err.code != "escalated":
            raise _with(err, review, doc) from None
        reason = str(err.details.get("hook_stderr", "")) if err.details else ""
        escalation = tc.Escalation(hooks=("pre-create",), decision_ids=(), reason=reason)
        with lease.renewing() if lease is not None else nullcontext():
            # a cut reason (the runner marks it) refuses `y` exactly as a cut screen does
            overridden = _override_question(
                review, approved.planned, escalation, cut=CUT_MARKER in reason
            )
        if not overridden:
            raise _with(err, review, doc) from None
    else:
        return approved
    return replace(approved, pre_create_override=True)


def _accept_check_row(row: Draft, planned: Planned, again: bool) -> None:
    """The stored draft is the one the screen was made for: else exit 1, nothing recorded."""
    wanted = planned.draft
    if (
        row.generation + (1 if again else 0) != planned.generation
        or (row.site, row.project) != (wanted.site, wanted.project)
        or row.status
        not in (
            ("ready", "unknown", "created", "sprint_failed", "links_failed")
            if again
            else ("ready", "unknown")
        )
    ):
        raise CliError("internal", "the draft changed after the screen was drawn; nothing recorded")


def _accept_read(review: Review, key: str, site: str) -> tc.Ticket:
    """Read the existing ticket again (the screen's copy is not trusted; a failed screen read
    left it out). A ticket that is gone is a failed read: nothing is recorded."""
    lease = review.entered.lease
    with lease.renewing() if lease is not None else nullcontext():
        ticket = review.client.get(key, site=site, fields=screen_state.EXISTING_FIELDS)
    if ticket is None or ticket.key != key:
        raise CliError(
            "lower_failed",
            "the existing ticket could not be read; nothing was recorded",
            details={"tool": "ticketctl"},
        )
    return ticket


def _accept_refused(call: CreateCall, err: CliError) -> NoReturn:
    """Nothing was written: signals work again and a remembered one is raised instead."""
    call.restore_signals()
    if call.pending_signal is not None:
        raise signal_exit(call.pending_signal)
    raise err


def _accept_audit(call: CreateCall, row: Draft, planned: Planned, key: str) -> None:
    """The one ``accepted`` outcome record (no ``attempted`` record: there was no write call).

    It follows the transaction, so a record never claims an accept that was not applied; a failed
    audit write is a notice in the log and never changes an accept that was applied.
    """
    if call.auditor is None:
        return
    entry = audit.AuditEntry(
        phase="outcome",
        attempt_id=None,
        actor=call.actor,
        decision_ids=call.decision_ids,
        action="create",
        target=f"{row.site}/{row.project}",
        inputs={
            "draft_id": row.draft_id,
            "dedupe_key": planned.dedupe_key,
            "origin": row.origin,
            "overrides": list(row.overrides),
            "override_count": len(row.overrides),
        },
        result={"outcome": "accepted", "key": key},
    )
    try:
        call.auditor.append(entry)
    except (audit.AuditWriteError, RecordInvalid):
        call.note("audit_outcome_failed")


def accept_step(call: CreateCall, review: Review, chosen: AcceptChosen) -> Outcome:
    """Step 6a: ``accept`` (issue #38; T15), taken after the human typed ``accept``.

    A read, never a create: the existing ticket is read again, then one transaction on the lease
    token (T15) records it and resolves every ``unknown`` attempt of the generation as ``reused``
    (under ``--again``, the generation the row had before it, then the new generation as in T10).
    Signals are deferred from the transaction on; a refused transaction raises a remembered one,
    and an applied one is never reported as a signal exit (``CreateCall.final_exit``).
    """
    planned = chosen.planned
    screen = planned.screen
    key = screen.existing_key
    if (
        screen.state != "already_created"
        or key is None
        or len(key) > drafts.TICKET_KEY_MAX
        or re.fullmatch(drafts.TICKET_KEY_RE, key) is None
    ):
        raise CliError("internal", "accept needs the key of an existing ticket; nothing recorded")
    entered = review.entered
    lease = entered.lease
    if lease is None:
        raise CliError("internal", "the accept holds no lease")
    conn = review.store.conn
    draft_id = entered.row.draft_id
    row = drafts.get_draft(conn, draft_id)
    if row is None:
        raise CliError("draft_not_found", "the draft is gone", draft_id=draft_id)
    again = chosen.again
    _accept_check_row(row, planned, again)
    ticket = _accept_read(review, key, row.site)
    selector = review.edits.get("sprint")
    call.defer_signals()  # from here a signal waits until the transaction has been decided
    try:
        lease.check_fresh()
        holds_links = bool(planned.draft.links)
        applied = transitions.apply(
            conn,
            draft_id,
            "T21" if holds_links else "T15",
            check_lease=entered.check_lease,
            expect_status=row.status,
            expect_generation=row.generation,
            ticket_key=ticket.key,
            ticket_url=ticket.url,
            again=again,
            sprint_selector=selector.selector
            if again and isinstance(selector, drafts.Sprint)
            else None,
            **({"links": review.link_plan if again else None} if holds_links else {}),
        )
    except Exception as exc:  # noqa: BLE001 - nothing was written: signals work again
        err = _state_error(exc, draft_id) if isinstance(exc, StateError) else internal_error(exc)
        _accept_refused(call, _with(err, review, None))
    assert applied.draft is not None
    call.accepted = True  # the draft is changed: this call's result is now `reused`, whatever comes
    call.ticket_key = ticket.key
    shown = {"key": ticket.key, "url": ticket.url, "reused": True}
    # From here the accept is applied: a failure of anything below (log, audit, the result's
    # building, the sanitizing) never turns it into exit 1; the plain result is returned instead.
    fallback = Outcome(
        result={"ticket": shown},
        text=f"{ticket.key}\nan existing ticket was recorded; nothing was created\n",
    )
    try:
        _log_state(call, draft_id, row.status, applied.draft.status, "accepted")
        _accept_audit(call, applied.draft, planned, ticket.key)
    except Exception:  # noqa: BLE001 - the accept was applied; the sprint step still runs
        pass
    failed = None
    call.links_total, call.links_done = links.counts(applied.draft.links)
    if applied.draft.sprint.step == "pending":
        # The sprint step (issue #39). It never raises for a failed step (a sprint bug is a
        # `partial` too); a failure here is exit 12 `partial` with the key, never a signal exit
        # (`CreateCall.final_exit`) and never lost to the fallback below.
        failed = sprint_after_create(call, review, ticket.key, ticket.url or "", accepted=True)
    if failed is None and applied.draft.links:
        failed = links_after_create(
            call, review, ticket.key, ticket.url or "", applied.draft.status, accepted=True
        )
    try:
        doc = _result_doc(review, planned, ticket=shown, call_plans=call.link_plans)
    except Exception:  # noqa: BLE001 - the accept was applied
        doc = None
        if failed is None:
            return fallback
    if failed is not None:
        failed.draft_id = draft_id
        if doc is not None:
            failed.result = doc
        raise failed
    try:
        lines = [sanitize(ticket.key)]
        if ticket.url is not None:
            lines.append(sanitize(ticket.url))
        lines.append("an existing ticket was recorded; nothing was created")
        if call.sprint_step == "done":
            lines.append("sprint: done")
        if call.link_step == "done":
            lines.append("links: done")
        return Outcome(result=doc or {"ticket": shown}, text="\n".join(lines) + "\n")
    except Exception:  # noqa: BLE001 - the accept was applied
        return fallback


def _links_only_run(
    ctx: Context,
    args: argparse.Namespace,
    call: CreateCall,
    res: _Resources,
    actor: str,
    config: Config,
    flags: overrides.Flags,
    row: Draft,
) -> Outcome:
    """The link-only run (Link step): only the links of an existing ticket (T23)."""
    assert res.store is not None and res.entered is not None
    links.check_flags(args, row)
    too_old = siblings.link_minimum_error(siblings.child_env(ctx.env))
    if too_old is not None:
        raise too_old
    env = tc.build_env(ctx.env, config.credential_env)
    assert row.created_key is not None and row.created_url is not None
    session = links.Session(
        call=call,
        client=tc.Client(env, config=config.ticketctl_config),
        conn=res.store.conn,
        check_lease=res.entered.check_lease,
        lease=res.entered.lease,
        tty=res.tty,
        actor=actor,
        draft_id=row.draft_id,
        site=row.site,
        project=row.project,
        key=row.created_key,
        url=row.created_url,
    )

    def declined(doc: dict[str, Any]) -> CliError:
        return CliError(
            "refused",
            "declined: no link was added",
            reason="declined",
            draft_id=row.draft_id,
            result=doc,
        )

    return links.only(session, row, given=flags.links, dry_run=args.dry_run, declined=declined)


def _sprint_only_run(
    ctx: Context,
    args: argparse.Namespace,
    call: CreateCall,
    res: _Resources,
    actor: str,
    config: Config,
    flags: overrides.Flags,
) -> Outcome:
    """The sprint-only run (Sprint step): only the sprint of an existing ticket.

    When its step ends ``done`` and a link is ``pending`` or ``failed`` (or the call gave
    ``--link``) the link-only run follows, with its own question."""
    assert res.store is not None and res.entered is not None
    row = res.entered.row
    sprint.check_flags(args, row)
    selector = args.sprint if args.sprint is not None else row.sprint.selector
    if selector is None:
        raise CliError("usage", "--board needs a sprint (--sprint)", reason="invalid_combination")
    board = args.board if args.board is not None else row.sprint.board
    env = tc.build_env(ctx.env, config.credential_env)
    session = sprint.Session(
        call=call,
        client=tc.Client(env, config=config.ticketctl_config),
        conn=res.store.conn,
        check_lease=res.entered.check_lease,
        lease=res.entered.lease,
        tty=res.tty,
        actor=actor,
        draft_id=row.draft_id,
    )

    def declined(doc: dict[str, Any]) -> CliError:
        return CliError(
            "refused",
            "declined: nothing was added to the sprint",
            reason="declined",
            draft_id=row.draft_id,
            result=doc,
        )

    done = sprint.only(
        session, row, selector=selector, board=board, dry_run=args.dry_run, declined=declined
    )
    latest = drafts.get_draft(res.store.conn, row.draft_id) or row
    if flags.links is None and not any(link.step != "done" for link in latest.links):
        return done
    follow = _links_only_run(ctx, args, call, res, actor, config, flags, latest)
    return Outcome(result=follow.result, text=done.text + follow.text)


def _steps(
    ctx: Context,
    args: argparse.Namespace,
    call: CreateCall,
    res: _Resources,
    actor: str,
    flags: overrides.Flags,
) -> Outcome:
    """Create order steps 1 to 8 up to the finish step."""
    if not args.dry_run:
        res.tty = open_tty()  # no terminal: exit 13 needs_human, before anything else
    try:
        res.store = open_store(ctx.env)
    except StateError as exc:
        raise CliError(exc.code, exc.message) from None
    paths = res.store.paths
    res.logger = log.open_log(paths.root)
    call.logger = res.logger
    call.auditor = audit.open_audit(paths.root)
    res.entered = entered = _enter(ctx, res.store, args, res.logger)
    row = entered.row
    call.draft_id, call.site, call.project = row.draft_id, row.site, row.project
    repo_config = ctx.config(row.repo)
    # Before the sprint-only branch: a sprint-only run gets `post-create` through this runner.
    res.runner = hooks.HookRunner(
        repo_config.hooks,
        env=ctx.env,
        credential_env=repo_config.credential_env,
        logger=res.logger,
    )
    if entered.decision.plan in ("sprint_only", "sprint_only_stored"):
        return _sprint_only_run(ctx, args, call, res, actor, repo_config, flags)
    if entered.decision.plan in ("links_only", "links_only_stored"):
        return _links_only_run(ctx, args, call, res, actor, repo_config, flags, row)
    res.review = review = Review(
        ctx, args, store=res.store, entered=entered, flags=flags, actor=actor, config=repo_config
    )
    review.tty = res.tty
    call.site, call.project = review.draft.site, review.draft.project
    if args.dry_run:
        return review.dry()
    assert res.tty is not None
    assert entered.lease is not None
    with entered.lease.renewing():  # the prompt may stay open past the lease's TTL
        decision = review.interactive(res.tty)
    call.site, call.project = review.draft.site, review.draft.project
    if isinstance(decision, Cancelled):
        raise _declined(decision, row.draft_id)
    if isinstance(decision, AcceptChosen):
        return accept_step(call, review, decision)
    decision = _pre_create_step(res, review, decision)
    return write_step(call, review, decision)


def _command_event(call: CreateCall, res: _Resources, code: int, started: float) -> None:
    """The ``command`` log event of this call; a lost one never changes the result."""
    if res.logger is None:
        return
    fields: dict[str, Any] = {
        "command": "create",
        "exit_code": code,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }
    if call.draft_id:
        fields["draft_id"] = call.draft_id
    if call.last_create_attempt is not None:
        fields["plan_sha256"] = call.last_create_attempt.plan_sha256
    try:
        res.logger.try_append("command", level="info" if code == 0 else "warn", **fields)
    except RecordInvalid:
        pass


def run(ctx: Context, args: argparse.Namespace) -> Outcome:
    """The ``create`` handler: Create order steps 1 to 8 (see the module doc).

    Every exit passes ``CreateCall.finish`` once, and the call ends with ``final_exit`` (the
    write's result whenever a write may have landed, else a remembered signal, else the step's
    exit). The result is returned or raised only after the finish step completed.
    """
    started = time.monotonic()
    config = ctx.config()
    actor = _actor(ctx, config)
    flags = overrides.flags_from_args(args)
    call = CreateCall(actor=actor, decision_ids=ctx.decision_ids)
    res = _Resources()
    # First, before the gate: SIGINT, SIGHUP, SIGTERM end the call. The handlers are not put back
    # here: after the finish they only remember, until ``main`` has written the output and the
    # result file and runs the finalizer (a signal in that window never changes the exit code).
    stack = ExitStack()
    stack.enter_context(raise_on_signals())

    def end_deferral() -> None:
        call.forget_deferral()  # no handler is touched: stack.close() puts the originals back
        stack.close()

    ctx.finalizers.append(end_deferral)
    try:
        call.exit = _steps(ctx, args, call, res, actor, flags)
    except SignalExit as sig:
        call.exit = sig
    except KeyboardInterrupt:
        call.exit = SignalExit(130, signal.SIGINT)
    except CliError as err:
        call.exit = err
    except BaseException as exc:  # noqa: BLE001 - every exit passes the finish step
        call.exit = internal_error(exc)
    finally:
        call.defer_signals()  # before anything else: no signal can skip the finish
        call.finish(
            Parts(
                delete_workdir=res.delete_workdir,
                post=res.runner.post if res.runner is not None else None,
                hold=res.hold,
                release_lease=res.release_lease,
                wait_hooks=res.wait_hooks,
                close_terminal=res.close_terminal,
                close_store=res.close_store,
            )
        )
    final = call.final_exit()
    _command_event(call, res, call.final_code(), started)
    if isinstance(final, Outcome):
        return final
    raise final


def _enter(
    ctx: Context, store: Store, args: argparse.Namespace, logger: log.LogWriter
) -> gate.Entered:
    """The gate (Create order, step 1): the draft, the live check, the lease, the Gate table."""
    spawn = gate.AgentSpawn(env=siblings.child_env(ctx.env))
    request = gate.Request(
        "create", again=args.again, sprint=args.sprint is not None, link=args.link is not None
    )
    return gate.enter(
        store,
        args.draft_id,
        request,
        spawn=spawn,
        opener=lambda: open_store(ctx.env),
        take_lease=not args.dry_run,
        on_event=log.lease_callback(logger),
    )


__all__ = [
    "AcceptChosen",
    "Approved",
    "Cancelled",
    "Decision",
    "Planned",
    "Review",
    "document",
    "run",
]
