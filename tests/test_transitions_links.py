"""The transitions T20 to T26 of the link step (D-38) and the links rules of T9, T10, T15 to T17.

For a draft that holds no link, T1 to T19 are exactly as before (``test_transitions.py``); a draft
that holds links is moved by T20 or T21 in place of T11 or T15, and every link result goes through
T22 or T23. The stored status always equals ``rest_status``.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ticket_create import drafts, transitions
from ticket_create.drafts import (
    Draft,
    Link,
    Sprint,
    get_draft,
    insert_attempt,
    rest_status,
    update_draft,
)
from ticket_create.state import Store, open_store
from ticket_create.transitions import TABLE, Refused, UndefinedTransition

from .test_transitions import D0, SHA, apply, build


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}
    with open_store(env) as s:
        yield s


A = Link("Blocks", "outward", "PROJ-1")
B = Link("Relates", "inward", "PROJ-2")
C = Link("Clones", "inward", "PROJ-3")


def row(store: Store) -> Draft:
    got = get_draft(store.conn, D0)
    assert got is not None
    return got


def with_links(
    store: Store, status: str, held: tuple[Link, ...] = (A, B), steps: tuple[str, ...] = ()
) -> Draft:
    """A draft of ``status`` that holds ``held`` (their steps as ``steps`` says, else by status)."""
    base = {"links_failed": "created"}.get(status, status)
    build(store, base)
    fixed = tuple(
        replace(link, step=steps[i] if steps else _default_step(status))
        for i, link in enumerate(held)
    )
    changes: dict[str, object] = {"links": fixed}
    if status == "links_failed":
        changes["status"] = "links_failed"
    update_draft(store.conn, D0, changes)
    return row(store)


def _default_step(status: str) -> str:
    if status in ("created", "sprint_failed", "links_failed"):
        return "pending"
    return "none"


# --- the table ---------------------------------------------------------------------------------


def test_the_table_holds_t1_to_t26_in_order() -> None:
    assert list(TABLE) == [f"T{n}" for n in range(1, 27)]


def test_the_sources_and_targets_of_the_link_rows_are_the_documented_ones() -> None:
    every = drafts.STATUSES
    assert TABLE["T20"].sources == {"unknown"}
    assert TABLE["T21"].sources == {"ready", "unknown", "created", "sprint_failed", "links_failed"}
    assert TABLE["T22"].sources == {"sprint_failed", "links_failed"}
    assert TABLE["T23"].sources == {"created", "sprint_failed", "links_failed"}
    assert TABLE["T24"].sources == TABLE["T25"].sources == TABLE["T26"].sources == {"links_failed"}
    assert TABLE["T25"].targets == {"unknown"} and TABLE["T24"].targets == {"unchanged"}
    assert {s for s in every if s not in TABLE["T18"].sources} == set()  # any status, links too


# --- T20 and T21 --------------------------------------------------------------------------------


def unknown_with_links(store: Store, held: tuple[Link, ...] = (A, B)) -> Draft:
    build(store, "unknown")
    update_draft(store.conn, D0, {"links": held})
    return row(store)


def test_t20_lands_the_ticket_and_sets_every_link_pending(store: Store) -> None:
    unknown_with_links(store)
    apply(store.conn, D0, "T20", attempt_n=1, outcome="created", ticket_key="PROJ-9")
    after = row(store)
    assert [x.step for x in after.links] == ["pending", "pending"]
    assert after.created_key == "PROJ-9" and after.status == "links_failed"
    assert after.status == rest_status(after)
    assert [a.outcome for a in after.attempts] == ["created"]


def test_t20_with_an_unfinished_sprint_step_leaves_sprint_failed(store: Store) -> None:
    unknown_with_links(store)
    update_draft(store.conn, D0, {"sprint": Sprint(selector="open")})
    apply(store.conn, D0, "T20", attempt_n=1, outcome="created", ticket_key="PROJ-9")
    assert row(store).status == "sprint_failed"
    assert [x.step for x in row(store).links] == ["pending", "pending"]


def test_t11_and_t15_refuse_a_draft_that_holds_links_and_t20_t21_refuse_one_that_does_not(
    store: Store,
) -> None:
    unknown_with_links(store)
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T11", attempt_n=1, outcome="created", ticket_key="PROJ-9")
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T15", ticket_key="PROJ-9")
    update_draft(store.conn, D0, {"links": ()})
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T20", attempt_n=1, outcome="created", ticket_key="PROJ-9")
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T21", ticket_key="PROJ-9")


@pytest.mark.parametrize("status", ["ready", "unknown"])
def test_t21_accepts_and_sets_every_link_pending(store: Store, status: str) -> None:
    with_links(store, status)
    apply(store.conn, D0, "T21", ticket_key="PROJ-9")
    after = row(store)
    assert after.created_key == "PROJ-9" and after.status == "links_failed"
    assert [x.step for x in after.links] == ["pending", "pending"]


@pytest.mark.parametrize("status", ["created", "sprint_failed", "links_failed"])
def test_t21_from_a_draft_with_a_ticket_is_defined_under_again_only(
    store: Store, status: str
) -> None:
    with_links(store, status, steps=("done", "failed"))
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T21", ticket_key="PROJ-9")
    apply(store.conn, D0, "T21", ticket_key="PROJ-9", again=True, links=(C,))
    after = row(store)
    assert after.generation == 1 and [(x.type, x.step) for x in after.links] == [
        ("Clones", "pending")
    ]
    assert after.status == "links_failed"


def test_again_never_copies_a_done_link_as_done(store: Store) -> None:
    with_links(store, "links_failed", steps=("done", "failed"))
    apply(store.conn, D0, "T21", ticket_key="PROJ-9", again=True)  # no --link: the stored ones
    assert [x.step for x in row(store).links] == ["pending", "pending"]


# --- T22 and T23 --------------------------------------------------------------------------------


def test_t22_records_one_links_result_and_the_status_follows_rest_status(store: Store) -> None:
    with_links(store, "links_failed")
    apply(store.conn, D0, "T22", n=1, step="done")
    assert [x.step for x in row(store).links] == ["done", "pending"]
    assert row(store).status == "links_failed"
    apply(store.conn, D0, "T22", n=2, step="done")
    after = row(store)
    assert after.status == "created" == rest_status(after)


def test_t22_failed_keeps_links_failed_and_leaves_the_later_links_pending(store: Store) -> None:
    with_links(store, "links_failed")
    apply(store.conn, D0, "T22", n=1, step="failed")
    assert [x.step for x in row(store).links] == ["failed", "pending"]
    assert row(store).status == "links_failed"


@pytest.mark.parametrize("bad", [0, 3, True, "1"])
def test_t22_refuses_a_link_number_that_is_not_a_link(store: Store, bad: Any) -> None:
    with_links(store, "links_failed")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T22", n=bad, step="done")


def test_t22_refuses_a_step_that_is_not_an_end(store: Store) -> None:
    with_links(store, "links_failed")
    for step in ("pending", "none", "unknown"):
        with pytest.raises(ValueError):
            apply(store.conn, D0, "T22", n=1, step=step)


def test_t23_replaces_the_links_not_done_and_keeps_the_done_ones(store: Store) -> None:
    with_links(store, "links_failed", steps=("done", "failed"))
    apply(store.conn, D0, "T23", links=(A, C))
    after = row(store)
    assert [(x.type, x.step) for x in after.links] == [("Blocks", "done"), ("Clones", "pending")]
    assert "links" in after.overrides and after.status == "links_failed"


def test_t23_on_a_created_draft_makes_it_links_failed_then_created(store: Store) -> None:
    build(store, "created")
    apply(store.conn, D0, "T23", links=(A,))
    assert row(store).status == "links_failed"
    apply(store.conn, D0, "T23", n=1, step="done")
    assert row(store).status == "created"


def test_t23_takes_the_edit_or_a_result_never_both_or_neither(store: Store) -> None:
    with_links(store, "links_failed")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T23")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T23", links=(A,), n=1, step="done")


def test_t23_refuses_more_than_five_links(store: Store) -> None:
    with_links(store, "links_failed", steps=("done", "done"))
    many = tuple(Link("T", "inward", f"PROJ-{n}") for n in range(10, 16))
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T23", links=many)
    assert len(row(store).links) == 2  # nothing was saved


def test_t23_records_a_sprint_only_run_on_a_links_failed_draft_through_rest_status(
    store: Store,
) -> None:
    with_links(store, "links_failed")
    apply(
        store.conn,
        D0,
        "T23",
        sprint={
            "step": "done",
            "sprint_id": "7",
            "sprint_name": "S",
            "board": None,
            "selector": "7",
        },
    )
    after = row(store)
    assert after.sprint.step == "done" and after.sprint.id == "7"
    assert after.status == "links_failed"  # the links are still pending: never `created`


def test_t16_and_t17_end_in_rest_status_for_a_draft_that_holds_links(store: Store) -> None:
    build(store, "sprint_failed")
    update_draft(store.conn, D0, {"links": (replace(A, step="pending"),)})
    apply(store.conn, D0, "T17", succeeded=True)
    after = row(store)
    assert after.sprint.step == "done" and after.status == "links_failed"  # never `created`


def test_a_failed_sprint_step_of_a_draft_with_links_leaves_sprint_failed_first(
    store: Store,
) -> None:
    build(store, "sprint_failed")
    update_draft(store.conn, D0, {"links": (replace(A, step="pending"),)})
    apply(store.conn, D0, "T16", step="failed")
    assert row(store).status == "sprint_failed"  # the sprint first, whatever the links


# --- T24, T25, T26 and the links of T9 and T10 ---------------------------------------------------


def test_t9_saves_links_on_a_draft_without_a_ticket_and_lists_them_as_overridden(
    store: Store,
) -> None:
    build(store, "ready")
    apply(store.conn, D0, "T9", edits={"links": (A, B)})
    after = row(store)
    assert after.links == (A, B) and "links" in after.overrides


def test_t9_refuses_a_links_edit_once_a_ticket_exists(store: Store) -> None:
    build(store, "created")
    with pytest.raises(UndefinedTransition):
        apply(store.conn, D0, "T9", edits={"links": (A,)})


def test_t9_and_t24_under_again_leave_the_stored_links_alone(store: Store) -> None:
    with_links(store, "links_failed", steps=("done", "failed"))
    before = row(store)
    got = apply(store.conn, D0, "T24", edits={"links": (C,)}, again=True)
    assert got.draft is not None and got.draft.links == before.links
    assert not got.changed  # nothing else was edited


def test_t10_under_again_resets_and_replaces_the_links(store: Store) -> None:
    build(store, "ready")
    update_draft(store.conn, D0, {"links": (A, B), "status": "unknown"})
    insert_attempt(store.conn, D0, plan_sha256=SHA, body_sha256="b" * 64)
    update_draft(store.conn, D0, {"created_key": "PROJ-1", "created_url": None})
    # an unknown draft with a ticket recorded by accept: --again makes a new generation
    got = apply(store.conn, D0, "T10", plan_sha256=SHA, again=True, links=(C,))
    assert got.draft is not None
    assert [(x.type, x.step) for x in got.draft.links] == [("Clones", "none")]
    assert got.draft.generation == 1 and got.draft.created_key is None


def test_t25_is_t10_for_links_failed_and_needs_again(store: Store) -> None:
    with_links(store, "links_failed", steps=("done", "failed"))
    with pytest.raises(Refused):
        apply(store.conn, D0, "T25", plan_sha256=SHA)
    got = apply(store.conn, D0, "T25", plan_sha256=SHA, again=True)
    assert got.draft is not None and got.draft.status == "unknown"
    assert [x.step for x in got.draft.links] == ["none", "none"]  # reset, never copied as done
    assert [a.outcome for a in got.draft.attempts][-1] == "unknown"


def test_t10_refuses_links_without_again(store: Store) -> None:
    build(store, "ready")
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T10", plan_sha256=SHA, links=(A,))


def test_t26_refuses_a_continuation_of_a_links_failed_draft(store: Store) -> None:
    with_links(store, "links_failed")
    with pytest.raises(Refused) as exc:
        apply(store.conn, D0, "T26")
    assert exc.value.reason == "already_created"


@pytest.mark.parametrize("tid", ["T18", "T19"])
def test_discard_and_prune_delete_a_links_failed_draft_without_touching_the_ticket(
    store: Store, tid: str
) -> None:
    with_links(store, "links_failed")
    kw: dict[str, Any] = {"live": False}
    if tid == "T19":
        kw |= {"locked": False, "cutoff": "9999-01-01T00:00:00.000000Z"}
    apply(store.conn, D0, tid, **kw)
    assert get_draft(store.conn, D0) is None
    assert store.conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0


def test_a_transition_that_is_not_defined_for_links_failed_is_refused(store: Store) -> None:
    with_links(store, "links_failed")
    for tid in ("T3", "T5", "T6", "T10", "T11", "T12", "T13", "T14", "T15", "T20"):
        assert "links_failed" not in transitions.TABLE[tid].sources or tid == "T21", tid


def test_a_stored_link_edit_that_breaks_the_grammar_is_refused(store: Store) -> None:
    build(store, "ready")
    for bad in (
        Link("a:b", "outward", "PROJ-1"),
        Link("Blocks", "up", "PROJ-1"),
        Link("Blocks", "outward", "proj-1"),
        Link("Blocks", "outward", "PROJ-1\n"),
        Link("Blocks\n", "outward", "PROJ-1"),
        Link("-x", "outward", "PROJ-1"),
    ):
        with pytest.raises(ValueError):
            apply(store.conn, D0, "T9", edits={"links": (bad,)})
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T9", edits={"links": (A, A)})  # no link twice
    with pytest.raises(ValueError):
        apply(store.conn, D0, "T9", edits={"links": (A, Link("BLOCKS", "outward", "PROJ-1"))})
    assert row(store).links == ()
