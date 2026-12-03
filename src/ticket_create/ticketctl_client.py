"""The ticketctl client: reads, plans and the mapping of every ticketctl answer (Stage 3).

One module owns every call to ``ticketctl`` (interface: Prefetch, Create order, Sprint step,
Lower tool exits). It makes the calls through ``gateway.run`` only, with an explicit
environment the caller builds (``build_env``), reads the JSON tolerantly
(``gateway.parse_sibling_json``: unknown keys are ignored, a missing required key is a failure)
and returns small typed results. Every text taken from ticketctl (provider text, hook output,
``lower_error``) is untrusted: it passes the sanitizer and a cap before it is stored, and no
``CliError`` message ever holds it.

What goes into argv: flag values in the ``--flag=value`` form (a value can never be read as
another flag), only after a grammar check, and never untrusted text. Titles, bodies and field
values travel as files (``--title-file``, ``--body-file``, ``--set NAME=@FILE``, ``--text-file``).

The calls and their results:

* reads: ``get``, ``search``, ``sprints_list``, ``sprints_show``, ``validate_probe`` and
  ``sites_resolve``; a ticketctl failure is a ``CliError`` (exit 21 ``ambiguous``, exit 12
  ``tool_missing`` or ``lower_failed``); ``get`` and ``sprints_show`` answer ``None`` for exit 10.
* ``create_plan`` (``create --dry-run``): a ``CreatePlan`` whose ``state`` is the screen state
  (``ready``, ``already_created`` or ``blocked``), or a ``CliError`` for an answer that is not a
  screen.
* ``create_write`` (``create --yes``): a ``CreateWrite`` that carries the attempt outcome
  (``created``, ``reused``, ``failed`` or ``unknown``), the kind of answer and the ``CliError`` the
  command ends with. The attempt record, the audit and ``begin_write`` belong to the caller.
* ``sprint_add_plan`` and ``sprint_add_write``: the same for ``sprint add``.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import gateway, grammars, siblings, slot
from .config import Config
from .errors import CliError, usage_error
from .sanitize import clip, sanitize

CALL_TIMEOUT = 60.0
"""Seconds a read or a ``--dry-run`` may take (the Prefetch budget)."""
WRITE_TIMEOUT = 300.0
"""Seconds a ``--yes`` write may take; a timeout leaves the outcome unknown. It sits well above
ticketctl's own default deadline of 120 seconds, which excludes the confirmation and pre hooks
and to which a dedupe lock wait and the ``after_confirm`` hooks add time, so a slow but healthy
write is not cut off by the gateway."""
MAX_CALL_OUTPUT = 1024 * 1024
MAX_LOWER_MESSAGE = 256
MAX_HOOK_REASON = 4096
MAX_LIST = 200
PROBE_TYPE = "ticket-create-probe"
"""The reserved invalid issue type: a form probe with it makes ticketctl list the valid types."""
PLACEHOLDER_NUMBER = 1  # ``sites resolve <PROJECT>-1``: the number is a placeholder

_KEY = r"[A-Z][A-Z0-9_]*-[0-9]+"
_MAX_KEY = 64
_SHA256 = r"[0-9a-f]{64}"
_CODE = r"[a-z][a-z0-9_]{0,63}"
_ATTEMPT_ID = r"[A-Za-z0-9._-]{8,64}"
_DEDUPE_KEY = r"[A-Za-z0-9._:@/-]{1,128}"
_FIELDS = ("key", "type", "title", "status", "url")
_STATUS_CATEGORIES = ("new", "indeterminate", "done")
_SPRINT_STATES = ("future", "active", "closed")
_MAX_SPRINT_ID = 10**18 - 1

# The error codes of the pinned ticketctl schema; only these appear in a message.
_KNOWN_CODES = frozenset(
    {
        "internal", "usage", "invalid_config", "not_found", "vetoed", "invalid_request",
        "auth_required", "bad_credentials", "forbidden", "rejected", "unavailable", "timeout",
        "outcome_unknown", "rate_limited", "provider_changed", "partial", "lookup_incomplete",
        "confirmation_required", "escalated", "stale_ticket", "precondition_failed",
        "no_such_transition", "sprint_closed", "already_exists", "declined", "read_only",
        "ambiguous_site", "ambiguous_field", "ambiguous_transition", "ambiguous_board",
        "ambiguous_sprint", "not_ticketctl_comment", "restricted_comment", "human_comment",
    }
)  # fmt: skip

_DEDUPE_LABEL_MESSAGE = (
    "ticketctl failed: the site refuses the dedupe label, so the ticket can only be made "
    "through ticketctl directly"
)


class _Bad(Exception):
    """A ticketctl answer lacks something the caller needs."""


# --- environment ------------------------------------------------------------------------


def build_env(env: Mapping[str, str], credential_env: Sequence[str] = ()) -> dict[str, str]:
    """The environment of a ticketctl call: the sibling allowlist plus the named credentials.

    ``credential_env`` names the variables ticketctl reads its token from (the config key of
    the same name); a name that is not set is skipped. Nothing else is copied.
    """
    out = siblings.child_env(env)
    for name in credential_env:
        if name in env:
            out[name] = env[name]
    return out


# --- argument checks --------------------------------------------------------------------


def _internal(what: str) -> CliError:
    """A stored value that fails its grammar is a ticket-create bug (exit 1); never echoed."""
    return CliError("internal", f"{what} does not match its grammar; nothing was sent")


def _full(pattern: str, value: object, what: str, *, limit: int = 4096) -> str:
    if not isinstance(value, str) or len(value) > limit or re.fullmatch(pattern, value) is None:
        raise _internal(what)
    return value


def _flag(name: str, value: str) -> str:
    return f"--{name}={value}"


def _path(value: Path | str, what: str) -> str:
    text = str(value)
    if not text or "\x00" in text or "\n" in text or len(text) > grammars.PATH_MAX:
        raise _internal(what)
    return text


def _key(value: object, what: str = "the ticket key") -> str:
    return _full(_KEY, value, what, limit=_MAX_KEY)


def _site(value: object) -> str:
    return _full(grammars.SITE, value, "the site")


def _board(value: object) -> str:
    # One ``--board=value`` token: even a value that starts with a dash is not read as a flag.
    text = _full(grammars.BOARD, value, "the board", limit=grammars.BOARD_MAX)
    try:
        return grammars.board(text)
    except argparse.ArgumentTypeError:
        raise _internal("the board") from None


def _sprint_id(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_SPRINT_ID:
        raise _internal("the sprint id")
    return value


def _actor(value: object) -> str:
    return _full(grammars.ACTOR, value, "the actor")


def _plan_hash(value: object) -> str:
    return _full(_SHA256, value, "the plan hash", limit=64)


def _decision_ids(values: Sequence[str]) -> list[str]:
    if len(values) > grammars.MAX_DECISION_IDS:
        raise _internal("the decision ids")
    return [_flag("decision-id", _full(grammars.DECISION_ID, v, "a decision id")) for v in values]


# --- the reply of one call --------------------------------------------------------------


@dataclass(frozen=True)
class _Err:
    code: str
    reason: str | None
    message: str
    details: Mapping[str, Any]
    outcome_unknown: bool = False


@dataclass(frozen=True)
class _Reply:
    """``ok`` (exit 0, JSON read), ``error`` (a non-zero exit with an envelope), ``broken`` (no
    usable answer: exit 1 aside, a death by signal, a timeout, output too large or unreadable)
    or ``missing_tool`` (the program did not start)."""

    status: Literal["ok", "error", "broken", "missing_tool"]
    exit: int | None = None
    data: Mapping[str, Any] | None = None
    err: _Err | None = None


_OWN_HOOKS = frozenset({"pre-draft", "post-draft", "post-create"})
"""``details.hook`` of the CLI error schema: ticket-create's own hook names, but not ``pre-create``.

ticketctl has a hook of that name too; a ticketctl veto or escalation never names it as ours
(``details.hook`` ``pre-create`` means ticket-create's own hook ran, D-39).
"""


def _clean(text: object, limit: int) -> str:
    return clip(sanitize(text), limit) if isinstance(text, str) else ""


def _error_of(body: Mapping[str, Any]) -> _Err:
    raw = body["error"]
    if not isinstance(raw, Mapping):
        raise _Bad
    code = raw.get("code")
    message = raw.get("message")
    if not isinstance(code, str) or re.fullmatch(_CODE, code) is None:
        raise _Bad
    if not isinstance(message, str):
        raise _Bad
    reason = raw.get("reason")
    if not (isinstance(reason, str) and re.fullmatch(_CODE, reason)):
        reason = None
    details = raw.get("details")
    return _Err(
        code=code,
        reason=reason,
        message=_clean(message, MAX_LOWER_MESSAGE),
        details=details if isinstance(details, Mapping) else {},
        outcome_unknown=raw.get("outcome_unknown") is True,
    )


def _read_reply(result: gateway.GatewayResult, required: Sequence[str]) -> _Reply:
    if result.not_found:
        return _Reply("missing_tool")
    if (
        result.returncode is None
        or result.returncode < 0
        or result.timed_out
        or result.truncated
        or result.incomplete
    ):
        return _Reply("broken")
    code = result.returncode
    try:
        if code == 0:
            return _Reply(
                "ok", 0, data=gateway.parse_sibling_json(result.stdout, required=required)
            )
        body = gateway.parse_sibling_json(result.stdout, required=["error"])
        return _Reply("error", code, err=_error_of(body))
    except (gateway.SiblingOutputError, _Bad):
        return _Reply("broken", code)


def _lower_error(err: _Err) -> dict[str, str]:
    lower = {"code": err.code, "message": err.message}
    if err.reason is not None:
        lower["reason"] = err.reason
    return lower


def _text_code(err: _Err | None) -> str:
    return f" ({err.code})" if err is not None and err.code in _KNOWN_CODES else ""


def _candidates(err: _Err | None) -> list[str]:
    raw = err.details.get("candidates") if err is not None else None
    if not isinstance(raw, list):
        return []
    return [_clean(c, 256) for c in raw[:MAX_LIST] if isinstance(c, str)]  # pyright: ignore[reportUnknownVariableType]


def _tool_missing() -> CliError:
    tool = siblings.SIBLING_BY_TOOL["ticketctl"]
    return CliError(
        "tool_missing",
        f"ticketctl was not found on PATH. Install with: {tool.install}",
        details={"tool": tool.tool, "install": tool.install},
    )


def _lower_failed(what: str, err: _Err | None) -> CliError:
    details: dict[str, Any] = {"tool": "ticketctl"}
    if err is not None:
        details["lower_error"] = _lower_error(err)
        return CliError(
            "lower_failed", f"ticketctl {what} failed{_text_code(err)}", details=details
        )
    return CliError("lower_failed", f"ticketctl {what} gave no usable answer", details=details)


def _ambiguous(err: _Err | None) -> CliError:
    return CliError(
        "ambiguous",
        "several candidates match; name one",
        details={"candidates": _candidates(err)},
    )


def _read_failure(reply: _Reply, what: str) -> CliError:
    """The ``CliError`` of a read (or a ``--dry-run``) that did not answer."""
    if reply.status == "missing_tool":
        return _tool_missing()
    if reply.exit == 21 and reply.status in ("error", "broken"):
        # Exit 21 is ambiguity even when the body is unreadable (no candidates then).
        return _ambiguous(reply.err)
    return _lower_failed(what, reply.err)


# --- typed results ----------------------------------------------------------------------


@dataclass(frozen=True)
class Ticket:
    key: str
    type: str | None = None
    title: str | None = None
    status: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class SearchRow:
    key: str
    title: str | None
    status: str | None


@dataclass(frozen=True)
class SearchResult:
    tickets: tuple[SearchRow, ...]
    truncated: bool


@dataclass(frozen=True)
class Sprint:
    id: int
    name: str
    state: str
    start: str | None
    end: str | None
    board: int


@dataclass(frozen=True)
class ProbeProblem:
    site: str
    logical: str | None
    problem: str


@dataclass(frozen=True)
class ProbeReport:
    problems: tuple[ProbeProblem, ...]
    bad_queries: tuple[tuple[str, str], ...]
    warnings: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.problems and not self.bad_queries


@dataclass(frozen=True)
class PlanChange:
    name: str
    from_: Any  # untrusted JSON: sanitize before printing
    to: Any  # untrusted JSON: sanitize before printing


@dataclass(frozen=True)
class Plan:
    """A ticketctl plan. ``changes`` values and ``description`` are untrusted text.

    ``description`` is set for a create plan (the ``to`` of the ``description`` change, a string
    that holds the attribution paragraph) and ``None`` for another plan.
    """

    action: str
    plan_sha256: str
    steps: tuple[Mapping[str, Any], ...]
    changes: tuple[PlanChange, ...]
    warnings: tuple[str, ...]
    dedupe_key: str | None
    dedupe_match: str | None
    description: str | None = None

    @property
    def steps_empty(self) -> bool:
        return not self.steps

    @property
    def sprint_changes(self) -> tuple[str, ...]:
        """The ``to`` of the ``sprints`` change of a ``sprint add`` plan (``"<id>: <name>"``)."""
        for change in self.changes:
            if change.name == "sprints" and isinstance(change.to, list):
                return tuple(_clean(s, 300) for s in change.to if isinstance(s, str))  # pyright: ignore[reportUnknownVariableType]
        return ()


@dataclass(frozen=True)
class Blocked:
    """Why ticketctl refused a plan (the ``blocked`` state), with its closed hints."""

    code: str
    reason: str
    message: str
    required_fields: tuple[dict[str, Any], ...] = ()
    candidates: tuple[str, ...] = ()
    option: str | None = None  # ticketctl's ``details.option`` (a closed lowercase code), if any

    def as_error(self) -> CliError:
        """The exit-22 error of this refusal."""
        lower = {"code": self.code, "reason": self.reason, "message": self.message}
        if self.reason == "missing_required_fields":
            return CliError(
                "missing_required_fields",
                "ticketctl reports required fields that the draft does not give",
                reason="missing_required_fields",
                details={"required_fields": [dict(f) for f in self.required_fields]},
            )
        details: dict[str, Any] = {"lower_error": lower}
        if self.candidates:
            details["candidates"] = list(self.candidates)
        return CliError(
            "invalid_ticket_input",
            f"ticketctl refused the ticket input ({self.reason})",
            reason="invalid_ticket_input",
            details=details,
        )


def _blocked(err: _Err) -> Blocked:
    fields: list[dict[str, Any]] = []
    raw = err.details.get("required_fields")
    for item in raw[:MAX_LIST] if isinstance(raw, list) else []:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
            continue
        field: dict[str, Any] = {
            "name": _clean(item["name"], 100),  # pyright: ignore[reportUnknownArgumentType]
            "kind": _clean(item.get("kind"), 64),  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        }
        allowed = item.get("allowed_values")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(allowed, list):
            field["allowed_values"] = [
                _clean(v, 256)
                for v in allowed[:MAX_LIST]  # pyright: ignore[reportUnknownVariableType]
                if isinstance(v, str)
            ]
        fields.append(field)
    return Blocked(
        code=err.code,
        reason=err.reason or err.code,
        message=err.message,
        required_fields=tuple(fields),
        candidates=tuple(_candidates(err)),
        option=_closed_option(err),
    )


def _closed_option(err: _Err) -> str | None:
    option = err.details.get("option")
    if isinstance(option, str) and len(option) <= 64 and re.fullmatch(_CODE, option):
        return option
    return None


@dataclass(frozen=True)
class CreatePlan:
    """The answer of ``create --dry-run`` as a screen state (interface: Screen state)."""

    state: Literal["ready", "already_created", "blocked"]
    plan: Plan | None = None
    existing_key: str | None = None
    blocked: Blocked | None = None


@dataclass(frozen=True)
class Escalation:
    """A hook asked for review: hook names, decision ids to forward and the sanitized reason."""

    hooks: tuple[str, ...]
    decision_ids: tuple[str, ...]
    reason: str


WriteKind = Literal[
    "created",
    "reused",
    "vetoed",
    "outcome_unknown",
    "lower_failed",
    "escalated",
    "internal",
    "already_exists",
    "ambiguous",
    "blocked",
    "unknown",
    "tool_missing",
    "stale_ticket",
    "sprint_closed",
    "link_invalid",
    "not_found",
]


@dataclass(frozen=True)
class CreateWrite:
    """The mapped answer of ``create --yes``.

    ``outcome`` is the attempt outcome (``created``, ``reused``, ``failed`` or ``unknown``);
    ``error`` is the ``CliError`` the command ends with, ``None`` for ``created`` and ``reused``.
    """

    outcome: Literal["created", "reused", "failed", "unknown"]
    kind: WriteKind
    key: str | None = None
    url: str | None = None
    ticketctl_attempt_id: str | None = None
    existing_key: str | None = None
    blocked: Blocked | None = None
    escalation: Escalation | None = None
    error: CliError | None = None
    exit_code: int | None = None
    """ticketctl's exit code for the ``lower_call`` log event (``None``: it gave none)."""


@dataclass(frozen=True)
class SprintWrite:
    """The mapped answer of ``sprint add --yes``: ``step`` is ``done``, ``failed``, ``stale``
    (re-plan once), ``escalated`` or ``unknown``."""

    step: Literal["done", "failed", "stale", "escalated", "unknown"]
    kind: WriteKind
    ticketctl_attempt_id: str | None = None
    escalation: Escalation | None = None
    error: CliError | None = None


@dataclass(frozen=True)
class LinkWrite:
    """The mapped answer of ``link add --yes``: ``step`` is ``done``, ``failed``, ``stale``
    (re-plan once), ``escalated`` or ``unknown`` (never sent again)."""

    step: Literal["done", "failed", "stale", "escalated", "unknown"]
    kind: WriteKind
    ticketctl_attempt_id: str | None = None
    escalation: Escalation | None = None
    error: CliError | None = None


@dataclass(frozen=True)
class LinkPlan:
    """A ``link add --dry-run`` plan. ``phrase`` is the provider's resolved phrase (untrusted,
    sanitized and cut); ``steps`` are the plan's raw steps for the caller's check against the
    draft."""

    plan: Plan
    phrase: str | None

    @property
    def empty(self) -> bool:
        return self.plan.steps_empty


@dataclass(frozen=True)
class CreateRequest:
    """What one ``create`` call needs. Text travels only in the files named here."""

    site: str
    project: str
    actor: str
    type: str | None = None
    title_file: Path | str | None = None
    body_file: Path | str | None = None
    parent: str | None = None
    assign: str | None = None
    labels: tuple[str, ...] = ()
    set_files: tuple[tuple[str, Path | str], ...] = ()
    dedupe_key: str | None = None


# --- parsing ----------------------------------------------------------------------------


def _opt_text(value: object, limit: int) -> str | None:
    return _clean(value, limit) if isinstance(value, str) else None


def _name_of(value: object) -> str | None:
    if isinstance(value, Mapping):
        return _opt_text(value.get("name"), 256)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    return None


def _url(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= 2048 and re.match(r"https?://[!-~]+\Z", value):
        return value
    return None


def _ticket(raw: object) -> Ticket:
    if not isinstance(raw, Mapping):
        raise _Bad
    key = raw.get("key")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(key, str) or re.fullmatch(_KEY, key) is None:
        raise _Bad
    return Ticket(
        key=key,
        type=_name_of(raw.get("type")),  # pyright: ignore[reportUnknownMemberType]
        title=_opt_text(raw.get("title"), 1024),  # pyright: ignore[reportUnknownMemberType]
        status=_name_of(raw.get("status")),  # pyright: ignore[reportUnknownMemberType]
        url=_url(raw.get("url")),  # pyright: ignore[reportUnknownMemberType]
    )


def _search_row(raw: object) -> SearchRow:
    t = _ticket(raw)
    return SearchRow(key=t.key, title=t.title, status=t.status)


def _sprint(raw: object) -> Sprint:
    if not isinstance(raw, Mapping):
        raise _Bad
    sid: object = raw.get("id")  # pyright: ignore[reportUnknownMemberType]
    board: object = raw.get("board")  # pyright: ignore[reportUnknownMemberType]
    name: object = raw.get("name")  # pyright: ignore[reportUnknownMemberType]
    state: object = raw.get("state")  # pyright: ignore[reportUnknownMemberType]
    if isinstance(sid, bool) or not isinstance(sid, int) or sid < 0:
        raise _Bad
    if isinstance(board, bool) or not isinstance(board, int) or board < 0:
        raise _Bad
    if not isinstance(name, str) or not isinstance(state, str) or state not in _SPRINT_STATES:
        raise _Bad
    return Sprint(
        id=sid,
        name=_clean(name, 256),
        state=state,
        start=_opt_text(raw.get("start"), 64),  # pyright: ignore[reportUnknownMemberType]
        end=_opt_text(raw.get("end"), 64),  # pyright: ignore[reportUnknownMemberType]
        board=board,
    )


def _list_of(data: Mapping[str, Any], key: str) -> list[Any]:
    value = data[key]
    if not isinstance(value, list):
        raise _Bad
    return value  # pyright: ignore[reportUnknownVariableType]


def _opt_list(data: Mapping[str, Any], key: str) -> list[Any]:
    """A list member that may be absent or null (an empty list then); another type is ``_Bad``."""
    value = data.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise _Bad
    return value  # pyright: ignore[reportUnknownVariableType]


def _opt_str(value: object, pattern: str, limit: int = 4096) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit or re.fullmatch(pattern, value) is None:
        raise _Bad
    return value


def _plan(
    data: Mapping[str, Any],
    *,
    need_description: bool,
    action: str,
    dedupe_key: str | None = None,
) -> Plan:
    """Read a plan; a missing required key, a wrong type, an ``action`` other than ``action``,
    a ``dedupe_key`` that differs from the requested one (when given) or (for a create plan) a
    ``description`` change that is not a string is ``_Bad``."""
    if data.get("action") != action:
        raise _Bad
    if dedupe_key is not None and data.get("dedupe_key") != dedupe_key:
        raise _Bad
    steps = [s for s in _list_of(data, "steps")]
    if not all(isinstance(s, Mapping) for s in steps):
        raise _Bad
    changes: list[PlanChange] = []
    for raw in _list_of(data, "changes"):
        if not isinstance(raw, Mapping) or not isinstance(raw.get("name"), str):  # pyright: ignore[reportUnknownMemberType]
            raise _Bad
        changes.append(PlanChange(_clean(raw["name"], 256), raw.get("from"), raw.get("to")))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    warnings = _list_of(data, "warnings")
    if not all(isinstance(w, str) for w in warnings):
        raise _Bad
    sha = data["plan_sha256"]
    if not isinstance(sha, str) or re.fullmatch(_SHA256, sha) is None:
        raise _Bad
    description: str | None = None
    if need_description:
        entry = next((c for c in changes if c.name == "description"), None)
        if entry is None or not isinstance(entry.to, str):
            raise _Bad
        description = sanitize(entry.to)
    return Plan(
        action=_clean(data.get("action"), 64),
        plan_sha256=sha,
        steps=tuple(steps),
        changes=tuple(changes),
        warnings=tuple(_clean(w, 64) for w in warnings),
        dedupe_key=_opt_str(data.get("dedupe_key"), _DEDUPE_KEY, 128),
        dedupe_match=_opt_text(data.get("dedupe_match"), 128),
        description=description,
    )


def _ticket_key_or_none(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= _MAX_KEY and re.fullmatch(_KEY, value):
        return value
    return None


def _escalation(err: _Err) -> Escalation:
    raw_hooks = err.details.get("escalated_hooks")
    hooks = (
        [_clean(h, 64) for h in raw_hooks[:20] if isinstance(h, str)]
        if isinstance(raw_hooks, list)
        else []
    )  # pyright: ignore[reportUnknownVariableType]
    if not hooks and isinstance(err.details.get("hook"), str):
        hooks = [_clean(err.details["hook"], 64)]
    raw_ids = err.details.get("decision_ids")
    ids = [
        d
        for d in (raw_ids[: grammars.MAX_DECISION_IDS] if isinstance(raw_ids, list) else [])  # pyright: ignore[reportUnknownVariableType]
        if isinstance(d, str) and re.fullmatch(grammars.DECISION_ID, d)
    ]
    return Escalation(
        hooks=tuple(hooks),
        decision_ids=tuple(ids),
        reason=_clean(err.details.get("hook_stderr"), MAX_HOOK_REASON),
    )


def _labels_refused(err: _Err) -> bool:
    d = err.details
    errors = d.get("field_errors")
    if isinstance(errors, Mapping) and any(str(k).lower() == "labels" for k in errors):  # pyright: ignore[reportUnknownVariableType]
        return True
    fields = d.get("fields")
    if isinstance(fields, list) and any(str(x).lower() == "labels" for x in fields):  # pyright: ignore[reportUnknownVariableType]
        return True
    return str(d.get("field", "")).lower() == "labels"


# --- the mapping of a write's answer ------------------------------------------------------

_SIGNAL_EXITS = (129, 130, 143)  # an answer that ends in SIGHUP, SIGINT or SIGTERM
_UNREADABLE = "ticketctl gave no readable answer; whether it wrote is not known"


def _unknown_error() -> CliError:
    return CliError("internal", _UNREADABLE)


@dataclass(frozen=True)
class _Verdict:
    outcome: Literal["failed", "unknown"]
    kind: WriteKind
    error: CliError
    attempt_id: str | None = None
    existing_key: str | None = None
    blocked: Blocked | None = None
    escalation: Escalation | None = None


def _attempt_id(err: _Err | None) -> str | None:
    value = err.details.get("attempt_id") if err is not None else None
    if isinstance(value, str) and re.fullmatch(_ATTEMPT_ID, value):
        return value
    return None


def _verdict(reply: _Reply, *, action: Literal["create", "sprint", "link"]) -> _Verdict:
    """The Lower tool exits table for a write call that did not return a result."""
    if reply.status == "missing_tool":
        return _Verdict("failed", "tool_missing", _tool_missing())
    err, code = reply.err, reply.exit
    if reply.status == "broken" or err is None or code in (1, *_SIGNAL_EXITS):
        return _Verdict("unknown", "unknown", _unknown_error(), _attempt_id(err))
    attempt = _attempt_id(err)
    what = {"create": "create", "sprint": "sprint add", "link": "link add"}[action]
    retry = "; run it again with the same key" if action == "create" else ""
    if code == 11:
        details: dict[str, Any] = {"lower_error": _lower_error(err)}
        hook = err.details.get("hook")
        if isinstance(hook, str) and hook in _OWN_HOOKS:  # ticketctl's own hook names are not ours
            details["hook"] = hook
        if isinstance(err.details.get("hook_stderr"), str):
            details["hook_stderr"] = _clean(err.details["hook_stderr"], MAX_HOOK_REASON)
        return _Verdict(
            "failed",
            "vetoed",
            CliError("vetoed", f"a ticketctl hook vetoed the {what}", details=details),
        )
    if code == 12 and (err.outcome_unknown or err.code in ("outcome_unknown", "partial")):
        return _Verdict(
            "unknown",
            "outcome_unknown",
            CliError(
                "outcome_unknown",
                f"ticketctl could not tell whether the {what} landed{retry}",
                details={"lower_error": _lower_error(err)},
            ),
            attempt,
        )
    if code == 12 and err.code == "rejected" and _labels_refused(err):
        return _Verdict(
            "failed",
            "lower_failed",
            CliError(
                "lower_failed",
                _DEDUPE_LABEL_MESSAGE,
                details={"tool": "ticketctl", "lower_error": _lower_error(err)},
            ),
        )
    if code == 13 and err.code == "escalated":
        own = [h for h in _escalation(err).hooks if h in _OWN_HOOKS]
        return _Verdict(
            "failed",
            "escalated",
            CliError(
                "escalated",
                f"a ticketctl hook asked for review of the {what}",
                details={"hook": own[0]} if own else None,
            ),
            escalation=_escalation(err),
        )
    if code == 20 and err.code == "already_exists":
        existing = _ticket_key_or_none(err.details.get("existing_key"))
        details = {"existing_key": existing} if existing else {}
        return _Verdict(
            "failed",
            "already_exists",
            CliError(
                "refused",
                "a ticket for this draft already exists",
                reason="already_created",
                details=details,
            ),
            existing_key=existing,
        )
    if code == 20 and err.code == "sprint_closed" and action == "sprint":
        return _Verdict(
            "failed",
            "sprint_closed",
            CliError("refused", "the sprint is closed", reason="sprint_closed"),
        )
    if code == 20 and err.code == "stale_ticket" and action in ("sprint", "link"):
        return _Verdict("failed", "stale_ticket", _lower_failed(what, err), attempt_id=attempt)
    if code == 21:
        return _Verdict("failed", "ambiguous", _ambiguous(err))
    if action == "link" and code in (22, 10):
        # An unknown, ambiguous or self-referencing link (22) or a missing ticket or type (10):
        # a definite refusal of the sent call, never a screen state.
        kind: WriteKind = "link_invalid" if code == 22 else "not_found"
        details = _lower_failed(what, err).details
        if code == 22 and _candidates(err):
            details = {**details, "candidates": _candidates(err)}
        return _Verdict(
            "failed",
            kind,
            CliError(
                "lower_failed",
                f"ticketctl {what} refused the link{_text_code(err)}",
                details=details,
            ),
            attempt,
        )
    if code in (22, 10):
        blocked = _blocked(err)
        return _Verdict("failed", "blocked", blocked.as_error(), blocked=blocked)
    if (
        code == 2
        or (code == 13 and err.code == "confirmation_required")
        or (code == 20 and err.code == "declined")
    ):
        return _Verdict(
            "failed",
            "internal",
            CliError(
                "internal",
                f"ticketctl refused the {what} call itself (a ticket-create bug); "
                "nothing was written",
            ),
        )
    return _Verdict("failed", "lower_failed", _lower_failed(what, err), attempt)


def _result_key(data: Mapping[str, Any]) -> tuple[str, bool, str, str | None] | None:
    """``(key, reused, url, attempt_id)`` of a landed create, or ``None`` when the key or the
    http(s) URL is unusable."""
    result = data["result"]
    if result not in ("ok", "unchanged"):
        return None
    key = _ticket_key_or_none(data.get("key"))
    url = _url(data.get("url"))
    if key is None or url is None:
        # The ticket may exist but its key or URL is not usable: the caller treats it as unknown.
        return None
    attempt = data.get("attempt_id")
    return (
        key,
        data.get("reused") is True or result == "unchanged",
        url,
        attempt if isinstance(attempt, str) and re.fullmatch(_ATTEMPT_ID, attempt) else None,
    )


# --- the client -------------------------------------------------------------------------


class Client:
    """Calls ``ticketctl`` by ``program`` (a name looked up on ``env``'s ``PATH``, or a path).

    ``env`` is the complete environment of every call (see ``build_env``); the client never
    reads the process environment. ``config`` is ticketctl's own config file (``--config``).
    """

    def __init__(
        self,
        env: Mapping[str, str],
        *,
        program: str = "ticketctl",
        config: Path | str | None = None,
        timeout: float = CALL_TIMEOUT,
        write_timeout: float = WRITE_TIMEOUT,
        max_output: int = MAX_CALL_OUTPUT,
    ) -> None:
        self._env = dict(env)
        self._program = program
        self._config = None if config is None else _path(config, "the ticketctl config path")
        self._timeout = timeout
        self._write_timeout = write_timeout
        self._max_output = max_output

    # -- plumbing

    def _call(
        self,
        args: Sequence[str],
        required: Sequence[str] = (),
        *,
        write: bool = False,
        timeout: float | None = None,
    ) -> _Reply:
        result = gateway.run(
            [self._program, *args],
            env=self._env,
            timeout=timeout
            if timeout is not None
            else (self._write_timeout if write else self._timeout),
            max_output=self._max_output,
        )
        return _read_reply(result, required)

    def _scope(self, site: str | None) -> list[str]:
        out: list[str] = []
        if self._config is not None:
            out.append(_flag("config", self._config))
        if site is not None:
            out.append(_flag("site", _site(site)))
        return out

    def _read(
        self,
        args: Sequence[str],
        what: str,
        required: Sequence[str],
        *,
        none_on_10: bool = False,
        timeout: float | None = None,
    ) -> Mapping[str, Any] | None:
        reply = self._call(args, required, timeout=timeout)
        if reply.status == "ok" and reply.data is not None:
            return reply.data
        if none_on_10 and reply.status in ("error", "broken") and reply.exit == 10:
            # Exit 10 is "does not exist" whatever the body (an empty or unreadable one too).
            return None
        raise _read_failure(reply, what)

    # -- reads

    def sites_resolve(self, project: str) -> str:
        """The site ``<PROJECT>-1`` resolves to (offline: ticketctl's own rules, including the
        only-site rule). Exit 21 is ``ambiguous`` with the site names."""
        if re.fullmatch(grammars.PROJECT, project) is None:
            raise usage_error("invalid_argument", "--project does not match the project grammar")
        args = ["sites", "resolve", f"{project}-{PLACEHOLDER_NUMBER}", "--json", *self._scope(None)]
        reply = self._call(args, ["site"])
        if reply.exit == 21 and reply.status in ("error", "broken"):
            # Exit 21 is ambiguity even when the body is unreadable; only site names are kept.
            sites = [c for c in _candidates(reply.err) if re.fullmatch(grammars.SITE, c)]
            raise CliError(
                "ambiguous",
                "several sites match the project: pass --site",
                details={"candidates": sites},
            )
        if reply.status != "ok" or reply.data is None:
            raise _read_failure(reply, "sites resolve")
        site = reply.data["site"]
        if not isinstance(site, str) or re.fullmatch(grammars.SITE, site) is None:
            raise _lower_failed("sites resolve", None)
        return site

    def get(
        self,
        key: str,
        *,
        site: str | None,
        fields: Sequence[str] = _FIELDS,
        timeout: float | None = None,
    ) -> Ticket | None:
        """One ticket (``get KEY --fields ...``); ``None`` when ticketctl says it does not exist.

        ``timeout`` shortens this call's budget (a caller that shares one budget over several
        reads passes what is left)."""
        _key(key)
        if not fields or any(f not in _FIELDS for f in fields):
            raise _internal("the field list")
        args = ["get", key, "--json", *self._scope(site), _flag("fields", ",".join(fields))]
        data = self._read(args, "get", ["tickets"], none_on_10=True, timeout=timeout)
        if data is None:
            return None
        try:
            tickets = [_ticket(t) for t in _list_of(data, "tickets")]
        except _Bad:
            raise _lower_failed("get", None) from None
        for t in tickets:
            if t.key == key:
                return t
        raise _lower_failed("get", None)

    def search(
        self,
        *,
        project: str,
        site: str | None,
        text_file: Path | str | None = None,
        types: Sequence[str] = (),
        limit: int = 10,
        status_categories: Sequence[str] = ("new", "indeterminate"),
    ) -> SearchResult:
        """``search --project P ...``: a phrase travels in ``text_file``, never in argv.

        ``types`` are issue type names (the type grammar), ORed by ticketctl; both filters are
        optional, so ``types=("Epic",)`` alone lists a project's epics.
        """
        _full(grammars.PROJECT, project, "the project")
        if not 1 <= limit <= grammars.LIMIT_MAX or any(
            c not in _STATUS_CATEGORIES for c in status_categories
        ):
            raise _internal("the search options")
        if any(not slot.valid_type_name(t) for t in types):
            raise _internal("the search type")
        args = [
            "search",
            "--json",
            *self._scope(site),
            _flag("project", project),
            *[_flag("status-category", c) for c in status_categories],
            *[_flag("type", t) for t in types],
            *(
                [_flag("text-file", _path(text_file, "the search text path"))]
                if text_file is not None
                else []
            ),
            _flag("limit", str(limit)),
            _flag("fields", "key,title,status"),
        ]
        data = self._read(args, "search", ["tickets", "truncated"])
        assert data is not None
        try:
            rows = tuple(_search_row(t) for t in _list_of(data, "tickets"))
        except _Bad:
            raise _lower_failed("search", None) from None
        return SearchResult(rows, data["truncated"] is True)

    def sprints_list(
        self,
        *,
        site: str | None,
        project: str | None = None,
        state: str | None = None,
        board: str | None = None,
        limit: int | None = None,
    ) -> tuple[Sprint, ...]:
        """``sprints list``; the caller passes ``limit=500`` when it needs every future sprint.

        ticketctl gives no truncation flag for this list, so a result with ``len(result) ==
        limit`` may have been cut off; a caller that needs every row must treat that as possibly
        truncated.
        """
        args = ["sprints", "list", "--json", *self._scope(site)]
        if project is not None:
            args.append(_flag("project", _full(grammars.PROJECT, project, "the project")))
        if state is not None:
            if state not in _SPRINT_STATES:
                raise _internal("the sprint state")
            args.append(_flag("state", state))
        if board is not None:
            args.append(_flag("board", _board(board)))
        if limit is not None:
            if not 1 <= limit <= grammars.LIMIT_MAX:
                raise _internal("the sprint limit")
            args.append(_flag("limit", str(limit)))
        data = self._read(args, "sprints list", ["sprints"])
        assert data is not None
        try:
            return tuple(_sprint(s) for s in _list_of(data, "sprints"))
        except _Bad:
            raise _lower_failed("sprints list", None) from None

    def sprints_show(
        self, sprint_id: int, *, site: str | None, project: str | None = None
    ) -> Sprint | None:
        """``sprints show ID``; ``None`` when ticketctl says it does not exist."""
        args = ["sprints", "show", str(_sprint_id(sprint_id)), "--json", *self._scope(site)]
        if project is not None:
            args.append(_flag("project", _full(grammars.PROJECT, project, "the project")))
        data = self._read(args, "sprints show", ["sprint"], none_on_10=True)
        if data is None:
            return None
        try:
            return _sprint(data["sprint"])
        except _Bad:
            raise _lower_failed("sprints show", None) from None

    def validate_probe(self, *, site: str | None = None) -> ProbeReport:
        """``validate --probe``: authenticates and checks the field mappings and named queries.
        Problems are data (exit 0); a failure of the call is a ``CliError``."""
        args = ["validate", "--probe", "--json", *self._scope(site)]
        data = self._read(args, "validate --probe", ["valid", "probe", "warnings", "sites"])
        assert data is not None
        problems: list[ProbeProblem] = []
        bad: list[tuple[str, str]] = []
        try:
            if data["probe"] is not True:
                raise _Bad
            for raw in _list_of(data, "sites"):
                if not isinstance(raw, Mapping) or not isinstance(raw.get("site"), str):  # pyright: ignore[reportUnknownMemberType]
                    raise _Bad
                name = _clean(raw["site"], 64)  # pyright: ignore[reportUnknownArgumentType]
                for p in _opt_list(raw, "problems"):  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                    if not isinstance(p, Mapping) or not isinstance(p.get("problem"), str):  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                        raise _Bad
                    problems.append(
                        ProbeProblem(
                            name, _opt_text(p.get("logical"), 64), _clean(p["problem"], 64)
                        )
                    )  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
                for q in _opt_list(raw, "queries"):  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                    if not isinstance(q, Mapping) or not isinstance(q.get("name"), str):  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                        raise _Bad
                    if q.get("valid") is not True:  # pyright: ignore[reportUnknownMemberType]
                        bad.append((name, _clean(q["name"], 64)))  # pyright: ignore[reportUnknownArgumentType]
            warnings = tuple(
                _clean(w, 512) for w in _list_of(data, "warnings") if isinstance(w, str)
            )
        except _Bad:
            raise _lower_failed("validate --probe", None) from None
        return ProbeReport(tuple(problems), tuple(bad), warnings)

    # -- create

    def _create_args(
        self, req: CreateRequest, mode: Literal["--dry-run", "--yes"], *, need_key: bool
    ) -> list[str]:
        args = [
            "create",
            mode,
            "--json",
            *self._scope(req.site),
            _flag("actor", _actor(req.actor)),
            _flag("project", _full(grammars.PROJECT, req.project, "the project")),
        ]
        if req.type is not None:
            if not slot.valid_type_name(req.type):
                raise _internal("the issue type")
            args.append(_flag("type", req.type))
        if req.title_file is not None:
            args.append(_flag("title-file", _path(req.title_file, "the title file path")))
        if req.body_file is not None:
            args.append(_flag("body-file", _path(req.body_file, "the body file path")))
        if req.parent is not None:
            args.append(_flag("parent", _full(slot.PARENT_PATTERN, req.parent, "the parent")))
        if req.assign is not None:
            args.append(_flag("assign", _full(slot.ASSIGNEE_PATTERN, req.assign, "the assignee")))
        for label in req.labels:
            args.append(_flag("label", _full(slot.LABEL_PATTERN, label, "a label")))
        for name, path in req.set_files:
            _full(slot.FIELD_NAME_PATTERN, name, "a field name")
            if slot.check_field_name(name) is not None:
                raise _internal("a field name")
            args.append(_flag("set", f"{name}=@{_path(path, 'a field file path')}"))
        if req.dedupe_key is not None:
            key = _full(_DEDUPE_KEY, req.dedupe_key, "the dedupe key", limit=128)
            if key.startswith("-"):
                raise _internal("the dedupe key")
            args.append(_flag("dedupe-key", key))
        elif need_key:
            raise _internal("the dedupe key")
        return args

    def create_plan(self, req: CreateRequest) -> CreatePlan:
        """``create --dry-run``: the screen state, or a ``CliError`` for an answer that is not a
        screen (exit 21 ``ambiguous``, exit 12 ``lower_failed`` or ``tool_missing``).

        A request with no title, body or key is the form probe of Prefetch; with ``type`` set to
        ``PROBE_TYPE`` ticketctl answers with the valid types as candidates.
        """
        reply = self._call(
            self._create_args(req, "--dry-run", need_key=False),
            ["action", "steps", "changes", "warnings", "plan_sha256", "dedupe_key", "dedupe_match"],
        )
        if reply.status == "ok" and reply.data is not None:
            try:
                plan = _plan(
                    reply.data,
                    need_description=True,
                    action="create",
                    dedupe_key=req.dedupe_key,
                )
            except _Bad:
                raise _lower_failed("create --dry-run", None) from None
            if plan.steps:
                return CreatePlan("ready", plan=plan)
            if plan.dedupe_match is None:
                raise _lower_failed("create --dry-run", None)
            return CreatePlan(
                "already_created", plan=plan, existing_key=_ticket_key_or_none(plan.dedupe_match)
            )
        err = reply.err
        if reply.status == "error" and err is not None:
            if reply.exit == 20 and err.code == "already_exists":
                return CreatePlan(
                    "already_created",
                    existing_key=_ticket_key_or_none(err.details.get("existing_key")),
                )
            if (
                reply.exit in (22, 10)
                or (reply.exit == 2 and err.reason == "invalid_combination")
                or (reply.exit == 21 and err.code == "ambiguous_field")
            ):
                return CreatePlan("blocked", blocked=_blocked(err))
        raise _read_failure(reply, "create --dry-run")

    def create_write(
        self,
        req: CreateRequest,
        *,
        expect_plan: str,
        decision_ids: Sequence[str] = (),
        override_escalation: bool = False,
    ) -> CreateWrite:
        """``create --yes --expect-plan HASH``: the mapped answer (never raises for an answer).

        The caller records the attempt before this call and the outcome after it. A ``CliError``
        is raised only for a request that fails its grammar, before anything is sent.
        """
        args = self._create_args(req, "--yes", need_key=True)
        args.append(_flag("expect-plan", _plan_hash(expect_plan)))
        args.extend(_decision_ids(decision_ids))
        if override_escalation:
            args.append(_flag("override-escalation", "ticketctl"))
        reply = self._call(args, ["result", "key"], write=True)
        if reply.status == "ok" and reply.data is not None:
            landed = _result_key(reply.data)
            if landed is None:
                return CreateWrite(
                    "unknown", "outcome_unknown", error=_unknown_error(), exit_code=reply.exit
                )
            key, reused, url, attempt = landed
            kind: WriteKind = "reused" if reused else "created"
            return CreateWrite(
                kind, kind, key=key, url=url, ticketctl_attempt_id=attempt, exit_code=reply.exit
            )
        v = _verdict(reply, action="create")
        return CreateWrite(
            v.outcome,
            v.kind,
            ticketctl_attempt_id=v.attempt_id,
            existing_key=v.existing_key,
            blocked=v.blocked,
            escalation=v.escalation,
            error=v.error,
            exit_code=reply.exit,
        )

    # -- link add

    def _link_args(
        self,
        mode: str,
        key: str,
        link_type: str,
        direction: str,
        other: str,
        site: str | None,
        actor: str,
    ) -> list[str]:
        """``link add KEY --type=T --direction=D --other=KEY2``: every model-derived value in the
        attached form after its grammar check; none begins with a dash."""
        if not slot.valid_type_name(link_type):
            raise _internal("the link type")
        if direction not in slot.LINK_DIRECTIONS:
            raise _internal("the link direction")
        return [
            "link",
            "add",
            _key(key),
            mode,
            "--json",
            *self._scope(site),
            _flag("type", link_type),
            _flag("direction", direction),
            _flag("other", _full(slot.PARENT_PATTERN, other, "the other ticket key")),
            _flag("actor", _actor(actor)),
        ]

    def link_add_plan(
        self,
        key: str,
        *,
        link_type: str,
        direction: str,
        other: str,
        site: str | None,
        actor: str,
    ) -> LinkPlan:
        """``link add KEY ... --dry-run``; an empty ``steps`` means the link exists (unchanged).

        An unknown or ambiguous type or a link to the ticket itself is exit 22 (a ``CliError``
        that carries the known type names as ``candidates``); every other failure is the usual
        read failure. The caller checks the plan against the draft before anything is sent.
        """
        args = self._link_args("--dry-run", key, link_type, direction, other, site, actor)
        reply = self._call(args, ["action", "steps", "changes", "warnings", "plan_sha256"])
        if reply.status == "error" and reply.exit == 22 and reply.err is not None:
            err = _lower_failed("link add --dry-run", reply.err)
            candidates = _candidates(reply.err)
            if candidates:
                err.details = {**err.details, "candidates": candidates}
            raise err
        if reply.status != "ok" or reply.data is None:
            raise _read_failure(reply, "link add --dry-run")
        try:
            plan = _plan(reply.data, need_description=False, action="link_add")
        except _Bad:
            raise _lower_failed("link add --dry-run", None) from None
        phrase: str | None = None
        for change in plan.changes:
            if change.name == "links" and isinstance(change.to, str):
                phrase = _clean(change.to, 512)
        return LinkPlan(plan, phrase)

    def link_add_write(
        self,
        key: str,
        *,
        link_type: str,
        direction: str,
        other: str,
        site: str | None,
        actor: str,
        expect_plan: str,
        decision_ids: Sequence[str] = (),
        override_escalation: bool = False,
    ) -> LinkWrite:
        """``link add KEY ... --yes --expect-plan HASH``: the mapped answer. ``--yes`` is added
        here only: no caller passes it through, and the human's answer to the screen is what the
        call stands on. Never ``link remove``: no method of this client builds it."""
        args = self._link_args("--yes", key, link_type, direction, other, site, actor)
        args.append(_flag("expect-plan", _plan_hash(expect_plan)))
        args.extend(_decision_ids(decision_ids))
        if override_escalation:
            args.append(_flag("override-escalation", "ticketctl"))
        reply = self._call(args, ["result"], write=True)
        if reply.status == "ok" and reply.data is not None:
            if reply.data["result"] in ("ok", "unchanged"):
                return LinkWrite("done", "created")
            return LinkWrite("unknown", "unknown", error=_unknown_error())
        v = _verdict(reply, action="link")
        step: Literal["failed", "stale", "escalated", "unknown"] = "failed"
        if v.outcome == "unknown":
            step = "unknown"
        elif v.kind == "stale_ticket":
            step = "stale"
        elif v.kind == "escalated":
            step = "escalated"
        return LinkWrite(step, v.kind, v.attempt_id, v.escalation, v.error)

    # -- sprint add

    def _sprint_args(
        self, mode: str, key: str, sprint_id: int, site: str | None, board: str | None, actor: str
    ) -> list[str]:
        args = [
            "sprint",
            "add",
            _key(key),
            mode,
            "--json",
            _flag("sprint", str(_sprint_id(sprint_id))),
            *self._scope(site),
        ]
        if board is not None:
            args.append(_flag("board", _board(board)))
        args.append(_flag("actor", _actor(actor)))
        return args

    def sprint_add_plan(
        self, key: str, *, sprint_id: int, site: str | None, actor: str, board: str | None = None
    ) -> Plan:
        """``sprint add KEY --sprint ID --dry-run``; an empty ``steps`` means already in it."""
        args = self._sprint_args("--dry-run", key, sprint_id, site, board, actor)
        reply = self._call(args, ["action", "steps", "changes", "warnings", "plan_sha256"])
        if (
            reply.status == "error"
            and reply.exit == 20
            and reply.err is not None
            and reply.err.code == "sprint_closed"
        ):
            raise CliError("refused", "the sprint is closed", reason="sprint_closed")
        if reply.status != "ok" or reply.data is None:
            raise _read_failure(reply, "sprint add --dry-run")
        data = reply.data
        try:
            return _plan(data, need_description=False, action="sprint_add")
        except _Bad:
            raise _lower_failed("sprint add --dry-run", None) from None

    def sprint_add_write(
        self,
        key: str,
        *,
        sprint_id: int,
        site: str | None,
        actor: str,
        expect_plan: str,
        board: str | None = None,
        decision_ids: Sequence[str] = (),
        override_escalation: bool = False,
    ) -> SprintWrite:
        """``sprint add KEY --yes --expect-plan HASH``: the mapped answer."""
        args = self._sprint_args("--yes", key, sprint_id, site, board, actor)
        args.append(_flag("expect-plan", _plan_hash(expect_plan)))
        args.extend(_decision_ids(decision_ids))
        if override_escalation:
            args.append(_flag("override-escalation", "ticketctl"))
        reply = self._call(args, ["result"], write=True)
        if reply.status == "ok" and reply.data is not None:
            if reply.data["result"] in ("ok", "unchanged"):
                return SprintWrite("done", "created")
            return SprintWrite("unknown", "unknown", error=_unknown_error())
        v = _verdict(reply, action="sprint")
        step: Literal["failed", "stale", "escalated", "unknown"] = "failed"
        if v.outcome == "unknown":
            step = "unknown"
        elif v.kind == "stale_ticket":
            step = "stale"
        elif v.kind == "escalated":
            step = "escalated"
        return SprintWrite(step, v.kind, v.attempt_id, v.escalation, v.error)


def sites_resolve(
    config: Config, env: Mapping[str, str], project: str, *, program: str = "ticketctl"
) -> str:
    """The site ``project`` resolves to: the shape of ``resolve.py``'s ``_ticketctl_sites_resolve``
    (config, env, project in; site out; ``CliError`` for exit 21 and lower failures).

    ``env`` is the complete environment of the call; the caller builds it.
    """
    return Client(env, program=program, config=config.ticketctl_config).sites_resolve(project)
