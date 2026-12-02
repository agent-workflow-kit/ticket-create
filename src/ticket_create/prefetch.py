"""What ``draft`` learns from ticketctl before the session starts (interface: Prefetch).

Public API:

    run(make_client, ...)            form facts, near-duplicates, the parent summary, the open
                                     sprints and the open epics
    duplicate_warnings(make_client)  the post-draft duplicate check, as warnings
    search_text(text)                the phrase a search runs on (first line, cut at 80)
    client_factory(env, ...)         the ``make_client`` of a command handler

The result is data: typed structures already sanitized and capped, which the prompt step fences
as untrusted blocks. ticketctl's answers are hostile text: nothing here goes in argv or the
environment (the search phrase travels in a private file, in the caller's ``tmp_dir`` (the state
``tmp/``), that is deleted), and no failure of a
read fails the draft; the one error raised is a ``--parent`` that is not a ticket key or does
not exist (exit 2). ticket-create compares nothing; it lists what ticketctl returns.

``make_client(timeout)`` builds a ``ticketctl_client.Client`` whose calls have that many seconds;
the prefetch passes what is left of its 60-second total budget before every call.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import grammars
from .errors import CliError, usage_error
from .sanitize import clip, replaces, sanitize
from .ticketctl_client import PROBE_TYPE, Client, CreateRequest, SearchRow, Sprint, Ticket

BUDGET = 60.0
SEARCH_TEXT_MAX = 80
MAX_ITEMS = 200  # types, required fields and the values of one field
MAX_FIELD_NAME = 100
MAX_FIELD_KIND = 64
MAX_VALUE = 256
MAX_TITLE = 1024
MAX_MESSAGE = 4096
MAX_NAME = 256  # a sprint name or an epic title
SPRINT_ROWS = 25  # per state
EPIC_ROWS = 50
SPRINT_STATES = ("active", "future")
PARENT_FIELDS = ("key", "type", "title", "status")

__all__ = [
    "BUDGET",
    "PROBE_TYPE",
    "FormFacts",
    "Prefetch",
    "client_factory",
    "duplicate_warnings",
    "run",
    "search_text",
]

MakeClient = Callable[[float], Client]


@dataclass(frozen=True)
class FormFacts:
    """The create form: allowed issue types and the required fields (sanitized, capped)."""

    types: tuple[str, ...] = ()
    required_fields: tuple[dict[str, object], ...] = ()


@dataclass(frozen=True)
class Prefetch:
    """What the prefetch found.

    ``duplicates`` is ``None`` when no search ran or it failed (no block), and an empty tuple for
    a search with no hits. ``failed`` names the items whose read failed (``form``,
    ``duplicates``, ``parent``); the only warning raised here is ``form_facts_unavailable``.

    ``sprints`` (active ones first, then future ones) and ``epics`` are ``None`` when the read
    was off, failed or was skipped (no block, no warning, no entry in ``failed``) and an empty
    tuple for a read that found nothing. ``*_more`` says ticketctl returned more rows than the
    cap, so the block ends with a line saying so.
    """

    form_facts: FormFacts | None = None
    duplicates: tuple[SearchRow, ...] | None = None
    parent: Ticket | None = None
    warnings: tuple[dict[str, str], ...] = ()
    failed: tuple[str, ...] = field(default=())
    sprints: tuple[Sprint, ...] | None = None
    sprints_more: bool = False
    epics: tuple[SearchRow, ...] | None = None
    epics_more: bool = False

    def counts(self) -> dict[str, int]:
        """The ``prefetch`` member of the dry-run plan (schemas/defs.json)."""
        facts = self.form_facts
        return {
            "allowed_types": len(facts.types) if facts else 0,
            "required_fields": len(facts.required_fields) if facts else 0,
            "duplicates": len(self.duplicates or ()),
            "parent": 1 if self.parent is not None else 0,
            "sprints": len(self.sprints or ()),
            "epics": len(self.epics or ()),
        }


def client_factory(
    env: Mapping[str, str], *, program: str = "ticketctl", config: Path | str | None = None
) -> MakeClient:
    """``make_client`` for ``env``, the complete environment (``ticketctl_client.build_env``)."""

    def make(timeout: float) -> Client:
        return Client(env, program=program, config=config, timeout=timeout)

    return make


# --- the search text ------------------------------------------------------------------


def search_text(text: str | None) -> str | None:
    """The first non-empty line of ``text``, cleaned, cut at a word boundary to 80 characters.

    Characters the sanitizer would replace (control, invisible, odd spaces) become spaces and runs
    of spaces collapse, so the phrase is plain text. ``None`` when no line has any text, and when
    the first line with text (``str.strip``) has nothing left after the replacements.
    """
    if not text:
        return None
    for line in re.split(r"[\r\n]+", text):
        if not line.strip():
            continue
        clean = " ".join("".join(" " if replaces(ch) else ch for ch in line).split())
        if not clean:
            return None
        if len(clean) <= SEARCH_TEXT_MAX:
            return clean
        head = clean[:SEARCH_TEXT_MAX]
        if clean[SEARCH_TEXT_MAX] == " ":
            return head
        cut = head.rfind(" ")
        return head[:cut] if cut > 0 else head
    return None


class _Spent(Exception):
    """The total budget is used up."""


class _Unusable(Exception):
    """ticketctl answered the form probe with something that is not a refusal."""


class _Budget:
    def __init__(self, total: float, clock: Callable[[], float]) -> None:
        self._total = total
        self._clock = clock
        self._start = clock()

    def client(self, make_client: MakeClient) -> Client:
        left = self._total - (self._clock() - self._start)
        if left <= 0:
            raise _Spent
        return make_client(min(left, self._total))


def _cap(text: str, limit: int) -> str:
    """Sanitized, then cut to ``limit`` without leaving half a replacement marker."""
    return clip(sanitize(text), limit)


def _clean(text: str | None, limit: int) -> str | None:
    return None if text is None else _cap(text, limit)


def _one_line(text: str | None) -> str:
    """With every whitespace run (newline, tab, return) collapsed to one space, then sanitized."""
    return sanitize(" ".join((text or "").split()))


def _row(row: SearchRow) -> SearchRow:
    return replace(
        row,
        key=sanitize(row.key),
        title=_clean(row.title, MAX_TITLE),
        status=_clean(row.status, MAX_VALUE),
    )


def _search(
    client: Client, *, project: str, site: str, text: str, limit: int, tmp_dir: Path | None
) -> list[SearchRow]:
    """One search; the phrase goes through a 0600 file in a private directory removed after.

    The directory is made in ``tmp_dir`` (the system temp directory when ``None``). A failure to
    make or write the file is an ``OSError`` the callers treat as a failed search.
    """
    scratch = tempfile.mkdtemp(prefix="ticket-create-search-", dir=tmp_dir)
    try:
        path = Path(scratch) / "search.txt"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        result = client.search(project=project, text_file=path, site=site, limit=limit)
        return [_row(r) for r in result.tickets[:limit]]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# --- the three reads ------------------------------------------------------------------


def _form(client: Client, *, site: str, project: str, actor: str, type: str | None) -> FormFacts:
    plan = client.create_plan(
        CreateRequest(site=site, project=project, actor=actor, type=type or PROBE_TYPE)
    )
    if plan.state != "blocked" or plan.blocked is None:
        raise _Unusable
    fields: list[dict[str, object]] = []
    for item in plan.blocked.required_fields[:MAX_ITEMS]:
        one: dict[str, object] = {
            "name": _cap(str(item.get("name", "")), MAX_FIELD_NAME),
            "kind": _cap(str(item.get("kind", "")), MAX_FIELD_KIND),
        }
        allowed = item.get("allowed_values")
        if isinstance(allowed, list):
            one["allowed_values"] = [
                _cap(v, MAX_VALUE) for v in allowed[:MAX_ITEMS] if isinstance(v, str)
            ]
        fields.append(one)
    types = tuple(_cap(c, MAX_VALUE) for c in plan.blocked.candidates[:MAX_ITEMS])
    return FormFacts(types=types, required_fields=tuple(fields))


def _parent(client: Client, *, site: str, key: str) -> Ticket | None:
    """The sanitized summary, or ``None`` when ticketctl says the ticket does not exist."""
    ticket = client.get(key, site=site, fields=PARENT_FIELDS)
    if ticket is None:
        return None
    return Ticket(
        key=ticket.key,
        type=_clean(ticket.type, MAX_VALUE),
        title=_clean(ticket.title, MAX_TITLE),
        status=_clean(ticket.status, MAX_VALUE),
    )


def _sprint(one: Sprint) -> Sprint:
    return replace(
        one,
        name=_cap(one.name, MAX_NAME),
        state=sanitize(one.state),
        start=_clean(one.start, MAX_VALUE),
        end=_clean(one.end, MAX_VALUE),
    )


def _sprints(
    spent: _Budget, make_client: MakeClient, *, site: str, project: str
) -> tuple[tuple[Sprint, ...], bool]:
    """The active sprints, then the future ones, of the project's board (ticketctl derives it).

    One read of two calls, each with the time left: a failure or a spent budget in either raises,
    so the caller never lists half of it (a missing future list would claim there is none).
    """
    rows: list[Sprint] = []
    more = False
    for state in SPRINT_STATES:
        listed = spent.client(make_client).sprints_list(
            site=site, project=project, state=state, limit=SPRINT_ROWS + 1
        )
        more = more or len(listed) > SPRINT_ROWS
        rows.extend(_sprint(one) for one in listed[:SPRINT_ROWS] if one.state == state)
    return tuple(rows), more


def _epics(
    client: Client, *, site: str, project: str, epic_type: str
) -> tuple[tuple[SearchRow, ...], bool]:
    result = client.search(project=project, site=site, types=(epic_type,), limit=EPIC_ROWS + 1)
    more = result.truncated or len(result.tickets) > EPIC_ROWS
    rows = tuple(
        replace(_row(r), title=_clean(r.title, MAX_NAME)) for r in result.tickets[:EPIC_ROWS]
    )
    return rows, more


def run(
    make_client: MakeClient,
    *,
    site: str,
    project: str,
    actor: str,
    type: str | None,
    seed: str | None,
    parent: str | None,
    duplicates_enabled: bool = True,
    duplicates_limit: int = 10,
    sprints_enabled: bool = True,
    epics_enabled: bool = True,
    epic_type: str = "Epic",
    budget: float = BUDGET,
    clock: Callable[[], float] = time.monotonic,
    tmp_dir: Path | None = None,
) -> Prefetch:
    """Form facts, near-duplicates, the parent summary, the open sprints and the open epics, in
    that order, within ``budget``.

    Raises ``CliError`` exit 2 for a ``--parent`` that is not a ticket key or that ticketctl says
    does not exist; every other failure is recorded in ``failed`` (and ``form_facts_unavailable``
    for the form) and the prefetch continues. A failed or skipped sprint or epic read is only a
    missing block: it is not in ``failed`` and raises no warning.
    """
    if parent is not None and re.fullmatch(grammars.PARENT, parent) is None:
        raise usage_error("invalid_argument", "--parent is not a ticket key")
    spent = _Budget(budget, clock)
    failed: list[str] = []
    warnings: list[dict[str, str]] = []

    facts: FormFacts | None = None
    try:
        facts = _form(spent.client(make_client), site=site, project=project, actor=actor, type=type)
    except (CliError, _Spent, _Unusable):
        failed.append("form")
        warnings.append(
            {
                "code": "form_facts_unavailable",
                "message": "the create form could not be read; the session gets no form facts",
            }
        )

    duplicates: tuple[SearchRow, ...] | None = None
    text = search_text(seed) if duplicates_enabled else None
    if text is not None:
        try:
            duplicates = tuple(
                _search(
                    spent.client(make_client),
                    project=project,
                    site=site,
                    text=text,
                    limit=duplicates_limit,
                    tmp_dir=tmp_dir,
                )
            )
        except (CliError, _Spent, OSError):
            failed.append("duplicates")

    summary: Ticket | None = None
    if parent is not None:
        try:
            summary = _parent(spent.client(make_client), site=site, key=parent)
        except (CliError, _Spent):
            failed.append("parent")
        else:
            if summary is None:  # ticketctl exit 10
                raise usage_error(
                    "invalid_argument", f"--parent {parent} does not exist on this site"
                )

    sprints: tuple[Sprint, ...] | None = None
    sprints_more = False
    if sprints_enabled:
        try:
            sprints, sprints_more = _sprints(spent, make_client, site=site, project=project)
        except (CliError, _Spent):
            sprints = None

    epics: tuple[SearchRow, ...] | None = None
    epics_more = False
    if epics_enabled:
        try:
            epics, epics_more = _epics(
                spent.client(make_client), site=site, project=project, epic_type=epic_type
            )
        except (CliError, _Spent):
            epics = None

    return Prefetch(
        facts,
        duplicates,
        summary,
        tuple(warnings),
        tuple(failed),
        sprints=sprints,
        sprints_more=sprints_more,
        epics=epics,
        epics_more=epics_more,
    )


def duplicate_warnings(
    make_client: MakeClient,
    *,
    site: str,
    project: str,
    title: str,
    limit: int = 10,
    enabled: bool = True,
    budget: float = BUDGET,
    clock: Callable[[], float] = time.monotonic,
    tmp_dir: Path | None = None,
) -> tuple[dict[str, str], ...]:
    """The post-draft duplicate check on the final title: one ``duplicate_candidates`` warning per
    hit, never an error (a failed search gives no warnings)."""
    text = search_text(title) if enabled else None
    if text is None:
        return ()
    try:
        rows = _search(
            _Budget(budget, clock).client(make_client),
            project=project,
            site=site,
            text=text,
            limit=limit,
            tmp_dir=tmp_dir,
        )
    except (CliError, _Spent, OSError):
        return ()
    out: list[dict[str, str]] = []
    for row in rows:
        key, title, status = (_one_line(v) for v in (row.key, row.title, row.status))
        message = key
        if title:
            message += f": {title}"
        if status:
            message += f" ({status})"
        out.append({"code": "duplicate_candidates", "message": clip(message, MAX_MESSAGE)})
    return tuple(out)
