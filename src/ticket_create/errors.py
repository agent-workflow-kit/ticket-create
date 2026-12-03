"""The exit-code table and the error envelope (interface: Exit codes, Output by exit code).

Every failure the command line reports is a ``CliError``. The constructor checks it
against the closed tables of the interface, so a wrong code, a missing ``reason`` or an
unlisted ``details`` key is a programming error found by a test, never a surprise at
a caller. ``envelope`` builds the ``--json`` document of ``schemas/cli/error.json``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .config import ConfigError

# code -> exit code (interface: Exit codes). Exit 2 serves two codes, 12 serves eight.
EXIT_CODES: Mapping[str, int] = {
    "internal": 1,
    "usage": 2,
    "invalid_config": 2,
    "draft_not_found": 10,
    "vetoed": 11,
    "tool_missing": 12,
    "tool_too_old": 12,
    "skill_not_found": 12,
    "unavailable": 12,
    "lower_failed": 12,
    "outcome_unknown": 12,
    "partial": 12,
    "schema_newer": 12,
    "needs_human": 13,
    "escalated": 13,
    "session_exited_unreported": 14,
    "session_killed": 15,
    "session_timeout": 16,
    "session_lost": 17,
    "session_failed": 18,
    "refused": 20,
    "ambiguous_draft": 21,
    "ambiguous": 21,
    "artifact_missing": 22,
    "artifact_invalid": 22,
    "invalid_ticket_input": 22,
    "missing_required_fields": 22,
}

# The reasons of the interface's Exit codes table, per code. Exit 2, 20 and 22 always carry one.
REASONS: Mapping[str, frozenset[str]] = {
    "usage": frozenset(
        {
            "stdin_conflict",
            "invalid_combination",
            "missing_seed",
            "human_only",
            "invalid_argument",
            "missing_option",
            "no_terminal",
            "tui_missing",
        }
    ),
    "invalid_config": frozenset({"invalid_config"}),
    "internal": frozenset({"input_changed"}),
    "unavailable": frozenset({"locked"}),
    "refused": frozenset(
        {
            "declined",
            "draft_not_ready",
            "draft_not_resumable",
            "already_created",
            "live",
            "sprint_closed",
            "no_sprint",
            "attempt_recorded",
            "retained",
        }
    ),
    "artifact_missing": frozenset({"artifact_missing"}),
    "artifact_invalid": frozenset({"artifact_invalid"}),
    "invalid_ticket_input": frozenset({"invalid_ticket_input"}),
    "missing_required_fields": frozenset({"missing_required_fields"}),
}

# The closed keys of ``details`` (interface: Exit codes).
DETAILS_KEYS = frozenset(
    {
        "candidates",
        "required_fields",
        "existing_key",
        "plan",
        "attempt",
        "lower_error",
        "hook",
        "hook_stderr",
        "key",
        "step",
        "tool",
        "minimum",
        "found",
        "install",
        "config_key",
    }
)

Sanitizer = Callable[[str], str]

MAX_CANDIDATES = 200  # schemas/defs.json: error_details.candidates maxItems
MAX_MESSAGE = 4096  # schemas/defs.json: error_body.message maxLength

# Codes a caller may fix by trying again (interface: Exit codes, "retry later" and
# "run create again (same key)").
RETRYABLE = frozenset({"unavailable", "outcome_unknown"})

# details members that are plain strings, with the schema's maxLength (None: no cap here).
_STRING_DETAILS: Mapping[str, int | None] = {
    "config_key": 256,
    "hook_stderr": 4096,
    "minimum": 64,
    "install": 256,
    "existing_key": None,
    "key": None,
    "hook": None,
    "step": None,
}
_MAPPING_DETAILS = frozenset({"plan", "attempt", "lower_error"})
_TOOLS = frozenset({"ticketctl", "agent-spawn", "claude-session", "wtctl", "termctl"})
_KEY_DETAILS = frozenset({"existing_key", "key"})
# schemas/defs.json: ticket_key pattern "^[A-Z][A-Z0-9_]*-[0-9]+$" (full match, maxLength 160).
# Not ``$``: it would also match before a trailing newline.
_TICKET_KEY = r"[A-Z][A-Z0-9_]*-[0-9]+"
MAX_TICKET_KEY = 160
MAX_CANDIDATE = 256  # schemas/defs.json: error_details.candidates items maxLength
MAX_FOUND = 64


def _is_required_field(item: Any) -> bool:
    """One ``required_field`` of ``schemas/defs.json``: name, kind, optional allowed_values."""
    if not isinstance(item, Mapping) or not {"name", "kind"} <= item.keys():
        return False
    if not item.keys() <= {"name", "kind", "allowed_values"}:
        return False
    if not (isinstance(item["name"], str) and len(item["name"]) <= 100):
        return False
    if not (isinstance(item["kind"], str) and len(item["kind"]) <= 64):
        return False
    allowed = item.get("allowed_values")
    if allowed is None:
        return True
    return (
        isinstance(allowed, list | tuple)
        and len(allowed) <= 200
        and all(isinstance(v, str) and len(v) <= 256 for v in allowed)
    )


def _check_details(details: Mapping[str, Any]) -> None:
    """The value types of ``schemas/defs.json`` ``error_details`` (a programming error if wrong)."""
    for key, value in details.items():
        if key == "candidates" or key == "required_fields":
            ok = isinstance(value, list | tuple) and len(value) <= MAX_CANDIDATES
            if ok and key == "candidates":
                ok = all(isinstance(v, str) for v in value)
            elif ok:
                ok = all(_is_required_field(v) for v in value)
        elif key in _STRING_DETAILS:
            ok = isinstance(value, str)
            if ok and key in _KEY_DETAILS:
                ok = len(value) <= MAX_TICKET_KEY and re.fullmatch(_TICKET_KEY, value) is not None
        elif key in _MAPPING_DETAILS:
            ok = isinstance(value, Mapping)
        elif key == "found":
            ok = value is None or isinstance(value, str)
        else:  # tool
            ok = isinstance(value, str) and value in _TOOLS
        if not ok:
            raise ValueError(f"details[{key!r}] has a value the schema does not allow")


class CliError(Exception):
    """A failure with its exit code, error code, reason and closed ``details``.

    ``message`` is shown to the human and, as untrusted text, printed through the
    sanitizer. ``result`` is the result object of an exit that adopted a run or built a
    plan: with ``--json`` it is printed with this error as its ``error`` member. ``text`` is the
    human output such an exit prints on stdout before the error line (a dry-run's facts).
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
        draft_id: str | None = None,
        retryable: bool | None = None,
        outcome_unknown: bool | None = None,
        result: Mapping[str, Any] | None = None,
        text: str = "",
    ) -> None:
        if code not in EXIT_CODES:
            raise ValueError(f"unknown error code {code!r}")
        exit_code = EXIT_CODES[code]
        allowed = REASONS.get(code, frozenset())
        if reason is not None and reason not in allowed:
            raise ValueError(f"reason {reason!r} is not allowed for code {code!r}")
        if reason is None and exit_code in (2, 20, 22):
            raise ValueError(f"code {code!r} (exit {exit_code}) needs a reason")
        extra = set(details or {}) - DETAILS_KEYS
        if extra:
            raise ValueError(f"details keys outside the closed list: {sorted(extra)}")
        _check_details(details or {})
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.message = message
        self.reason = reason
        self.details: dict[str, Any] = dict(details or {})
        if "candidates" in self.details:
            self.details["candidates"] = list(self.details["candidates"])
        self.draft_id = draft_id
        self.retryable = code in RETRYABLE if retryable is None else retryable
        self.outcome_unknown = (
            code == "outcome_unknown" if outcome_unknown is None else outcome_unknown
        )
        self.result = dict(result) if result is not None else None
        self.text = text


def usage_error(reason: str, message: str, **kwargs: Any) -> CliError:
    """Exit 2 ``usage`` with one of its closed reasons."""
    return CliError("usage", message, reason=reason, **kwargs)


def invalid_argument(message: str) -> CliError:
    return usage_error("invalid_argument", message)


def from_config_error(exc: ConfigError) -> CliError:
    """Exit 2 ``invalid_config``; the message names the key, never a value (config.py)."""
    return CliError(
        "invalid_config",
        f"{exc.config_key}: {exc.message}",
        reason="invalid_config",
        details={"config_key": exc.config_key},
    )


def internal_error(exc: BaseException) -> CliError:
    """Exit 1 for a bug: the exception type only, never its text (it may hold a value)."""
    return CliError("internal", f"internal error ({type(exc).__name__})")


def not_found(draft_id: str | None = None) -> CliError:
    return CliError("draft_not_found", "no such draft", draft_id=draft_id)


def ambiguous_draft(candidates: Sequence[str]) -> CliError:
    """Exit 21 with the candidate draft ids (sorted, at most ``MAX_CANDIDATES``)."""
    return CliError(
        "ambiguous_draft",
        "the draft id prefix matches several drafts",
        details={"candidates": sorted(candidates)[:MAX_CANDIDATES]},
    )


def error_body(err: CliError, sanitize: Sanitizer) -> dict[str, Any]:
    """The ``error`` member (``schemas/defs.json`` ``error_body``); ``sanitize`` cleans text."""
    return {
        "code": err.code,
        "message": sanitize(err.message)[:MAX_MESSAGE],
        "reason": err.reason,
        "retryable": err.retryable,
        "outcome_unknown": err.outcome_unknown,
        "draft_id": err.draft_id,
        "details": _clean_details(err.details, sanitize),
    }


def _clean_details(details: Mapping[str, Any], sanitize: Sanitizer) -> dict[str, Any]:
    """Sanitize ``details``, then cut strings to the schema caps (the cap counts what is sent)."""
    out: dict[str, Any] = {}
    for key, value in details.items():
        value = clean(value, sanitize)
        if key == "candidates":
            value = [v[:MAX_CANDIDATE] for v in value]
        elif key == "found" and isinstance(value, str):
            value = value[:MAX_FOUND]
        elif _STRING_DETAILS.get(key) is not None:
            value = value[: _STRING_DETAILS[key]]
        out[key] = value
    return out


def clean(value: Any, sanitize: Sanitizer) -> Any:
    """Sanitize every string inside a value, dict keys included (idempotent)."""
    if isinstance(value, str):
        return sanitize(value)
    if isinstance(value, list | tuple):
        return [clean(v, sanitize) for v in value]
    if isinstance(value, Mapping):
        return {
            (sanitize(k) if isinstance(k, str) else k): clean(v, sanitize) for k, v in value.items()
        }
    return value


def envelope(err: CliError, sanitize: Sanitizer) -> dict[str, Any]:
    """The ``--json`` failure document: the result object with ``error`` or the bare envelope."""
    body = error_body(err, sanitize)
    if err.result is not None:
        return {**clean(err.result, sanitize), "error": body}
    return {"error": body}
