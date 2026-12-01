"""What the review screen is built from (issue #35): items, facts and the suggestions.

Pure functions of a ``Planned`` round; the loop that draws them is in ``test_create_review.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from ticket_create import drafts
from ticket_create import ticketctl_client as tc
from ticket_create.create import Planned, fact_values, screen_items
from ticket_create.drafts import Draft, DraftWarning
from ticket_create.review import Item
from ticket_create.screen_state import derive_screen
from ticket_create.workdir import Workdir

from .create_support import D0, HASH1, KEY0, attempt, draft


def plan(description: str = "the body as sent", warnings: tuple[str, ...] = ()) -> tc.Plan:
    return tc.Plan(
        action="create",
        plan_sha256=HASH1,
        steps=({"kind": "create"},),
        changes=(tc.PlanChange("description", None, description),),
        warnings=warnings,
        dedupe_key=KEY0,
        dedupe_match=None,
        description=description,
    )


def planned(d: Draft, tmp_path: Path, answer: tc.CreatePlan | None = None, **kw: object) -> Planned:
    answer = answer or tc.CreatePlan("ready", plan=plan())
    root = tmp_path / "tmp"
    root.mkdir(exist_ok=True)
    values: dict[str, object] = {
        "draft": d,
        "request": tc.CreateRequest(site=d.site, project=d.project, actor="human:me"),
        "answer": answer,
        "screen": derive_screen(answer, d),
        "workdir": Workdir.create(root, d),
        "duplicates": (),
        "existing": None,
        "generation": 0,
        "dedupe_key": KEY0,
    }
    values.update(kw)
    return Planned(**values)  # type: ignore[arg-type]


def labels(items: Sequence[Item]) -> list[str]:
    return [i.label for i in items]


# --- the gutter zone: model-written text, in the interface's order ----------------------------


def test_the_items_follow_the_fixed_order_and_show_the_body_ticketctl_sends(tmp_path: Path) -> None:
    d = draft(
        notes="n",
        fields={"A": "1", "B": ["x", "y"], "C": 3},
        ticket_labels=("l1", "l2"),
        assignee="acct-9",
        sprint=drafts.Sprint(selector="open", name="Sprint 4"),
    )
    items = screen_items(planned(d, tmp_path, duplicates=({"code": "d", "message": "K-1: t"},)))
    assert labels(items) == [
        "title", "body", "notes", "field A", "field B", "field C", "labels", "assignee",
        "sprint", "possible duplicates",
    ]  # fmt: skip
    by = {i.label: i.text for i in items}
    assert by["body"] == "the body as sent"  # the plan's text, attribution paragraph included
    assert by["field B"] == "x, y" and by["field C"] == "3"
    assert by["labels"] == "l1, l2" and by["assignee"] == "acct-9"
    assert by["sprint"] == "Sprint 4"


def test_me_and_none_are_facts_not_items(tmp_path: Path) -> None:
    for who in ("me", "none", None):
        assert "assignee" not in labels(screen_items(planned(draft(assignee=who), tmp_path)))


def test_a_blocked_screen_shows_the_reason_and_the_closed_hint(tmp_path: Path) -> None:
    answer = tc.CreatePlan(
        "blocked",
        blocked=tc.Blocked("invalid_request", "empty_body", "the body\x1b[2J is empty"),
    )
    items = screen_items(planned(draft(), tmp_path, answer))
    reason = next(i for i in items if i.label == "reason")
    assert "\x1b" not in reason.text
    assert reason.text.endswith("press e to edit the body")
    assert next(i for i in items if i.label == "body").text == "Stored body"  # no plan: the draft's


def test_the_existing_ticket_is_one_item(tmp_path: Path) -> None:
    answer = tc.CreatePlan("already_created", existing_key="PROJ-7")
    got = planned(draft(), tmp_path, answer, existing=tc.Ticket("PROJ-7", "Bug", "Old title"))
    assert next(i for i in screen_items(got) if i.label == "existing ticket").text == (
        "Bug: Old title"
    )


# --- suggestions of fixed_field_changed --------------------------------------------------------


def suggestions(d: Draft, tmp_path: Path) -> dict[str, str]:
    return {
        i.label.removeprefix("suggested "): i.text
        for i in screen_items(planned(d, tmp_path))
        if i.label.startswith("suggested ")
    }


def test_a_type_suggestion_shows_the_artifacts_value_until_it_is_adopted(tmp_path: Path) -> None:
    w = (DraftWarning("fixed_field_changed", "type", "Bug"),)
    assert suggestions(draft(type="Task", warnings=w), tmp_path) == {"type": "Bug"}
    assert suggestions(draft(type="Bug", warnings=w), tmp_path) == {}


def test_a_parent_suggestion_gives_none_when_the_artifact_dropped_it(tmp_path: Path) -> None:
    w = (DraftWarning("fixed_field_changed", "parent", None),)
    assert suggestions(draft(parent="PROJ-1", warnings=w), tmp_path) == {"parent": "none"}
    assert suggestions(draft(parent=None, warnings=w), tmp_path) == {}


def test_a_label_suggestion_lists_the_artifacts_labels_or_omitted_and_the_fixed_ones(
    tmp_path: Path,
) -> None:
    seed = drafts.Seed(ticket_labels=("fix1", "fix2"))
    given = (DraftWarning("fixed_field_changed", "ticket_labels", "a, b"),)
    assert suggestions(draft(ticket_labels=("fix1",), seed=seed, warnings=given), tmp_path) == {
        "ticket_labels": "a, b"
    }
    omitted = (DraftWarning("fixed_field_changed", "ticket_labels", None),)
    assert suggestions(draft(ticket_labels=("fix1",), seed=seed, warnings=omitted), tmp_path) == {
        "ticket_labels": "omitted fix1, fix2"
    }
    # `create --ticket-label a --ticket-label b` adopts the first
    assert suggestions(draft(ticket_labels=("a", "b"), seed=seed, warnings=given), tmp_path) == {}


# --- the facts ---------------------------------------------------------------------------------


def test_the_facts_come_from_the_planned_draft_and_the_plan(tmp_path: Path) -> None:
    d = draft(
        repo="host/org/repo",
        parent="PROJ-3",
        assignee="acct-9",
        ticket_labels=("a",),
        fields={"X": "1", "Y": "2"},
        overrides=("type", "labels"),
        generation=1,
        attempts=(attempt(1, "unknown", generation=0, ticket_key="PROJ-1"),),
        origin="headless",
    )
    got = fact_values(planned(d, tmp_path))
    assert (got.site, got.project, got.repo, got.type) == ("main", "PROJ", "host/org/repo", "Task")
    assert got.parent == "PROJ-3" and got.assignee == "account id (see above)"
    assert (got.labels, got.fields, got.origin) == (1, 2, "headless")
    assert (
        got.overridden == ("type", "labels") and got.plan == HASH1 and got.title == "Stored title"
    )
    assert dict(got.warnings)["assignee_account"] == 1
    assert got.earlier_attempts == "earlier attempts: 1 (PROJ-1)"  # generation 1 has a past


def test_the_facts_of_a_blocked_screen_have_no_plan_hash(tmp_path: Path) -> None:
    answer = tc.CreatePlan("blocked", blocked=tc.Blocked("invalid_request", "empty_body", "m"))
    got = fact_values(planned(draft(repo=None, assignee="none"), tmp_path, answer))
    assert got.plan == "none" and got.repo == "none" and got.assignee == "none"


@pytest.mark.parametrize(("who", "shown"), [(None, "none"), ("me", "me"), ("none", "none")])
def test_the_assignee_fact(tmp_path: Path, who: str | None, shown: str) -> None:
    assert fact_values(planned(draft(assignee=who), tmp_path)).assignee == shown


def test_duplicates_are_counted_in_the_warnings_fact(tmp_path: Path) -> None:
    dups = ({"code": "duplicate_candidates", "message": "a"}, {"code": "x", "message": "b"})
    got = fact_values(planned(draft(), tmp_path, duplicates=dups))
    assert dict(got.warnings)["duplicate_candidates"] == 2


def test_a_dedupe_key_is_the_drafts_id_and_generation() -> None:
    assert KEY0 == f"ticket-create:{D0}"
