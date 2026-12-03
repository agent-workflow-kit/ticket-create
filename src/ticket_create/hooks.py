"""Hook execution: ``pre-draft``, ``pre-create``, ``post-draft`` and ``post-create`` (interface:
Hooks; D-12, D-27, D-39).

Public API:

    build_payload(hook, object_id, fields, *, event_id=None)   the one JSON document of a hook
    new_event_id()                                             ``ev-`` plus 16 base32 characters
    HookRunner(hooks, env=, credential_env=, logger=)          a context manager that runs hooks
        .pre(name, object_id, fields)    -> decision ids; raises ``CliError`` (vetoed, escalated)
        .post(name, object_id, fields)   never raises for a hook failure; ``async`` hooks run on
                                         a worker thread
    MAX_OUTPUT, MAX_REASON                                     the bounds on hook output

``HookRunner`` is the seam of every command that fires a hook: ``draft`` (``pre-draft`` and
``post-draft``, issue #28) and ``create`` (``pre-create``: ``create._pre_create_step`` runs it once
after the human's yes and before the write, D-39; ``post-create``: ``CreateCall.finish`` calls
``runner.post("post-create", draft_id, fields)`` exactly once).

Rules, all enforced here and nowhere else:

* a hook is ``/bin/sh -c CMD`` through :func:`ticket_create.gateway.run`, which gives it its own
  session and process group and kills that group when the time runs out; the payload is the
  standard input, and the only variables added to the environment are ``TICKET_CREATE_HOOK``,
  ``TICKET_CREATE_ID`` and ``TICKET_CREATE_OBJECT_TYPE``;
* the environment is the tool's own minus the names in ``credential_env``; the ambient process
  environment is never read;
* no text of a draft (title, body, notes, seed, model text) and no run token is ever in a payload:
  :func:`build_payload` takes a closed set of fields per hook and refuses any other;
* a hook's output is hostile: each stream is bounded by ``MAX_OUTPUT`` bytes, and what is shown or
  logged goes through the sanitizer and is cut to ``MAX_REASON`` characters;
* ``pre-`` hooks run in order. Exit 13 escalates (the remaining hooks still run), any other
  non-zero exit, a timeout, a start failure and an end by a signal veto at once;
* ``post-`` hooks cannot undo anything: a failure is logged (``hook_result``) and never raised;
* an ``async`` hook runs on a worker thread while the command goes on; leaving the runner waits
  for it (up to its own timeout), and leaving it by an exception cancels it and kills its group.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Any

from . import gateway, records
from .config import Hook, Hooks, scrub_credential_env
from .errors import CliError
from .log import LogWriter
from .records import RecordInvalid
from .sanitize import CUT_MARKER, clip, sanitize

__all__ = ["MAX_OUTPUT", "MAX_REASON", "HookRunner", "build_payload", "new_event_id"]

MAX_OUTPUT = 64 * 1024
"""Bytes kept of each of a hook's output streams."""

MAX_REASON = 1024
"""Characters of a hook's stderr kept as the reason of a veto or an escalation."""

_MESSAGE_LINE = 200
_ESCALATE = 13
_JOIN_EXTRA = 10.0
_DECISION_ID = r"[A-Za-z0-9._:@/-]{1,128}"
_SHELL = "/bin/sh"
_OBJECT_TYPE = "draft"

_FIELDS: Mapping[str, tuple[str, ...]] = {
    "pre-draft": (
        "origin", "site", "project", "type", "mode", "skill", "has_seed", "seed_bytes", "continue",
    ),
    "pre-create": (
        "origin", "site", "project", "type", "generation", "again", "attempt_count",
        "prior_outcomes", "plan_sha256", "dedupe_key", "overrides", "warnings",
        "sprint_requested", "actor", "event_id",
    ),
    "post-draft": (
        "origin", "status", "failure", "outcome", "site", "project", "type", "sizes",
        "artifact_sha256", "event_id",
    ),
    "post-create": (
        "result", "site", "project", "key", "sprint_step", "link_step", "link_counts", "attempt",
        "event_id", "dedupe_key",
    ),
}  # fmt: skip
# ``event_id`` is the hook runner's own, never a caller's field.


def new_event_id() -> str:
    """``ev-`` plus 16 lowercase base32 characters (80 random bits)."""
    return "ev-" + base64.b32encode(secrets.token_bytes(10)).decode("ascii").lower()


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize(value)
    if isinstance(value, Mapping):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_clean(v) for v in value]
    return value


def build_payload(
    hook: str, object_id: str, fields: Mapping[str, Any], *, event_id: str | None = None
) -> dict[str, Any]:
    """The payload of ``hook``: the closed ``fields`` of its table, with the common keys.

    ``post-`` payloads and ``pre-create`` carry an ``event_id`` (a fresh one unless ``event_id``
    is given, for a golden file). Raises ``ValueError`` for an unknown hook and for a field set
    that differs from the table, so title, body, notes, a token or any other key cannot be added
    by a caller.
    """
    order = _FIELDS.get(hook)
    if order is None:
        raise ValueError(f"unknown hook {hook!r}")
    expected = tuple(n for n in order if n != "event_id")
    if set(fields) != set(expected):
        missing, extra = sorted(set(expected) - set(fields)), sorted(set(fields) - set(expected))
        raise ValueError(f"{hook} payload fields differ from the table: {missing=}, {extra=}")
    payload: dict[str, Any] = {
        "tool": "ticket-create",
        "hook": hook,
        "object_type": _OBJECT_TYPE,
        "object_id": sanitize(object_id),
    }
    for name in order:
        if name == "event_id":
            payload[name] = event_id if event_id is not None else new_event_id()
        else:
            payload[name] = _clean(fields[name])
    payload["reads_third_party"] = False
    payload["tainted"] = False
    return payload


@dataclass(frozen=True)
class _Result:
    exit_code: int | None
    timed_out: bool
    duration_ms: int
    reason: str
    decision_ids: tuple[str, ...]

    @property
    def vetoes(self) -> bool:
        """The ``pre-`` rule: anything but exit 0 and exit 13 (a timeout and a start failure
        have no exit status; a death by signal has a negative one)."""
        return self.timed_out or self.exit_code not in (0, _ESCALATE)

    @property
    def escalates(self) -> bool:
        return not self.timed_out and self.exit_code == _ESCALATE


def _decision_ids(res: gateway.GatewayResult) -> tuple[str, ...]:
    """``decision_id`` (a string or a list of strings) of a JSON object on stdout; anything that
    is not exactly that (bad JSON, a duplicate key, a wrong type or id, cut output) gives none."""
    if res.truncated or res.incomplete or not res.stdout.strip():
        return ()
    try:
        doc = gateway.parse_sibling_json(res.stdout)
    except (gateway.SiblingOutputError, ValueError, RecursionError):
        return ()
    raw = doc.get("decision_id")
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or len(items) > records.DECISION_IDS_MAX:
        return ()
    if not all(isinstance(i, str) and re.fullmatch(_DECISION_ID, i) for i in items):
        return ()
    return tuple(dict.fromkeys(items))


def _fit(text: str, *, cut: bool = False) -> str:
    """``text`` within ``MAX_REASON``; a text that was or is cut ends with ``CUT_MARKER``, so
    nobody reads a clipped reason as the whole one (a line cut already holds the marker)."""
    if len(text) <= MAX_REASON and (not cut or text.endswith(CUT_MARKER)):
        return text
    return clip(text, MAX_REASON - len(CUT_MARKER)) + CUT_MARKER


def _reason(res: gateway.GatewayResult) -> str:
    head = res.stderr[: 4 * MAX_REASON]
    text = sanitize(head, cut_lines=True).strip()
    return _fit(text, cut=len(res.stderr) > len(head))


class HookRunner:
    """Runs the configured hooks of one command; use it as a context manager."""

    def __init__(
        self,
        configured: Hooks,
        *,
        env: Mapping[str, str],
        credential_env: Sequence[str],
        logger: LogWriter,
    ) -> None:
        self._lists: Mapping[str, tuple[Hook, ...]] = {
            "pre-draft": configured.pre_draft,
            "pre-create": configured.pre_create,
            "post-draft": configured.post_draft,
            "post-create": configured.post_create,
        }
        self._env = scrub_credential_env(env, credential_env)
        self._logger = logger
        self._cancel = threading.Event()
        self._threads: list[tuple[threading.Thread, float]] = []
        self._done: list[tuple[str, str, bool, _Result]] = []
        self._lock = threading.Lock()

    # --- the context -------------------------------------------------------------------------

    def __enter__(self) -> HookRunner:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._finish(cancel=exc_type is not None)

    def _finish(self, *, cancel: bool) -> None:
        """Wait for the async hooks (or cancel them) and log what they did."""
        try:
            if cancel:
                self._cancel.set()
            for thread, limit in self._threads:
                thread.join(limit + _JOIN_EXTRA)
        except BaseException:
            self._cancel.set()  # a signal while waiting: stop them, then let it propagate
            for thread, _ in self._threads:
                thread.join(_JOIN_EXTRA)
            raise
        finally:
            self._flush()

    def _flush(self) -> None:
        with self._lock:
            done, self._done = self._done, []
        for name, object_id, async_run, result in done:
            self._log(name, object_id, async_run, result, vetoed=False)

    # --- running -----------------------------------------------------------------------------

    def configured(self, name: str) -> bool:
        """Whether any hook is configured under ``name``."""
        return bool(self._lists[name])

    def pre(self, name: str, object_id: str, fields: Mapping[str, Any]) -> tuple[str, ...]:
        """Run the ``pre-`` hooks of ``name`` in order; return the decision ids they printed.

        Raises ``CliError`` ``vetoed`` (exit 11) at the first veto, and ``escalated`` (exit 13)
        after the last hook when one escalated and none vetoed.
        """
        if not name.startswith("pre-"):
            raise ValueError(f"{name!r} is not a pre- hook")
        ids: list[str] = []
        escalated: _Result | None = None
        for hook in self._lists[name]:
            result = self._execute_logged(name, hook, object_id, fields)
            ids.extend(result.decision_ids)
            self._log(name, object_id, False, result, vetoed=result.vetoes)
            if result.vetoes:
                raise self._error("vetoed", name, result)
            if result.escalates and escalated is None:
                escalated = result
        if escalated is not None:
            raise self._error("escalated", name, escalated)
        return tuple(dict.fromkeys(ids))

    def post(self, name: str, object_id: str, fields: Mapping[str, Any]) -> None:
        """Run the ``post-`` hooks of ``name``; a failure is logged and never raised."""
        if not name.startswith("post-"):
            raise ValueError(f"{name!r} is not a post- hook")
        for hook in self._lists[name]:
            if hook.async_run:
                self._start_async(name, hook, object_id, fields)
                continue
            result = self._execute_logged(name, hook, object_id, fields)
            self._log(name, object_id, False, result, vetoed=False)

    def _execute_logged(
        self, name: str, hook: Hook, object_id: str, fields: Mapping[str, Any]
    ) -> _Result:
        """Run a hook on the calling (main) thread; a signal that ends it still logs its event."""
        started = time.monotonic()
        try:
            return self._execute(name, hook, object_id, fields, cancel=None)
        except BaseException:
            ended = _Result(None, False, int((time.monotonic() - started) * 1000), "", ())
            self._log(name, object_id, False, ended, vetoed=False)
            raise

    def _start_async(
        self, name: str, hook: Hook, object_id: str, fields: Mapping[str, Any]
    ) -> None:
        payload = dict(fields)  # a copy: the caller's mapping may change while the hook runs

        def work() -> None:
            try:
                result = self._execute(name, hook, object_id, payload, cancel=self._cancel)
            except Exception as exc:  # a bug here must not vanish silently
                result = _Result(
                    None, False, 0, clip(sanitize(f"hook runner error: {exc}"), MAX_REASON), ()
                )
            with self._lock:
                self._done.append((name, object_id, True, result))

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        self._threads.append((thread, hook.timeout_s))

    def _execute(
        self,
        name: str,
        hook: Hook,
        object_id: str,
        fields: Mapping[str, Any],
        *,
        cancel: threading.Event | None,
    ) -> _Result:
        payload = build_payload(name, object_id, fields)
        text = json.dumps(payload, ensure_ascii=True, allow_nan=False)
        env = dict(self._env)
        env["TICKET_CREATE_HOOK"] = name
        env["TICKET_CREATE_ID"] = object_id
        env["TICKET_CREATE_OBJECT_TYPE"] = _OBJECT_TYPE
        started = time.monotonic()
        res = gateway.run(
            [_SHELL, "-c", hook.cmd],
            env=env,
            stdin=text,
            timeout=hook.timeout_s,
            max_output=MAX_OUTPUT,
            cancel=cancel,
        )
        reason = _reason(res)
        if res.timed_out:
            what = (
                "cancelled"
                if cancel is not None and cancel.is_set()
                else f"timed out after {hook.timeout_s:g} seconds"
            )
            reason = _fit(what + (f": {reason}" if reason else ""), cut=reason.endswith(CUT_MARKER))
        return _Result(
            exit_code=res.returncode,
            timed_out=res.timed_out,
            duration_ms=int((time.monotonic() - started) * 1000),
            reason=reason,
            decision_ids=_decision_ids(res),
        )

    # --- reporting ---------------------------------------------------------------------------

    def _error(self, code: str, name: str, result: _Result) -> CliError:
        if result.timed_out:
            how = "timed out"
        elif result.exit_code is None:
            how = "could not run"
        elif result.exit_code < 0:
            how = "was ended by a signal"
        else:
            how = f"exited {result.exit_code}"
        verb = "vetoed" if code == "vetoed" else "asked for a review of"
        message = f"a {name} hook {verb} the draft ({how})"
        first = clip(result.reason.split("\n", 1)[0], _MESSAGE_LINE)
        if first:
            message += f": {first}"
        details: dict[str, Any] = {"hook": name}
        if result.reason:
            details["hook_stderr"] = result.reason
        return CliError(code, message, details=details)

    def _log(
        self, name: str, object_id: str, async_run: bool, result: _Result, *, vetoed: bool
    ) -> None:
        fields: dict[str, Any] = {
            "hook": name,
            "object_id": object_id,
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
            "timed_out": result.timed_out,
            "async": async_run,
            "vetoed": vetoed,
        }
        if result.decision_ids:
            fields["decision_ids"] = list(result.decision_ids)
        ok = result.exit_code == 0 and not result.timed_out
        try:
            self._logger.try_append("hook_result", level="info" if ok else "warn", **fields)
        except RecordInvalid:
            pass  # the log is best effort; a hook's own text never reaches it
