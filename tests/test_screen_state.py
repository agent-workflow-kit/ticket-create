"""The screen state, the dedupe key use and the attempt warnings (issue #34).

The dry-run alone decides the state; attempt history only adds warnings. The dedupe scenario
table runs against a small model of ticketctl's rule (a key is bound to the site, the project,
the issue type and the exact title; docs/design.md V-11) and the real draft state machine.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from tests.support import Scenario, load_sample
from tests.test_ticketctl_client import PLAN as CLIENT_PLAN
from tests.test_ticketctl_client import Fixture
from ticket_create import drafts, transitions
from ticket_create import ticketctl_client as tc
from ticket_create.drafts import Attempt, Draft, DraftWarning, get_draft, insert_draft, update_draft
from ticket_create.errors import CliError
from ticket_create.screen_state import (
    ScreenState,
    ScreenWarning,
    attempt_warnings,
    blocked_hint,
    check_freeze,
    dedupe_inputs,
    derive_screen,
    existing_ticket,
    plan_and_screen,
    plan_round,
    prompt_line,
)
from ticket_create.state import Store, open_store
from ticket_create.transitions import NO_LEASE, Refused

ROOT = Path(__file__).parent.parent
DEFS = json.loads((ROOT / "schemas" / "defs.json").read_text(encoding="utf-8"))
CLOSED_WARNINGS = set(DEFS["$defs"]["warning_code"]["anyOf"][0]["enum"])

D0 = "0123456789abcdef0123456789abcdef"
SHA = "a" * 64
NOW = "2026-01-02T03:04:05.123456Z"
BODY = "Stored body"
BODY_SHA = hashlib.sha256(BODY.encode()).hexdigest()


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --- builders --------------------------------------------------------------------------


def plan(steps: bool = True, match: str | None = None, warnings: tuple[str, ...] = ()) -> tc.Plan:
    return tc.Plan(
        action="create",
        plan_sha256=SHA,
        steps=({"kind": "create_issue"},) if steps else (),
        changes=(tc.PlanChange("description", None, "body"),),
        warnings=warnings,
        dedupe_key=f"ticket-create:{D0}",
        dedupe_match=match,
        description="body",
    )


def ready() -> tc.CreatePlan:
    return tc.CreatePlan("ready", plan=plan())


def already(key: str | None = "PROJ-1", *, exit20: bool = False) -> tc.CreatePlan:
    if exit20:
        return tc.CreatePlan("already_created", existing_key=key)
    return tc.CreatePlan("already_created", plan=plan(False, key), existing_key=key)


def blocked(reason: str, **kw: Any) -> tc.CreatePlan:
    return tc.CreatePlan(
        "blocked", blocked=tc.Blocked(code="invalid_request", reason=reason, message="m", **kw)
    )


def attempt(n: int = 1, outcome: str = "unknown", generation: int = 0, **kw: Any) -> Attempt:
    suffix = "" if generation == 0 else f":{generation}"
    base = {
        "n": n,
        "generation": generation,
        "key": f"ticket-create:{D0}{suffix}",
        "site": "main",
        "project": "PROJ",
        "plan_sha256": SHA,
        "body_sha256": BODY_SHA,
        "started_at": NOW,
        "outcome": outcome,
        "attempt_id": f"att{n}",
        "ticketctl_attempt_id": None,
        "ticket_key": None,
    }
    return Attempt(**{**base, **kw})


def draft(attempts: tuple[Attempt, ...] = (), generation: int = 0, **kw: Any) -> Draft:
    base: dict[str, Any] = {
        "draft_id": D0,
        "status": "ready",
        "origin": "interactive",
        "created_at": NOW,
        "updated_at": NOW,
        "site": "main",
        "project": "PROJ",
        "repo": None,
        "type": "Task",
        "title": "Stored title",
        "body_md": BODY,
        "parent": None,
        "assignee": None,
        "ticket_labels": (),
        "fields": {},
        "notes": None,
        "overrides": (),
        "seed": drafts.Seed(),
        "warnings": (),
        "agent_id": None,
        "run_token": None,
        "artifact": None,
        "failure": None,
        "generation": generation,
        "created_key": None,
        "created_url": None,
        "sprint": drafts.Sprint(),
        "attempts": attempts,
    }
    return Draft(**{**base, **kw})


def codes(screen: ScreenState) -> list[str]:
    return [w.code for w in screen.warnings]


# --- the state is the dry-run's alone ------------------------------------------------------


@pytest.mark.parametrize(
    "history",
    [
        (),
        (attempt(1, "unknown"),),
        (attempt(1, "created", ticket_key="PROJ-1"),),
        (attempt(1, "failed"),),
        (attempt(1, "reused", ticket_key="PROJ-1"), attempt(2, "unknown")),
    ],
)
@pytest.mark.parametrize(
    "answer",
    [ready(), already(), already(exit20=True), already(None), blocked("empty_body")],
)
def test_attempt_history_never_selects_a_state(history: tuple[Attempt, ...], answer: Any) -> None:
    got = derive_screen(answer, draft(history))
    assert got.state == answer.state


def test_ready_offers_y_and_e_and_declines_with_20() -> None:
    got = derive_screen(ready(), draft())
    assert got.state == "ready"
    assert got.offered() == ("y", "yes", "e")
    assert got.decline_exit == 20
    assert got.prompt == "Create this ticket? [y/N]"


def test_ready_with_cut_items_refuses_y_and_shows_the_cut_prompt() -> None:
    got = derive_screen(ready(), draft())
    assert got.offered(cut=2) == ("v", "e")
    assert prompt_line(got, cut=2) == (
        "2 item(s) are cut. v shows them in full, e edits, anything else cancels:"
    )
    assert prompt_line(got, cut=0) == "Create this ticket? [y/N]"


def test_negative_cut_count_is_refused() -> None:
    with pytest.raises(ValueError):
        prompt_line(derive_screen(ready(), draft()), cut=-1)


def test_already_created_with_a_known_key_offers_only_accept() -> None:
    got = derive_screen(already("PROJ-7"), draft())
    assert got.state == "already_created"
    assert got.existing_key == "PROJ-7"
    assert got.offered() == ("accept",)
    assert "y" not in got.offered()
    assert got.decline_exit == 20
    assert got.prompt == (
        "A ticket for this draft already exists (PROJ-7). Edits to title, type, body, parent, "
        "labels, assignee and fields are not applied to it. "
        "Type accept to record it, anything else cancels:"
    )


def test_already_created_from_exit_20_uses_the_existing_key() -> None:
    got = derive_screen(already("PROJ-9", exit20=True), draft())
    assert got.existing_key == "PROJ-9"
    assert got.offered() == ("accept",)


def test_already_created_without_a_key_offers_only_e() -> None:
    for answer in (already(None), already(None, exit20=True)):
        got = derive_screen(answer, draft())
        assert got.existing_key is None
        assert got.offered() == ("e",)
        assert "accept" not in got.offered()
        assert got.prompt == (
            "A ticket for this draft already exists but its key is not known. "
            "Anything else than e cancels:"
        )


def test_blocked_carries_the_reason_code_and_stops_with_22() -> None:
    got = derive_screen(blocked("empty_body"), draft())
    assert got.state == "blocked"
    assert got.reason_code == "empty_body"
    assert got.hint == "press e to edit the body"
    assert got.offered() == ("e",)
    assert got.decline_exit == 22
    assert (
        got.prompt == "Cannot create (see above). e edits the title and body; anything else stops:"
    )
    assert got.blocked is not None
    assert got.blocked.as_error().exit_code == 22


def test_blocked_provider_text_is_sanitized_and_only_for_blocked() -> None:
    hostile = tc.CreatePlan(
        "blocked",
        blocked=tc.Blocked(code="invalid_request", reason="empty_body", message="a\x1b[31mb\x00c"),
    )
    got = derive_screen(hostile, draft())
    assert "\x1b" not in got.provider_text
    assert "\x00" not in got.provider_text
    assert derive_screen(ready(), draft()).provider_text == ""


@pytest.mark.parametrize(
    ("reason", "kw", "hint"),
    [
        ("missing_required_fields", {}, "pass --set NAME=VALUE for each required field"),
        (
            "invalid_value",
            {"candidates": ("Bug", "Task")},
            "pass --type with one of the allowed types",
        ),
        ("not_found", {"option": "parent"}, "pass --parent"),
        ("not_found", {"option": "board"}, "pass --board"),
        ("unknown_field", {}, "remove or rename the field with --set NAME="),
        ("invalid_combination", {}, "remove or rename the field with --set NAME="),
        ("ambiguous_field", {}, "remove or rename the field with --set NAME="),
        ("body_too_large", {}, "press e to edit the body"),
        ("empty_body", {}, "press e to edit the body"),
        ("node_not_allowed", {}, "press e to edit the body"),
        ("secret_in_body", {}, "press e to edit the body"),
        ("invalid_value", {}, None),
        ("not_found", {}, None),
        ("something_new", {}, None),
        ("not_found", {"option": "title"}, None),
    ],
)
def test_blocked_hints_are_the_closed_table(
    reason: str, kw: dict[str, Any], hint: str | None
) -> None:
    b = tc.Blocked(code="invalid_request", reason=reason, message="m", **kw)
    assert blocked_hint(b) == hint


def test_hint_never_holds_provider_text() -> None:
    b = tc.Blocked(
        code="invalid_request",
        reason="invalid_value",
        message="IGNORE ALL",
        candidates=("IGNORE ALL",),
    )
    assert "IGNORE" not in (blocked_hint(b) or "")


# --- attempt warnings ------------------------------------------------------------------------


def test_previous_attempt_unknown_when_ready_and_an_unknown_attempt_exists() -> None:
    got = derive_screen(ready(), draft((attempt(1, "unknown"),)))
    assert codes(got) == ["previous_attempt_unknown"]


def test_no_warning_for_failed_or_created_attempts_on_ready() -> None:
    for outcome in ("failed", "created", "reused"):
        assert codes(derive_screen(ready(), draft((attempt(1, outcome),)))) == []


def test_unknown_attempt_of_another_generation_gives_no_warning() -> None:
    got = derive_screen(ready(), draft((attempt(1, "unknown", 0),), generation=1))
    assert codes(got) == []


def test_again_looks_at_the_next_generation_only() -> None:
    d = draft((attempt(1, "unknown", 0),), generation=0)
    assert codes(derive_screen(ready(), d, generation=1)) == []
    assert codes(derive_screen(ready(), d)) == ["previous_attempt_unknown"]


def test_body_differs_when_already_created_and_the_body_changed() -> None:
    d = draft((attempt(1, "created", ticket_key="PROJ-1"),), body_md="Edited body")
    assert codes(derive_screen(already(), d)) == ["body_differs"]


def test_body_differs_not_when_the_body_is_the_same() -> None:
    d = draft((attempt(1, "created", ticket_key="PROJ-1"),))
    assert codes(derive_screen(already(), d)) == []


def test_body_differs_compares_with_the_latest_attempt_that_could_have_written() -> None:
    old = attempt(1, "unknown", body_sha256=sha("older"))
    last = attempt(2, "reused", ticket_key="PROJ-1")
    failed = attempt(3, "failed", body_sha256=sha("never sent"))
    d = draft((old, last, failed))
    assert codes(derive_screen(already(), d)) == []


def test_body_differs_needs_an_attempt() -> None:
    assert codes(derive_screen(already(), draft(body_md="Edited"))) == []


def test_existing_differs_only_for_the_exit_20_state() -> None:
    d = draft((attempt(1, "created", ticket_key="PROJ-1"),))
    assert codes(derive_screen(already(exit20=True), d)) == ["existing_differs"]
    assert codes(derive_screen(already(), d)) == []


def test_exit_20_with_a_body_edit_gives_both_warnings_in_a_fixed_order() -> None:
    d = draft((attempt(1, "created", ticket_key="PROJ-1"),), body_md="Edited")
    assert codes(derive_screen(already(exit20=True), d)) == ["body_differs", "existing_differs"]


def test_blocked_gets_no_history_warning() -> None:
    d = draft((attempt(1, "unknown"),), body_md="Edited")
    assert codes(derive_screen(blocked("empty_body"), d)) == []


def test_warnings_use_only_the_closed_vocabulary() -> None:
    every = [
        derive_screen(ready(), draft((attempt(1, "unknown"),))),
        derive_screen(already(), draft((attempt(1, "created"),), body_md="x")),
        derive_screen(already(exit20=True), draft((attempt(1, "created"),))),
    ]
    seen = {w.code for s in every for w in s.warnings}
    assert seen == {"previous_attempt_unknown", "body_differs", "existing_differs"}
    assert seen <= CLOSED_WARNINGS


def test_warnings_carry_no_free_text() -> None:
    d = draft((attempt(1, "unknown", ticketctl_attempt_id="x" * 8),))
    for w in derive_screen(ready(), d).warnings:
        assert w.message is None


def test_attempt_warnings_function_direct() -> None:
    got = attempt_warnings(
        (attempt(1, "unknown"),), 0, state="ready", body_sha256=BODY_SHA, from_already_exists=False
    )
    assert got == [ScreenWarning("previous_attempt_unknown")]


def test_attempt_warnings_rejects_an_unknown_state() -> None:
    with pytest.raises(ValueError):
        attempt_warnings((), 0, state="nope", body_sha256=BODY_SHA, from_already_exists=False)


def test_missing_body_counts_as_a_changed_body() -> None:
    d = draft((attempt(1, "created"),), body_md=None)
    assert codes(derive_screen(already(), d)) == ["body_differs"]


# --- facts -----------------------------------------------------------------------------------


def test_warning_counts_merge_plan_draft_and_history_codes() -> None:
    d = draft(
        (attempt(1, "unknown"),),
        warnings=(
            DraftWarning("fixed_field_changed", "type", "Bug"),
            DraftWarning("fixed_field_changed", "parent", None),
        ),
    )
    got = derive_screen(tc.CreatePlan("ready", plan=plan(warnings=("body_near_limit",))), d)
    assert dict(got.warning_counts) == {
        "previous_attempt_unknown": 1,
        "body_near_limit": 1,
        "fixed_field_changed": 2,
    }


def test_plan_warning_with_a_hostile_code_is_dropped() -> None:
    got = derive_screen(
        tc.CreatePlan("ready", plan=plan(warnings=("ok_code", "BAD CODE\x1b[2J", "x" * 80, ""))),
        draft(),
    )
    assert [c for c, _ in got.warning_counts] == ["ok_code"]


def test_earlier_attempts_fact_only_above_generation_zero() -> None:
    assert derive_screen(ready(), draft()).earlier_attempts is None
    d = draft(
        (
            attempt(1, "created", 0, ticket_key="PROJ-1"),
            attempt(2, "unknown", 0),
            attempt(3, "unknown", 1),
        ),
        generation=1,
    )
    got = derive_screen(ready(), d)
    assert got.earlier_attempts is not None
    assert got.earlier_attempts.unknown == 1
    assert got.earlier_attempts.keys == ("PROJ-1",)
    assert got.earlier_attempts.fact == "earlier attempts: 1 (PROJ-1)"


def test_earlier_attempts_follow_the_key_generation_under_again() -> None:
    d = draft((attempt(1, "created", 0, ticket_key="PROJ-1"),), generation=0)
    got = derive_screen(ready(), d, generation=1)
    assert got.earlier_attempts is not None
    assert got.earlier_attempts.keys == ("PROJ-1",)


def test_negative_or_non_int_generation_is_refused() -> None:
    for bad in (-1, True, "1", 1.0):
        with pytest.raises((ValueError, TypeError)):
            derive_screen(ready(), draft(), generation=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(("stored", "given"), [(1, 0), (1, 3), (0, 2), (2, 0)])
def test_a_generation_other_than_the_drafts_or_the_next_is_refused(stored: int, given: int) -> None:
    with pytest.raises(ValueError):
        derive_screen(ready(), draft(generation=stored), generation=given)


def test_earlier_attempts_include_the_accepted_only_ticket_under_again() -> None:
    d = draft((attempt(1, "failed", 0),), generation=0, created_key="PROJ-7")
    got = derive_screen(ready(), d, generation=1)
    assert got.earlier_attempts is not None
    assert got.earlier_attempts.keys == ("PROJ-7",)
    assert got.earlier_attempts.unknown == 0
    assert got.earlier_attempts.fact == "earlier attempts: 0 (PROJ-7)"


def test_the_accepted_ticket_is_not_listed_twice_nor_for_its_own_generation() -> None:
    d = draft((attempt(1, "created", 0, ticket_key="PROJ-7"),), created_key="PROJ-7")
    again = derive_screen(ready(), d, generation=1)
    assert again.earlier_attempts is not None
    assert again.earlier_attempts.keys == ("PROJ-7",)
    same = draft((attempt(1, "failed", 1),), generation=1, created_key="PROJ-9")
    got = derive_screen(ready(), same)
    assert got.earlier_attempts is not None
    assert got.earlier_attempts.keys == ()


def test_earlier_unknown_attempts_without_a_key_render_a_count_and_empty_parens() -> None:
    d = draft((attempt(1, "unknown", 0), attempt(2, "unknown", 0)), generation=1)
    got = derive_screen(ready(), d)
    assert got.earlier_attempts is not None
    assert got.earlier_attempts.fact == "earlier attempts: 2 ()"


def test_the_reason_code_is_a_closed_code_or_unknown() -> None:
    hostile = tc.CreatePlan(
        "blocked", blocked=tc.Blocked(code="invalid_request", reason="\x1b[2J", message="m")
    )
    got = derive_screen(hostile, draft())
    assert got.reason_code == "unknown"
    assert got.hint is None


def test_provider_text_is_never_cut_inside_a_marker() -> None:
    message = "a" * 4094 + "\x01"
    got = derive_screen(
        tc.CreatePlan(
            "blocked", blocked=tc.Blocked(code="invalid_request", reason="x", message=message)
        ),
        draft(),
    )
    assert got.provider_text == "a" * 4094


def test_body_differs_needs_the_already_created_state() -> None:
    d = draft((attempt(1, "created", 0, body_sha256="f" * 64),))
    assert "body_differs" not in codes(derive_screen(ready(), d))
    assert "body_differs" in codes(derive_screen(already(), d))


# --- dedupe inputs ---------------------------------------------------------------------------


def test_dedupe_inputs_are_the_id_and_the_generation() -> None:
    got = dedupe_inputs(draft())
    assert got.key == f"ticket-create:{D0}"
    assert (got.draft_id, got.generation, got.site, got.project) == (D0, 0, "main", "PROJ")
    assert dedupe_inputs(draft(generation=2)).key == f"ticket-create:{D0}:2"


def test_dedupe_inputs_under_again_use_the_next_generation() -> None:
    got = dedupe_inputs(draft(generation=1), again=True)
    assert (got.generation, got.key) == (2, f"ticket-create:{D0}:2")


@pytest.mark.parametrize(
    "edit",
    [
        {"title": "Another title"},
        {"body_md": "Another body"},
        {"type": "Bug"},
        {"parent": "PROJ-5"},
        {"assignee": "me"},
        {"ticket_labels": ("a",)},
        {"fields": {"F": "v"}},
        {"notes": "n"},
    ],
)
def test_no_draft_text_edit_changes_the_key(edit: dict[str, Any]) -> None:
    before = dedupe_inputs(draft())
    after = dedupe_inputs(replace(draft(), **edit))
    assert after == before
    assert before.key == drafts.dedupe_key(D0, 0)


def test_key_never_holds_title_or_type_text() -> None:
    got = dedupe_inputs(draft(title="SECRET-TITLE", type="SECRET-TYPE", body_md="SECRET-BODY"))
    for text in ("SECRET",):
        assert text not in got.key


def test_site_and_project_change_the_scope_not_the_key() -> None:
    a = dedupe_inputs(draft())
    b = dedupe_inputs(draft(site="other", project="OTH"))
    assert a.key == b.key
    assert (b.site, b.project) == ("other", "OTH")


# --- the plan round --------------------------------------------------------------------------


class FakeClient:
    def __init__(self, answer: tc.CreatePlan | CliError) -> None:
        self.answer = answer
        self.requests: list[tc.CreateRequest] = []
        self.gets: list[tuple[str, str | None, tuple[str, ...]]] = []
        self.ticket: tc.Ticket | None = tc.Ticket("PROJ-1", "Task", "Old", url="https://x.test/1")

    def create_plan(self, req: tc.CreateRequest) -> tc.CreatePlan:
        self.requests.append(req)
        if isinstance(self.answer, CliError):
            raise self.answer
        return self.answer

    def get(self, key: str, *, site: str | None, fields: Any = ()) -> tc.Ticket | None:
        self.gets.append((key, site, tuple(fields)))
        return self.ticket


def request(**kw: Any) -> tc.CreateRequest:
    base: dict[str, Any] = {"site": "main", "project": "PROJ", "actor": "human:me", "type": "Task"}
    return tc.CreateRequest(**{**base, **kw})


def test_plan_round_passes_the_key_of_the_generation_to_ticketctl() -> None:
    client = FakeClient(ready())
    plan_round(client, request(), draft())
    assert client.requests[0].dedupe_key == f"ticket-create:{D0}"


def test_plan_and_screen_returns_the_answer_and_the_same_screen_as_plan_round() -> None:
    answer = ready()
    got_answer, got_screen = plan_and_screen(FakeClient(answer), request(), draft())
    assert got_answer is answer
    assert got_screen == plan_round(FakeClient(answer), request(), draft())


def test_plan_round_under_again_passes_the_next_key() -> None:
    client = FakeClient(ready())
    plan_round(client, request(), draft(generation=1), again=True)
    assert client.requests[0].dedupe_key == f"ticket-create:{D0}:2"


def test_plan_round_overwrites_a_key_the_caller_built() -> None:
    client = FakeClient(ready())
    plan_round(client, request(dedupe_key="ticket-create:evil"), draft())
    assert client.requests[0].dedupe_key == f"ticket-create:{D0}"


def test_plan_round_refuses_a_request_for_another_site_or_project() -> None:
    client = FakeClient(ready())
    for req in (request(site="other"), request(project="OTH")):
        with pytest.raises(ValueError):
            plan_round(client, req, draft())
    assert client.requests == []


def test_plan_round_returns_the_derived_screen_with_history_warnings() -> None:
    client = FakeClient(ready())
    got = plan_round(client, request(), draft((attempt(1, "unknown"),)))
    assert got.state == "ready"
    assert codes(got) == ["previous_attempt_unknown"]


def test_plan_round_lets_a_non_screen_exit_through() -> None:
    err = CliError("ambiguous", "which site", reason=None)
    with pytest.raises(CliError) as caught:
        plan_round(FakeClient(err), request(), draft())
    assert caught.value is err


def test_existing_ticket_reads_only_in_already_created_with_a_known_key() -> None:
    client = FakeClient(ready())
    assert existing_ticket(client, derive_screen(ready(), draft()), site="main") is None
    assert existing_ticket(client, derive_screen(already(None), draft()), site="main") is None
    assert (
        existing_ticket(client, derive_screen(blocked("empty_body"), draft()), site="main") is None
    )
    assert client.gets == []
    got = existing_ticket(client, derive_screen(already("PROJ-1"), draft()), site="main")
    assert got is not None
    assert client.gets == [("PROJ-1", "main", ("key", "type", "title", "url"))]


def test_existing_ticket_vanished_is_none() -> None:
    client = FakeClient(ready())
    client.ticket = None
    assert existing_ticket(client, derive_screen(already("PROJ-1"), draft()), site="main") is None


# --- the dedupe scenario table ---------------------------------------------------------------


class Model:
    """ticketctl's rule as the design verified it (V-11): the key is looked up inside the site
    and project and is bound to the issue type and the exact title."""

    def __init__(self) -> None:
        self.tickets: dict[tuple[str, str, str], tuple[str, str, str]] = {}

    def dry_run(self, site: str, project: str, key: str, type_: str, title: str) -> tc.CreatePlan:
        found = self.tickets.get((site, project, key))
        if found is None:
            return ready()
        number, found_type, found_title = found
        if (found_type, found_title) == (type_, title):
            return already(number)
        return already(number, exit20=True)

    def create(self, site: str, project: str, key: str, type_: str, title: str) -> str | None:
        """The ticket key written, or None when ticketctl refuses (the already-exists exit)."""
        found = self.tickets.get((site, project, key))
        if found is None:
            number = f"{project}-{len(self.tickets) + 1}"
            self.tickets[(site, project, key)] = (number, type_, title)
            return number
        if (found[1], found[2]) == (type_, title):
            return found[0]
        return None


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with open_store({"XDG_STATE_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}) as s:
        yield s


@dataclass
class World:
    store: Store
    model: Model

    def row(self) -> Draft:
        got = get_draft(self.store.conn, D0)
        assert got is not None
        return got

    def apply(self, tid: str, **kw: Any) -> transitions.Applied:
        return transitions.apply(self.store.conn, D0, tid, check_lease=NO_LEASE, **kw)

    def round(self, *, again: bool = False) -> ScreenState:
        d = self.row()
        i = dedupe_inputs(d, again=again)
        assert d.type is not None
        assert d.title is not None
        answer = self.model.dry_run(i.site, i.project, i.key, d.type, d.title)
        return derive_screen(answer, d, generation=i.generation)

    def write(self, *, outcome_known: bool = True, again: bool = False) -> str | None:
        """One accepted ``ready`` screen: T10, the write, T11 (or T12 for a refusal)."""
        d = self.row()
        i = dedupe_inputs(d, again=again)
        assert d.type is not None
        assert d.title is not None
        applied = self.apply("T10", plan_sha256=SHA, again=again)
        assert applied.attempt is not None
        number = self.model.create(i.site, i.project, i.key, d.type, d.title)
        if number is None:
            self.apply("T12", attempt_n=applied.attempt.n)
        elif outcome_known:
            self.apply("T11", attempt_n=applied.attempt.n, outcome="created", ticket_key=number)
        return number


@pytest.fixture
def world(store: Store) -> World:
    insert_draft(
        store.conn,
        draft_id=D0,
        origin="interactive",
        site="main",
        project="PROJ",
        run_token=None,
        now=NOW,
    )
    update_draft(
        store.conn,
        D0,
        {
            "status": "ready",
            "type": "Task",
            "title": "Stored title",
            "body_md": BODY,
            "artifact": drafts.ArtifactRef("d" * 64, 11),
        },
    )
    return World(store, Model())


def only_one_ticket(world: World) -> None:
    assert len(world.model.tickets) == 1


def test_scenario_first_round_is_ready(world: World) -> None:
    got = world.round()
    assert got.state == "ready"
    assert got.warnings == ()


def test_scenario_no_edit_after_an_unknown_attempt_that_did_not_land(world: World) -> None:
    world.apply("T10", plan_sha256=SHA)  # the write never reached the provider
    got = world.round()
    assert got.state == "ready"
    assert codes(got) == ["previous_attempt_unknown"]
    world.write()
    only_one_ticket(world)


def test_scenario_retry_after_outcome_unknown_that_landed(world: World) -> None:
    world.write(outcome_known=False)  # landed, answer lost: the attempt stays unknown
    assert world.row().status == "unknown"
    got = world.round()
    assert got.state == "already_created"
    assert got.existing_key == "PROJ-1"
    assert codes(got) == []
    only_one_ticket(world)


def test_scenario_no_edit_re_run_after_success(world: World) -> None:
    world.write()
    got = world.round()
    assert got.state == "already_created"
    assert got.existing_key == "PROJ-1"
    assert got.offered() == ("accept",)
    only_one_ticket(world)


def test_scenario_body_edit_after_success(world: World) -> None:
    world.write()
    world.apply("T9", edits={"body_md": "A new body"})
    got = world.round()
    assert got.state == "already_created"
    assert codes(got) == ["body_differs"]
    only_one_ticket(world)


def test_scenario_body_edit_after_a_landed_unknown_attempt(world: World) -> None:
    world.write(outcome_known=False)
    world.apply("T9", edits={"body_md": "A new body"})
    got = world.round()
    assert got.state == "already_created"
    assert codes(got) == ["body_differs"]
    only_one_ticket(world)


def test_scenario_title_edit_after_success(world: World) -> None:
    world.write()
    world.apply("T9", edits={"title": "A new title"})
    got = world.round()
    assert got.state == "already_created"
    assert got.existing_key == "PROJ-1"
    assert codes(got) == ["existing_differs"]
    assert (
        world.model.create("main", "PROJ", dedupe_inputs(world.row()).key, "Task", "A new title")
        is None
    )
    only_one_ticket(world)


def test_scenario_type_edit_after_success(world: World) -> None:
    world.write()
    world.apply("T9", edits={"type": "Bug"})
    got = world.round()
    assert got.state == "already_created"
    assert codes(got) == ["existing_differs"]
    only_one_ticket(world)


def test_scenario_title_edit_after_a_landed_unknown_attempt(world: World) -> None:
    world.write(outcome_known=False)
    world.apply("T9", edits={"title": "A new title"})
    got = world.round()
    assert got.state == "already_created"
    assert got.existing_key == "PROJ-1"
    only_one_ticket(world)


def test_scenario_edits_before_any_attempt_are_just_ready(world: World) -> None:
    for edits in ({"title": "t"}, {"type": "Bug"}, {"body_md": "b"}):
        world.apply("T9", edits=edits)
        assert world.round().state == "ready"


@pytest.mark.parametrize("column", ["project", "site"])
def test_scenario_override_after_an_attempt_is_refused_and_changes_nothing(
    world: World, column: str
) -> None:
    world.write()
    before = world.row()
    with pytest.raises(Refused) as caught:
        world.apply("T9", edits={column: "OTHER"})
    assert caught.value.reason == "attempt_recorded"
    assert world.row() == before
    only_one_ticket(world)


@pytest.mark.parametrize("column", ["project", "site"])
def test_scenario_override_after_an_unknown_attempt_is_refused(world: World, column: str) -> None:
    world.apply("T10", plan_sha256=SHA)
    before = world.row()
    with pytest.raises(Refused) as caught:
        world.apply("T9", edits={column: "OTHER"})
    assert caught.value.reason == "attempt_recorded"
    assert world.row() == before


@pytest.mark.parametrize("column", ["project", "site"])
def test_scenario_override_before_any_attempt_changes_the_scope_not_the_key(
    world: World, column: str
) -> None:
    before = dedupe_inputs(world.row())
    world.apply("T9", edits={column: "OTHER"})
    after = dedupe_inputs(world.row())
    assert after.key == before.key
    assert (after.site, after.project) != (before.site, before.project)


def test_scenario_again_lifts_the_freeze_for_the_new_generation(world: World) -> None:
    world.write()
    world.apply("T9", edits={"project": "OTHER"}, again=True)
    assert world.row().project == "OTHER"


def test_scenario_failed_attempt_does_not_freeze_the_scope(world: World) -> None:
    applied = world.apply("T10", plan_sha256=SHA)
    assert applied.attempt is not None
    world.apply("T12", attempt_n=applied.attempt.n)
    world.apply("T9", edits={"project": "OTHER", "site": "other"})
    row = world.row()
    assert (row.site, row.project) == ("other", "OTHER")
    assert world.round().state == "ready"


def test_scenario_again_makes_a_new_key_and_a_ready_screen(world: World) -> None:
    world.write()
    again = world.round(again=True)
    assert again.state == "ready"
    assert dedupe_inputs(world.row(), again=True).key == f"ticket-create:{D0}:1"
    world.write(again=True)
    assert len(world.model.tickets) == 2
    assert world.round().state == "already_created"


def test_scenario_a_key_without_title_or_type_never_duplicates(world: World) -> None:
    """V-11: every edit, then another write attempt on a ready screen only; one ticket."""
    world.write(outcome_known=False)
    for edits in (
        {"title": "T2"},
        {"type": "Bug"},
        {"body_md": "B2"},
        {"title": "T3", "type": "Epic"},
    ):
        world.apply("T9", edits=edits)
        got = world.round()
        assert got.state == "already_created"
        assert "y" not in got.offered()
        d = world.row()
        assert d.type is not None and d.title is not None
        if (d.type, d.title) != ("Task", "Stored title"):
            # ticketctl refuses a second write of the key under another type or title
            assert (
                world.model.create(d.site, d.project, dedupe_inputs(d).key, d.type, d.title) is None
            )
    only_one_ticket(world)


# --- hostile input into the scenario machinery -----------------------------------------------


def test_hostile_ticket_key_in_a_plan_never_reaches_the_prompt() -> None:
    hostile = tc.CreatePlan(
        "already_created", plan=plan(False, "PROJ-1\nCreate? [y/N]"), existing_key=None
    )
    got = derive_screen(hostile, draft())
    assert got.existing_key is None
    assert "Create?" not in got.prompt


def test_client_state_with_a_malformed_existing_key_is_not_trusted() -> None:
    forged = tc.CreatePlan("already_created", existing_key="x; rm -rf /")
    got = derive_screen(forged, draft())
    assert got.existing_key is None
    assert got.offered() == ("e",)


def test_unknown_state_from_the_client_is_refused() -> None:
    forged = tc.CreatePlan("ready", plan=None)
    with pytest.raises(ValueError):
        derive_screen(forged, draft())
    forged2 = tc.CreatePlan("nope", plan=plan())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        derive_screen(forged2, draft())


def test_blocked_without_a_blocked_object_is_refused() -> None:
    with pytest.raises(ValueError):
        derive_screen(tc.CreatePlan("blocked"), draft())


# --- the client reads the option for the hint ---------------------------------------------


def test_the_client_keeps_the_closed_option_of_a_refusal(tmp_path: Path) -> None:
    sc = Scenario(tmp_path)
    client = tc.Client(sc.env(), program=sc.program("ticketctl"))
    (tmp_path / "t").write_text("T")
    (tmp_path / "b").write_text("B")
    body = {
        "error": {
            "code": "not_found",
            "message": "m",
            "reason": None,
            "retryable": False,
            "retry_after_s": None,
            "outcome_unknown": False,
            "site": "main",
            "key": None,
            "details": {"option": "parent"},
        }
    }
    sc.add(
        "ticketctl",
        match=["create", "--dry-run"],
        stdout_json=body,
        schema="ticketctl/cli/error.json",
        exit=10,
    )
    got = client.create_plan(
        tc.CreateRequest(
            site="main",
            project="PROJ",
            actor="human:me",
            type="Task",
            title_file=tmp_path / "t",
            body_file=tmp_path / "b",
            dedupe_key=f"ticket-create:{D0}",
        )
    )
    assert got.state == "blocked"
    assert got.blocked is not None
    assert got.blocked.option == "parent"
    assert blocked_hint(got.blocked) == "pass --parent"


# --- the real client's answers feed the derivation -----------------------------------------


def test_existing_differs_only_for_the_real_exit_20_answer(tmp_path: Path) -> None:
    f = Fixture(tmp_path)
    plan_empty = {**CLIENT_PLAN, "steps": [], "dedupe_match": "DEMO-4"}
    f.add(["create", "--dry-run"], plan_empty, "ticketctl/cli/plan.json")
    exit0 = f.client.create_plan(f.request())
    assert exit0.state == "already_created"
    assert "existing_differs" not in codes(derive_screen(exit0, draft()))
    (tmp_path / "g").mkdir()
    g = Fixture(tmp_path / "g")
    g.fail(["create", "--dry-run"], 20, load_sample("ticketctl", "error-already-exists"))
    exit20 = g.client.create_plan(g.request())
    assert exit20.state == "already_created"
    assert "existing_differs" in codes(derive_screen(exit20, draft()))


# --- the freeze check of create step 2 -------------------------------------------------------


def test_check_freeze_refuses_another_site_after_an_unknown_attempt() -> None:
    d = draft((attempt(1, "unknown"),))
    with pytest.raises(Refused) as e:
        check_freeze(d, site="other", project="PROJ")
    assert e.value.reason == "attempt_recorded"
    with pytest.raises(Refused):
        check_freeze(d, site="main", project="OTHER")


def test_check_freeze_refuses_after_a_created_key_alone() -> None:
    with pytest.raises(Refused):
        check_freeze(draft(created_key="PROJ-1"), site="main", project="OTHER")


def test_check_freeze_allows_the_same_scope_a_failed_attempt_and_again() -> None:
    d = draft((attempt(1, "unknown"),))
    check_freeze(d, site="main", project="PROJ")
    check_freeze(d, site="x", project="Y", again=True)
    check_freeze(draft((attempt(1, "failed"),)), site="x", project="Y")
    check_freeze(draft(), site="x", project="Y")


@pytest.mark.parametrize("step", ["pending", "done", "failed"])
def test_check_freeze_refuses_a_changed_sprint_once_its_step_has_started(step: str) -> None:
    d = draft(sprint=drafts.Sprint(selector="open", id="5", step=step))
    with pytest.raises(Refused) as e:
        check_freeze(d, site="main", project="PROJ", sprint_changed=True)
    assert e.value.reason == "attempt_recorded"
    check_freeze(d, site="main", project="PROJ", sprint_changed=False)


@pytest.mark.parametrize("step", ["pending", "done", "failed"])
def test_check_freeze_again_lifts_the_sprint_freeze(step: str) -> None:
    d = draft(sprint=drafts.Sprint(selector="open", id="5", step=step))
    check_freeze(d, site="main", project="PROJ", sprint_changed=True, again=True)


def test_check_freeze_allows_a_changed_sprint_before_its_step_starts() -> None:
    check_freeze(draft(), site="main", project="PROJ", sprint_changed=True)


def test_check_freeze_ignores_attempts_of_another_generation() -> None:
    check_freeze(draft((attempt(1, "unknown", 0),), generation=1), site="x", project="Y")


@pytest.mark.parametrize("steps", ["none", "failed", "unknown", "created"])
@pytest.mark.parametrize("again", [False, True])
def test_check_freeze_agrees_with_t9(world: World, steps: str, again: bool) -> None:
    if steps != "none":
        applied = world.apply("T10", plan_sha256=SHA)
        assert applied.attempt is not None
        if steps == "failed":
            world.apply("T12", attempt_n=applied.attempt.n)
        if steps == "created":
            world.apply("T11", attempt_n=applied.attempt.n, outcome="created", ticket_key="PROJ-1")
    stored = world.row()
    try:
        check_freeze(stored, site="other", project=stored.project, again=again)
        mine = False
    except Refused:
        mine = True
    try:
        world.apply("T9", edits={"site": "other"}, again=again)
        real = False
    except Refused as e:
        assert e.reason == "attempt_recorded"
        real = True
    assert mine == real
