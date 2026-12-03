"""The screen state of a ``create`` round (docs/interface.md, Screen state).

Data in, data out: the only I/O is the plan call (``plan_round``) and the read of the existing
ticket (``existing_ticket``), both through the client passed in. The dry-run alone decides the
state (``ready``, ``already_created``, ``blocked``); attempt history only adds warnings from the
closed vocabulary of ``schemas/defs.json``. Every text that ticketctl or the draft wrote is
hostile: the outputs carry codes, ids and counts, and the one provider text (``provider_text``,
the reason of a blocked screen) is sanitized and meant for the gutter zone only.

Public API:

    dedupe_inputs(draft, again=False)   the key and its scope (draft id and generation only)
    derive_screen(plan, draft, ...)     the ``ScreenState``
    attempt_warnings(...)               the warnings the history adds
    blocked_hint(blocked)               the closed hint of a blocked reason
    prompt_line(screen, cut=0)          the closed prompt line
    plan_round(client, request, draft)  ``create --dry-run`` with the key, then ``derive_screen``
    plan_and_screen(...)                the same, with ticketctl's answer (the plan) as well
    existing_ticket(client, screen)     ``get KEY`` (type, title) for ``already_created``
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal, Protocol

from . import drafts, links, transitions
from . import ticketctl_client as tc
from .drafts import Attempt, Draft
from .sanitize import clip, sanitize

State = Literal["ready", "already_created", "blocked"]
STATES: Final = ("ready", "already_created", "blocked")

# Interface: `get KEY --fields key,type,title,url`, run only in `already_created` with a known key.
EXISTING_FIELDS: Final = ("key", "type", "title", "url")

_CODE: Final = r"[a-z][a-z0-9_]{0,63}"
_KEY: Final = drafts.TICKET_KEY_RE
_WRITTEN: Final = ("unknown", "created", "reused")  # outcomes of an attempt that could have written
_PROVIDER_TEXT_MAX: Final = 4096

# The `not_found` parent and board hints follow docs/interface.md. Per ticketctl's docs they may
# not fire for `create` (a missing parent is exit 12 `rejected` there; option `board` only
# concerns sprints). A reason without a row here gets no hint by design.
_ALTER: Final = "remove or rename the field with --set NAME="
_BODY: Final = "press e to edit the body"
_HINTS: Final = {
    "missing_required_fields": "pass --set NAME=VALUE for each required field",
    "unknown_field": _ALTER,
    "invalid_combination": _ALTER,
    "ambiguous_field": _ALTER,
    "body_too_large": _BODY,
    "empty_body": _BODY,
    "node_not_allowed": _BODY,
    "secret_in_body": _BODY,
    "link_not_found": "pass --link with an existing ticket key, or --link '' to drop the links",
}
_TYPE_HINT: Final = "pass --type with one of the allowed types"

_PROMPT_READY: Final = "Create this ticket? [y/N]"
_PROMPT_BLOCKED: Final = (
    "Cannot create (see above). e edits the title and body; anything else stops:"
)
_PROMPT_UNKNOWN_KEY: Final = (
    "A ticket for this draft already exists but its key is not known. Anything else than e cancels:"
)


@dataclass(frozen=True)
class ScreenWarning:
    """A warning of the closed vocabulary (``schemas/defs.json`` ``warning_code``)."""

    code: str
    message: str | None = None


@dataclass(frozen=True)
class DedupeInputs:
    """What feeds a round's dedupe key and the scope ticketctl looks it up in.

    The key is built from ``draft_id`` and ``generation`` only. Title, type, body, parent,
    labels, assignee and fields never enter it, so no edit of them changes the key. ``site`` and
    ``project`` are the lookup scope: they do not change the key either, and are frozen once an
    attempt could have landed (T9 refuses with ``attempt_recorded``).
    """

    draft_id: str
    generation: int
    key: str
    site: str
    project: str


@dataclass(frozen=True)
class EarlierAttempts:
    """The ``earlier attempts: N (KEYS)`` fact: ``unknown`` earlier attempts and earlier tickets."""

    unknown: int
    keys: tuple[str, ...]

    @property
    def fact(self) -> str:
        return f"earlier attempts: {self.unknown} ({', '.join(self.keys)})"


@dataclass(frozen=True)
class ScreenState:
    state: State
    existing_key: str | None
    blocked: tc.Blocked | None
    reason_code: str | None
    hint: str | None
    provider_text: str
    warnings: tuple[ScreenWarning, ...]
    warning_counts: tuple[tuple[str, int], ...]
    earlier_attempts: EarlierAttempts | None
    prompt: str
    decline_exit: int
    links: int = 0
    """How many links the draft holds: ``accept`` writes them, so it follows the ``y`` rule."""

    def offered(self, cut: int = 0) -> tuple[str, ...]:
        """The answers the screen accepts; ``cut`` is the number of cut items (``ready``, and
        ``already_created`` with a known key when the draft holds links)."""
        if self.state == "ready":
            _check_cut(cut)
            return ("v", "e") if cut else ("y", "yes", "e")
        if self.state == "already_created":
            if self.existing_key is None:
                return ("e",)
            _check_cut(cut)
            return ("v", "e") if cut and self.links else ("accept",)
        return ("e",)


def _check_cut(cut: int) -> None:
    if type(cut) is not int or cut < 0:
        raise ValueError("the number of cut items is a non-negative integer")


def prompt_line(screen: ScreenState, cut: int = 0) -> str:
    """The closed prompt line; ``ready`` with cut items has a variant, and so has an
    ``already_created`` screen with a known key whose draft holds links (``accept`` writes them)."""
    _check_cut(cut)
    if cut and (
        screen.state == "ready"
        or (screen.state == "already_created" and screen.existing_key is not None and screen.links)
    ):
        return f"{cut} item(s) are cut. v shows them in full, e edits, anything else cancels:"
    return screen.prompt


def _check_generation(generation: object) -> int:
    if type(generation) is not int or generation < 0:
        raise ValueError("generation is a non-negative integer")
    return generation


def dedupe_inputs(draft: Draft, *, again: bool = False) -> DedupeInputs:
    """The key of the generation this round uses: g, or g+1 under ``--again`` (kept in memory)."""
    generation = _check_generation(draft.generation) + (1 if again else 0)
    return DedupeInputs(
        draft_id=draft.draft_id,
        generation=generation,
        key=drafts.dedupe_key(draft.draft_id, generation),
        site=draft.site,
        project=draft.project,
    )


def blocked_hint(blocked: tc.Blocked) -> str | None:
    """The closed hint for a blocked reason; ``None`` when the interface names none."""
    reason = blocked.reason
    if reason in _HINTS:
        return _HINTS[reason]
    if reason == "invalid_value" and blocked.candidates and blocked.option in (None, "type"):
        return _TYPE_HINT
    if reason == "not_found" and blocked.option == "parent":
        return "pass --parent"
    if reason == "not_found" and blocked.option == "board":
        return "pass --board"
    return None


def _sha(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def attempt_warnings(
    attempts: Sequence[Attempt],
    generation: int,
    *,
    state: str,
    body_sha256: str,
    from_already_exists: bool,
) -> list[ScreenWarning]:
    """The warnings history adds, in a fixed order; they never change the state.

    - ``previous_attempt_unknown``: ``ready`` and an attempt of this generation (this key) is
      ``unknown``.
    - ``body_differs``: ``already_created`` and the latest attempt of this generation that could
      have written (``unknown``, ``created`` or ``reused``) stored another body digest.
    - ``existing_differs``: ``already_created`` that came from exit 20 ``already_exists``.

    A ``failed`` attempt wrote nothing and adds no warning.
    """
    if state not in STATES:
        raise ValueError("state is ready, already_created or blocked")
    _check_generation(generation)
    mine = sorted((a for a in attempts if a.generation == generation), key=lambda a: a.n)
    out: list[ScreenWarning] = []
    if state == "ready" and any(a.outcome == "unknown" for a in mine):
        out.append(ScreenWarning("previous_attempt_unknown"))
    if state == "already_created":
        written = [a for a in mine if a.outcome in _WRITTEN]
        if written and written[-1].body_sha256 != body_sha256:
            out.append(ScreenWarning("body_differs"))
        if from_already_exists:
            out.append(ScreenWarning("existing_differs"))
    return out


def _counts(codes: Sequence[str]) -> tuple[tuple[str, int], ...]:
    seen: dict[str, int] = {}
    for code in codes:
        seen[code] = seen.get(code, 0) + 1
    return tuple(seen.items())


def _reason_code(reason: str) -> str:
    """The client's closed code grammar, else ``unknown`` (a hostile reason never shows)."""
    return reason if re.fullmatch(_CODE, reason) else "unknown"


def _earlier(draft: Draft, attempts: Sequence[Attempt], generation: int) -> EarlierAttempts | None:
    if generation == 0:
        return None
    earlier = sorted((a for a in attempts if a.generation < generation), key=lambda a: a.n)
    keys: list[str] = []
    for a in earlier:
        if a.ticket_key is not None and a.ticket_key not in keys:
            keys.append(a.ticket_key)
    # A ticket recorded only by accept (T15) lives in `created_key`, not in an attempt; it is
    # earlier once this round plans a later generation than the draft's.
    accepted = _known_key(draft.created_key)
    if generation > draft.generation and accepted is not None and accepted not in keys:
        keys.append(accepted)
    return EarlierAttempts(sum(1 for a in earlier if a.outcome == "unknown"), tuple(keys))


def _known_key(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= drafts.TICKET_KEY_MAX:
        if re.fullmatch(_KEY, value):
            return value
    return None


def derive_screen(
    answer: tc.CreatePlan,
    draft: Draft,
    attempts: Sequence[Attempt] | None = None,
    *,
    generation: int | None = None,
) -> ScreenState:
    """Derive the screen state from the dry-run's answer; history only adds warnings.

    ``generation`` is the generation of the key the dry-run used (g, or g+1 under ``--again``);
    it defaults to the draft's. ``attempts`` defaults to the draft's.
    """
    gen = _check_generation(draft.generation if generation is None else generation)
    if gen not in (draft.generation, draft.generation + 1):
        raise ValueError("the generation is the draft's or the next one")
    history = draft.attempts if attempts is None else tuple(attempts)
    state = answer.state
    if state not in STATES:
        raise ValueError("unknown screen state")
    existing_key: str | None = None
    blocked: tc.Blocked | None = None
    plan_codes: list[str] = []
    if state == "blocked":
        if answer.blocked is None:
            raise ValueError("a blocked state carries ticketctl's refusal")
        blocked = answer.blocked
    else:
        if state == "ready" and (answer.plan is None or not answer.plan.steps):
            raise ValueError("a ready state carries a plan with steps")
        if state == "already_created":
            existing_key = _known_key(answer.existing_key)
        if answer.plan is not None:
            plan_codes = [c for c in answer.plan.warnings if re.fullmatch(_CODE, c)]
    warnings = attempt_warnings(
        history,
        gen,
        state=state,
        body_sha256=_sha(draft.body_md),
        # Exit 20 `already_exists` never carries a plan (ticketctl_client.Client.create_plan);
        # exit 0 with an empty plan always does.
        from_already_exists=state == "already_created" and answer.plan is None,
    )
    if state == "blocked":
        prompt, decline = _PROMPT_BLOCKED, 22
    elif state == "ready":
        prompt, decline = _PROMPT_READY, 20
    elif existing_key is not None:
        n_links = len(draft.links)
        added = f"{n_links} link(s) are added to it. " if n_links else ""
        prompt = (
            f"A ticket for this draft already exists ({existing_key}). Edits to title, type, "
            f"body, parent, labels, assignee and fields are not applied to it. {added}"
            f"Type accept to record it{' and add them' if n_links else ''}, "
            "anything else cancels:"
        )
        decline = 20
    else:
        prompt, decline = _PROMPT_UNKNOWN_KEY, 20
    cross = [
        ScreenWarning("link_cross_project", f"link {n}")
        for n in links.cross_project(draft.links, draft.project)
    ]
    codes = [
        *plan_codes,
        *(w.code for w in draft.warnings),
        *(w.code for w in warnings),
        *(w.code for w in cross),
    ]
    return ScreenState(
        state=state,
        existing_key=existing_key,
        blocked=blocked,
        reason_code=_reason_code(blocked.reason) if blocked is not None else None,
        hint=blocked_hint(blocked) if blocked is not None else None,
        provider_text=clip(sanitize(blocked.message), _PROVIDER_TEXT_MAX) if blocked else "",
        warnings=(*warnings, *cross),
        warning_counts=_counts(codes),
        earlier_attempts=_earlier(draft, history, gen),
        prompt=prompt,
        decline_exit=decline,
        links=len(draft.links),
    )


class _PlanClient(Protocol):
    def create_plan(self, req: tc.CreateRequest) -> tc.CreatePlan: ...


class _GetClient(Protocol):
    def get(
        self, key: str, *, site: str | None, fields: Sequence[str] = ...
    ) -> tc.Ticket | None: ...


def plan_and_screen(
    client: _PlanClient,
    request: tc.CreateRequest,
    draft: Draft,
    *,
    again: bool = False,
) -> tuple[tc.CreatePlan, ScreenState]:
    """Run ``create --dry-run`` with this round's key; the answer and the screen state it gives.

    The key is always ours (a key on ``request`` is replaced) and the request must name the
    draft's own site and project, the scope ticketctl looks the key up in. A non-screen answer
    (exit 21 ambiguity, exit 12) is the client's ``CliError``. The screen needs the answer's plan
    too (the body as ticketctl will send it, the hash), so the review loop calls this.
    """
    inputs = dedupe_inputs(draft, again=again)
    if (request.site, request.project) != (inputs.site, inputs.project):
        raise ValueError("the request names another site or project than the draft")
    answer = client.create_plan(replace(request, dedupe_key=inputs.key))
    return answer, derive_screen(answer, draft, generation=inputs.generation)


def plan_round(
    client: _PlanClient,
    request: tc.CreateRequest,
    draft: Draft,
    *,
    again: bool = False,
) -> ScreenState:
    """``plan_and_screen`` without the answer."""
    return plan_and_screen(client, request, draft, again=again)[1]


def existing_ticket(client: _GetClient, screen: ScreenState, *, site: str) -> tc.Ticket | None:
    """The existing ticket (type, title, url) of an ``already_created`` screen with a known key.

    The read runs only then; ``None`` when it does not apply or the ticket cannot be read. Its
    text is untrusted: show it in the gutter zone only.
    """
    if screen.state != "already_created" or screen.existing_key is None:
        return None
    return client.get(screen.existing_key, site=site, fields=EXISTING_FIELDS)


def check_freeze(
    stored: Draft,
    *,
    site: str,
    project: str,
    again: bool = False,
    sprint_changed: bool = False,
) -> None:
    """Refuse a ``site`` or ``project`` that differs once an attempt could have landed.

    A pure helper of ``create`` step 2 (#35 calls it before the dry-run, for the dry-run path
    that never reaches T9). It shares T9's predicate (``transitions.attempt_recorded``), so both
    raise ``Refused("attempt_recorded")`` for the same drafts; ``again`` lifts the freeze.
    ``sprint_changed`` (the call gave a sprint selector or board that differs from the stored
    one) is refused once the sprint step has started, unless ``again``: T10 resets the sprint to
    the call's selector for the new generation, so ``again`` lifts this freeze too (as in T9).
    """
    if sprint_changed and not again and stored.sprint.step != "none":
        raise transitions.Refused(
            "refused", "attempt_recorded", "the sprint is frozen once its step has started"
        )
    if again or not transitions.attempt_recorded(stored):
        return
    for column, given, kept in (("site", site, stored.site), ("project", project, stored.project)):
        if given != kept:
            raise transitions.Refused(
                "refused", "attempt_recorded", f"{column} is frozen once an attempt is recorded"
            )
