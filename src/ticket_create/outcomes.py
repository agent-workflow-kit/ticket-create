"""The Session outcomes table: what a finished run does to a draft (docs/interface.md).

Public API:

    classify(result, *, headless)          the table row of a launch result  -> Outcome
    read_content(run, ...)                 the frozen artifact, read and validated
                                           -> transitions.ArtifactContent | Outcome
    settle(conn, draft_id, result, ...)    classify, read, and apply T5, T6, T2 or T4 in one
                                           transaction, then tear down  -> Settled
    record_launch(conn, draft_id, ...)     T3: a new run token (and origin) before a launch
    teardown(spawn, agent_id, ...)         ``agent-spawn teardown`` -> bool

Everything here treats the run and the artifact as hostile model output. A failure is a closed
:class:`drafts.Failure` (``code``, ``outcome`` and ``detail`` from fixed lists) and never holds
model text; the one place model text appears is ``Outcome.text``, which is sanitized, cut and
meant for the human's terminal only (never ``failure``, the audit or the log).

A run never destroys a stored valid artifact: when the row already holds one, every failing
run leaves it ``ready`` with ``failure`` set (T6). A run that may exist but could not be read
(``LaunchError.no_run`` false) writes nothing and is an ``orphan``; only a genuine pre-run
error deletes a new draft (T2).

``ArtifactContent`` is built from the raw artifact JSON: ``labels`` is ``None`` when the key was
omitted, and numbers in ``fields`` are stored as their canonical decimal text
(``slot.canonical_number``), because a draft's JSON columns cannot hold a ``Decimal``.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Final, Literal

from . import artifact, drafts, slot, transitions
from .drafts import Failure
from .errors import CliError
from .gate import AgentSpawn
from .sanitize import sanitize
from .session import Launched, LaunchError, Run

__all__ = [
    "Outcome",
    "Settled",
    "classify",
    "read_content",
    "record_launch",
    "settle",
    "teardown",
]

TEARDOWN_TIMEOUT: Final = 120.0
TEARDOWN_OUTPUT: Final = 64 * 1024
TEXT_CAP: Final = 256
_EXIT_BY_OUTCOME: Final = {"killed": 15, "timeout": 16, "lost": 17, "failed": 18}
_ERROR_BY_OUTCOME: Final = {
    "killed": "session_killed",
    "timeout": "session_timeout",
    "lost": "session_lost",
    "failed": "session_failed",
}
Action = Literal["store", "fail", "abandon", "pre_run", "orphan"]


@dataclass(frozen=True)
class Outcome:
    """One row of the Session outcomes table, typed.

    ``status`` is the draft status when no artifact is stored (``ready`` for a valid artifact,
    ``failed``, ``abandoned``, ``deleted`` for a pre-run error of a new draft and ``drafting``
    for an orphan). ``exit_code`` is ticket-create's exit. ``error_code`` and ``reason`` build
    the ``CliError`` (see :meth:`error`). ``failure`` is what T6 stores (also set for an
    abandoned row, because a draft with a stored artifact needs it). ``read_artifact`` says the
    frozen artifact must still be read. ``hint`` is ``never_started`` for an interactive exit 14
    before any work (a wrong skill name). ``text`` is sanitized display text, never stored.
    """

    action: Action
    status: str
    exit_code: int
    error_code: str | None = None
    reason: str | None = None
    failure: Failure | None = None
    read_artifact: bool = False
    teardown: bool = False
    hint: str | None = None
    text: str | None = None
    agent_id: str | None = None
    message: str | None = None
    details: Mapping[str, Any] | None = None

    def error(self) -> CliError | None:
        """The error the command exits with, or ``None`` for a stored artifact."""
        if self.error_code is None:
            return None
        message = (
            self.message
            or self.text
            or _MESSAGES.get(self.error_code, "the draft session did not finish")
        )
        return CliError(self.error_code, message, reason=self.reason, details=self.details)


_IMPLICIT_MESSAGE: Final = "the session did not report"
_MESSAGES: Final = {
    "artifact_missing": "the session did not leave a draft; continue with draft --continue",
    "artifact_invalid": "the session's draft is not valid; continue with draft --continue",
    "session_exited_unreported": "the session ended without a report",
    "needs_human": "the session asked for a human",
    "session_killed": "the session was killed",
    "session_timeout": "the session timed out",
    "session_lost": "the session was lost",
    "session_failed": "the session failed",
}


@dataclass(frozen=True)
class Settled:
    """What :func:`settle` did. ``warnings`` holds closed codes (``teardown_failed``)."""

    outcome: Outcome
    applied: transitions.Applied | None
    warnings: tuple[str, ...] = ()


# --- classify -----------------------------------------------------------------------------


def _text(value: object) -> str | None:
    return sanitize(value)[:TEXT_CAP] if isinstance(value, str) and value else None


def _artifact_failure(code: str, detail: str | None, message: str | None = None) -> Outcome:
    if code not in ("artifact_missing", "artifact_invalid"):
        code = "artifact_invalid"
    if detail not in drafts.FAILURE_DETAILS:
        detail = "schema"
    return Outcome(
        "fail", "failed", 22, code, code, Failure(code, "done", detail), text=_text(message)
    )


def _classify_done(run: Run) -> Outcome:
    report = run.report
    if report is not None and report.implicit:
        return Outcome(
            "fail", "failed", 22, "artifact_missing", "artifact_missing",
            Failure("implicit_done", "done"), message=_IMPLICIT_MESSAGE,
        )  # fmt: skip
    if report is None or report.artifact is None:
        return _artifact_failure("artifact_missing", "frozen_file")
    if report.status != "done":
        return _artifact_failure("artifact_invalid", "frozen_file")
    return Outcome("store", "ready", 0, read_artifact=True, teardown=True)


def classify(result: Launched | LaunchError, *, headless: bool) -> Outcome:
    """The row of the Session outcomes table for a launch result (see the module docstring)."""
    if isinstance(result, LaunchError):
        if result.no_run:
            return Outcome(
                "pre_run", "deleted", result.exit_code, result.code, result.reason,
                agent_id=result.agent_id, message=result.message, details=dict(result.details),
            )  # fmt: skip
        return Outcome(
            "orphan", "drafting", result.exit_code, result.code, result.reason,
            agent_id=result.agent_id, message=result.message, details=dict(result.details),
        )  # fmt: skip
    run = result.run
    name = run.outcome
    if name == "done":
        return _with_agent(_classify_done(run), result.agent_id)
    if name == "exited-unreported":
        failure = Failure("no_report", name)
        if headless:
            out = Outcome("fail", "failed", 14, "session_exited_unreported", None, failure)
        else:
            hint = None if run.first_working_at else "never_started"
            out = Outcome(
                "abandon", "abandoned", 14, "session_exited_unreported", None, failure, hint=hint
            )  # fmt: skip
        return _with_agent(out, result.agent_id)
    if name in ("blocked", "needs-input"):
        reason = run.report.reason if run.report is not None else None
        out = Outcome(
            "fail", "failed", 13, "needs_human", None, Failure("needs_human", name),
            text=_text(reason),
        )  # fmt: skip
        return _with_agent(out, result.agent_id)
    if name in _EXIT_BY_OUTCOME:
        out = Outcome(
            "fail", "failed", _EXIT_BY_OUTCOME[name], _ERROR_BY_OUTCOME[name], None,
            Failure("outcome", name),
        )  # fmt: skip
        return _with_agent(out, result.agent_id)
    # A launch-phase outcome of a session-phase run is not in the table: fail it, conservatively.
    out = Outcome("fail", "failed", 12, "lower_failed", None, Failure("outcome", name))
    return _with_agent(out, result.agent_id)


def _with_agent(out: Outcome, agent_id: str) -> Outcome:
    return replace(out, agent_id=agent_id)


# --- the artifact -------------------------------------------------------------------------


def _field_value(value: object) -> Any:
    if isinstance(value, int | Decimal):
        return slot.canonical_number(value)
    if isinstance(value, tuple | list):
        return [str(item) for item in value]
    return value


def _content(value: Mapping[str, Any], slots: slot.Slots, read: artifact.JsonFile) -> Any:
    labels = tuple(slots.labels) if "labels" in value else None
    return transitions.ArtifactContent(
        type=slots.type,
        title=slots.title,
        body_md=slots.body_md,
        sha256=read.sha256,
        size=read.size,
        parent=slots.parent,
        labels=labels,
        assignee=slots.assignee,
        fields={name: _field_value(item) for name, item in slots.fields.items()},
        notes=slots.notes if "notes" in value else None,
        links=tuple(drafts.Link(x.type, x.direction, x.other) for x in slots.links),
    )


def read_content(
    run: Run,
    *,
    draft_id: str,
    run_token: str,
    cap: int,
    title_chars: int,
    project: str | None = None,
) -> transitions.ArtifactContent | Outcome:
    """Read the run's frozen artifact through the one reader and validate it.

    Returns the content to store, or the failing ``Outcome`` (exit 22, a closed failure). Never
    raises for a bad file. ``cap`` is ``limits.artifact_bytes``.

    The artifact controls its own ``run_token``: a failure with detail ``run_token`` means only
    "a string token that differs" (a missing or non-string one is ``schema``). Adoption (#29)
    must decide from this result BEFORE any :func:`settle`, because ``settle`` writes whatever
    failure it is given (T6 ``artifact_invalid``) permanently.
    """
    try:
        return _read_content(run, draft_id, run_token, cap, title_chars, project)
    except Exception:
        return _artifact_failure("artifact_invalid", "frozen_file")


def _read_content(
    run: Run, draft_id: str, run_token: str, cap: int, title_chars: int, project: str | None
) -> transitions.ArtifactContent | Outcome:
    report = run.report
    if report is None or report.artifact is None:
        return _artifact_failure("artifact_missing", "frozen_file")
    reported = report.artifact
    if not os.path.isabs(reported.path) or "\x00" in reported.path:
        return _artifact_failure("artifact_invalid", "frozen_file")
    as_dict = {
        "status": report.status,
        "implicit": report.implicit,
        "artifact": {"name": reported.name, "size": reported.size, "sha256": reported.sha256},
    }
    read = artifact.read_artifact(reported.path, as_dict, cap=cap)
    if isinstance(read, artifact.Failure):
        return _artifact_failure(read.code, read.detail, read.message)
    slots = slot.validate_artifact(
        read.value, draft_id=draft_id, run_token=run_token, title_chars=title_chars, project=project
    )
    if isinstance(slots, artifact.Failure):
        return _artifact_failure(slots.code, slots.detail, slots.message)
    assert isinstance(read.value, dict)
    return _content(read.value, slots, read)


# --- teardown -----------------------------------------------------------------------------


def _already_torn_down(stdout: str) -> bool:
    """True for agent-spawn's error envelope of a torn-down agent (``details.status``)."""
    try:
        doc = json.loads(stdout)
    except ValueError:
        return False
    error = doc.get("error") if isinstance(doc, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    return isinstance(details, dict) and details.get("status") == "torn_down"


def teardown(spawn: AgentSpawn, agent_id: str, *, actor: str | None = None) -> bool:
    """``agent-spawn teardown AGENT_ID``; true for exit 0, and for exit 10 with
    ``details.status: torn_down`` (the agent is already gone). Never raises for a failure."""
    if not re.fullmatch(drafts.AGENT_ID_RE, agent_id):
        return False
    argv = [spawn.program, "teardown", agent_id]
    if actor is not None:
        argv += ["--actor", actor]
    argv.append("--json")
    try:
        done = spawn.run(argv, env=spawn.env, timeout=TEARDOWN_TIMEOUT, max_output=TEARDOWN_OUTPUT)
        if done.timed_out or done.not_found:
            return False
        if done.returncode == 0:
            return True
        return done.returncode == 10 and _already_torn_down(done.stdout)
    except Exception:
        return False


# --- applying the table -------------------------------------------------------------------


def record_launch(
    conn: sqlite3.Connection,
    draft_id: str,
    *,
    run_token: str,
    headless: bool,
    check_lease: Callable[[sqlite3.Connection], None],
) -> transitions.Applied:
    """T3: record a continuation's new run token (and ``headless`` origin) before the launch."""
    return transitions.apply(
        conn, draft_id, "T3", check_lease=check_lease, run_token=run_token, headless=headless
    )


def settle(
    conn: sqlite3.Connection,
    draft_id: str,
    result: Launched | LaunchError,
    *,
    run_token: str,
    headless: bool,
    cap: int,
    title_chars: int,
    check_lease: Callable[[sqlite3.Connection], None],
    new_draft: bool,
    spawn: AgentSpawn | None,
    actor: str | None = None,
) -> Settled:
    """Apply the table to the draft: classify, read the artifact, run one transition.

    ``run_token`` is the draft's current token (the artifact must echo it; T5 and T6 refuse a
    row of another run with ``LostRace``). ``new_draft`` is true for the row T1 just wrote: only
    then may a pre-run error delete it (T2); a continued draft is left as it was (T4).
    ``spawn`` tears the agent down after a stored artifact (a failure is the warning
    ``teardown_failed``) and tears down the record of a refused launch; without one a refused
    launch's row is kept so that ``discard`` can retry. The transition's own transaction is the
    only database write; the teardown runs after it commits. The result is applied as read:
    an adopter that must tell a stale run from a bad artifact calls :func:`read_content` first
    and settles only afterwards, because a ``run_token`` failure written here is permanent.
    """
    outcome = classify(result, headless=headless)
    content: transitions.ArtifactContent | None = None
    if outcome.read_artifact:
        assert isinstance(result, Launched)
        row = drafts.get_draft(conn, draft_id)
        got = read_content(
            result.run,
            draft_id=draft_id,
            run_token=run_token,
            cap=cap,
            title_chars=title_chars,
            project=row.project if row is not None else None,
        )
        if isinstance(got, Outcome):
            outcome = _with_agent(got, result.agent_id)
        else:
            content = got
    warnings: list[str] = []
    applied: transitions.Applied | None = None
    if outcome.action == "orphan":
        return Settled(outcome, None)
    if outcome.action == "pre_run":
        applied = _pre_run(
            conn, draft_id, outcome, run_token, check_lease, new_draft, spawn, actor, warnings
        )
        return Settled(outcome, applied, tuple(warnings))
    if content is not None:
        applied = transitions.apply(
            conn, draft_id, "T5", check_lease=check_lease,
            content=content, run_token=run_token, run_headless=headless,
        )  # fmt: skip
        if outcome.teardown and outcome.agent_id is not None:
            if spawn is None or not teardown(spawn, outcome.agent_id, actor=actor):
                warnings.append("teardown_failed")
        return Settled(outcome, applied, tuple(warnings))
    applied = _fail_row(conn, draft_id, outcome, run_token, check_lease)
    return Settled(outcome, applied)


def _fail_row(
    conn: sqlite3.Connection,
    draft_id: str,
    outcome: Outcome,
    run_token: str,
    check_lease: Callable[[sqlite3.Connection], None],
) -> transitions.Applied:
    """T6. The lease is held, so the row cannot gain a stored artifact between read and write."""
    row = drafts.get_draft(conn, draft_id)
    stored = row is not None and row.artifact is not None
    abandoned = outcome.action == "abandon"
    failure = outcome.failure
    if abandoned and not stored:
        failure = None
    return transitions.apply(
        conn, draft_id, "T6", check_lease=check_lease, failure=failure,
        abandoned=abandoned and not stored, agent_id=outcome.agent_id, run_token=run_token,
    )  # fmt: skip


def _pre_run(
    conn: sqlite3.Connection,
    draft_id: str,
    outcome: Outcome,
    run_token: str,
    check_lease: Callable[[sqlite3.Connection], None],
    new_draft: bool,
    spawn: AgentSpawn | None,
    actor: str | None,
    warnings: list[str],
) -> transitions.Applied:
    """The pre-run error rule: tear down the record the launch made, then T2 or T4.

    The lease is checked first, so a lost lease means no teardown at all. A continued draft's
    own agent (the one a resume would have used) is never torn down here: only an agent id the
    draft row does not hold is a record this launch made.
    """
    check_lease(conn)
    agent_id = outcome.agent_id
    if not new_draft:
        row = drafts.get_draft(conn, draft_id)
        if row is not None and agent_id == row.agent_id:
            agent_id = None
    torn = True
    if agent_id is not None:
        torn = spawn is not None and teardown(spawn, agent_id, actor=actor)
        if not torn:
            warnings.append("teardown_failed")
    if not new_draft:
        return transitions.apply(conn, draft_id, "T4", check_lease=check_lease)
    return transitions.apply(
        conn, draft_id, "T2", check_lease=check_lease, run_token=run_token,
        agent_id=None if torn else agent_id,
    )  # fmt: skip
