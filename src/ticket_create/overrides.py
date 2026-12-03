"""The overrides of ``create``: flags applied to a copy of the draft, in memory (step 2).

``flags_from_args`` reads the parsed arguments, ``apply`` returns the in-memory draft, the edits
(the input of transition T9, only values that differ from the stored ones) and the names they add
to ``overrides``. Nothing is saved here and the stored draft is never changed: the caller saves the
edits once the prompt was reached (T9), and a dry-run saves nothing.

Every value is checked again where it enters: a ``--set`` field goes through ``slot.check_field``
(the one place that decides what a valid field is), a ``--set NAME=@FILE`` file is read by the
artifact reader (no link, regular file, at most ``limits.artifact_bytes``, strict UTF-8). A bad
value is exit 2 ``invalid_argument``; a message never repeats a value.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from . import artifact, links, slot, transitions
from .drafts import Draft, Link, Sprint
from .errors import CliError, invalid_argument, usage_error


@dataclass(frozen=True)
class Flags:
    """The override flags of one ``create`` call; ``None`` or empty means "not given"."""

    type: str | None = None
    project: str | None = None
    parent: str | None = None
    assign: str | None = None
    labels: tuple[str, ...] | None = None
    set_fields: tuple[tuple[str, str], ...] = ()
    sprint: str | None = None
    board: str | None = None
    site: str | None = None
    links: tuple[Link, ...] | None = None
    """The links of the repeated ``--link``: ``None`` not given, ``()`` for ``--link ''``."""


@dataclass(frozen=True)
class Overridden:
    """The result of ``apply``: the draft to plan with, the T9 edits and the names they add.

    ``links`` is the list of links the draft plans with when the call gave ``--link`` (``None``
    otherwise). On a draft whose ticket exists it is not a T9 edit: a link-only run saves it
    through T23 after its own yes; under ``--again`` T10 or T21 sets it.
    """

    draft: Draft
    edits: Mapping[str, object]
    names: tuple[str, ...]
    links: tuple[Link, ...] | None = None


def flags_from_args(args: argparse.Namespace) -> Flags:
    return Flags(
        type=args.type,
        project=args.project,
        parent=args.parent,
        assign=args.assign,
        labels=tuple(args.ticket_label) if args.ticket_label is not None else None,
        set_fields=tuple(args.set_fields or ()),
        sprint=args.sprint,
        board=args.board,
        site=args.site,
        links=None if args.link is None else links.from_flags(args.link),
    )


def _field_key(name: str) -> str:
    """Field names compare case-insensitively, surrounding spaces ignored (Slot contract)."""
    return name.strip(" ").lower()


def _bad_field() -> CliError:
    return invalid_argument("--set: the field name or value is not valid")


def _file_value(text: str, stored: object, exists: bool) -> str | list[str]:
    """The value of an ``@FILE``: an array of strings only as the interface says, else text."""
    parsed = _string_array(text)
    if isinstance(stored, list):
        if parsed is None:
            raise invalid_argument("--set: the stored field is a list and the file is not one")
        return parsed
    if not exists and parsed is not None:
        return parsed
    return text


def _string_array(text: str) -> list[str] | None:
    """The text as a JSON array of at most 50 strings, or ``None``."""
    if not text.lstrip(" \t\r\n").startswith("["):
        return None
    try:
        value = json.loads(text, parse_constant=_reject)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, list) or len(value) > slot.MAX_FIELD_ITEMS:  # pyright: ignore[reportUnknownArgumentType]
        return None
    if not all(isinstance(item, str) for item in value):  # pyright: ignore[reportUnknownVariableType]
        return None
    return value  # pyright: ignore[reportUnknownVariableType]


def _reject(_name: str) -> object:
    raise ValueError("not a finite number")


def _read_value(raw: str, artifact_bytes: int) -> str:
    got = artifact.read_text(raw[1:], cap=artifact_bytes)
    if isinstance(got, artifact.Failure):
        raise invalid_argument(f"--set: the file cannot be used ({got.message})")
    return got.text


def _fields(
    stored: Mapping[str, Any], assignments: tuple[tuple[str, str], ...], artifact_bytes: int
) -> dict[str, Any]:
    out: dict[str, Any] = dict(stored)
    for name, raw in assignments:
        if slot.check_field_name(name) is not None:
            raise _bad_field()
        existing = next((k for k in out if _field_key(k) == _field_key(name)), None)
        if raw == "":
            if existing is not None:
                del out[existing]
            continue
        if raw.startswith("@"):
            text = _read_value(raw, artifact_bytes)
            value: Any = _file_value(
                text, out.get(existing) if existing else None, existing is not None
            )
        else:
            value = raw
        key = existing if existing is not None else name
        if slot.check_field(key, value) is not None:
            raise _bad_field()
        out[key] = value
    if len(out) > slot.MAX_FIELDS:
        raise invalid_argument(f"--set: a draft holds at most {slot.MAX_FIELDS} fields")
    return out


def _labels(given: tuple[str, ...]) -> tuple[str, ...]:
    """``--ticket-label`` values: ``''`` clears, the rest replace the list (each once)."""
    labels = tuple(dict.fromkeys(label for label in given if label))
    if len(labels) > slot.MAX_LABELS:
        raise invalid_argument(f"--ticket-label: at most {slot.MAX_LABELS} labels")
    return labels


def apply(stored: Draft, flags: Flags, *, artifact_bytes: int, again: bool = False) -> Overridden:
    """The draft with the flags applied (in memory), the T9 edits and the names they add.

    ``again`` plans a new generation: the links are reset (every step ``none``) and replaced by the
    call's ``--link`` values when it gave any; nothing of them is a T9 edit then."""
    edits: dict[str, object] = {}
    for column, given, kept in (
        ("type", flags.type, stored.type),
        ("project", flags.project, stored.project),
        ("site", flags.site, stored.site),
        ("parent", flags.parent, stored.parent),
        ("assignee", flags.assign, stored.assignee),
    ):
        if given is not None and given != kept:
            edits[column] = given
    if flags.labels is not None:
        labels = _labels(flags.labels)
        if labels != stored.ticket_labels:
            edits["ticket_labels"] = labels
    if flags.set_fields:
        fields = _fields(stored.fields, flags.set_fields, artifact_bytes)
        if fields != stored.fields:
            edits["fields"] = fields
    sprint = _sprint(stored, flags)
    if sprint is not None:
        edits["sprint"] = sprint
    planned_links = _links(stored, flags, again)
    if (
        planned_links is not None
        and not again
        and stored.created_key is None
        and planned_links != stored.links
    ):
        edits["links"] = planned_links
    names = tuple(transitions.EDIT_OVERRIDES[column] for column in edits)
    if (
        planned_links is not None
        and "links" not in names
        and _contents(planned_links) != _contents(stored.links)
    ):
        names = (*names, "links")
    merged = tuple(dict.fromkeys((*stored.overrides, *names)))
    column_edits = {k: v for k, v in edits.items() if k != "links"}
    changed = replace(stored, overrides=merged, **column_edits)
    if again:
        changed = replace(
            changed, links=links.reset(planned_links if planned_links is not None else stored.links)
        )
    elif planned_links is not None:
        changed = replace(changed, links=planned_links)
    return Overridden(changed, edits, names, planned_links)


def _contents(items: tuple[Link, ...]) -> list[tuple[str, str, str]]:
    return [(link.type.casefold(), link.direction, link.other) for link in items]


def _links(stored: Draft, flags: Flags, again: bool) -> tuple[Link, ...] | None:
    """The links the call plans with, or ``None`` when it gave none (``--link`` not given)."""
    if flags.links is None:
        return None
    if again:
        return links.reset(links.merge((), flags.links))
    return links.merge(stored.links, flags.links)


def _sprint(stored: Draft, flags: Flags) -> Sprint | None:
    """The sprint edit (selector and board only), or ``None`` when nothing changes."""
    if flags.sprint is None and flags.board is None:
        return None
    selector = flags.sprint if flags.sprint is not None else stored.sprint.selector
    if selector is None:
        raise usage_error("invalid_combination", "--board needs a sprint (--sprint)")
    board = flags.board if flags.board is not None else stored.sprint.board
    if (selector, board) == (stored.sprint.selector, stored.sprint.board):
        return None
    return Sprint(selector=selector, board=board)
