"""``list``, ``show`` and ``discard`` against a real store and the fake agent-spawn."""

from __future__ import annotations

import json

import pytest

from tests.manage_support import AGENT, CSESSION, World, did, mkagent
from ticket_create import audit, log

T = "2026-01-0{}T00:00:00.000000Z"


# --- list ----------------------------------------------------------------------------------


def test_list_empty(world: World) -> None:
    code, doc, _ = world.run("list", schema="cli/list.json")
    assert (code, doc) == (0, {"drafts": []})


def test_list_newest_first_hides_created_and_has_no_secrets(world: World) -> None:
    world.listing([])
    world.draft(1, "ready", created=T.format(1), title="old")
    world.draft(2, "failed", created=T.format(3), title="new")
    world.draft(3, "created", created=T.format(2))
    code, doc, _ = world.run("list", schema="cli/list.json")
    assert code == 0
    assert [d["draft_id"] for d in doc["drafts"]] == [did(2), did(1)]
    assert doc["drafts"][0]["agent"] == "none" and doc["drafts"][0]["agent_id"] is None
    assert "run_token" not in json.dumps(doc) and "body" not in json.dumps(doc)
    code, doc, _ = world.run("list", "--all", schema="cli/list.json")
    assert [d["draft_id"] for d in doc["drafts"]] == [did(2), did(3), did(1)]


def test_list_no_agents_is_offline(world: World) -> None:
    world.draft(1, "ready", agent_id=AGENT)
    code, doc, _ = world.run("list", "--no-agents", schema="cli/list.json")
    assert code == 0 and doc["drafts"][0]["agent"] is None
    assert doc["drafts"][0]["agent_id"] == AGENT
    assert world.spawn_calls() == []


@pytest.mark.parametrize(
    ("agent_status", "shown"),
    [("live", "live"), ("launching", "live"), ("parked", "parked"), ("torn_down", "none")],
)
def test_list_agent_column(world: World, agent_status: str, shown: str) -> None:
    d = world.draft(1, "ready", agent_id=AGENT)
    world.show_agent(agent_status, d)
    _, doc, _ = world.run("list", schema="cli/list.json")
    assert doc["drafts"][0]["agent"] == shown


def test_list_agent_found_by_label_when_none_is_stored(world: World) -> None:
    d = world.draft(1, "ready")
    world.listing([mkagent("parked", draft=d)])
    _, doc, _ = world.run("list", schema="cli/list.json")
    assert doc["drafts"][0]["agent"] == "parked"
    assert doc["drafts"][0]["agent_id"] is None


def test_list_lookup_failure_is_unknown_and_never_fails_the_call(world: World) -> None:
    world.draft(1, "ready", agent_id=AGENT)
    world.sc.add("agent-spawn", match=["show"], exit=1, stderr="boom", times=None)
    code, doc, err = world.run("list", schema="cli/list.json")
    assert code == 0 and doc["drafts"][0]["agent"] == "unknown"
    assert "boom" not in err


def test_list_orphan_when_nothing_holds_a_drafting_row(world: World) -> None:
    world.listing([])
    world.draft(1, "drafting")
    _, doc, _ = world.run("list", schema="cli/list.json")
    assert doc["drafts"][0]["status"] == "orphan"


def test_list_drafting_stays_drafting_while_the_lease_is_held(world: World) -> None:
    world.listing([])
    d = world.draft(1, "drafting")
    world.hold(d)
    _, doc, _ = world.run("list", schema="cli/list.json")
    assert doc["drafts"][0]["status"] == "drafting"


def test_list_drafting_stays_drafting_with_a_live_agent(world: World) -> None:
    d = world.draft(1, "drafting", agent_id=AGENT)
    world.show_agent("live", d)
    _, doc, _ = world.run("list", schema="cli/list.json")
    assert (doc["drafts"][0]["status"], doc["drafts"][0]["agent"]) == ("drafting", "live")


def test_list_drafting_with_a_parked_agent_is_an_orphan(world: World) -> None:
    d = world.draft(1, "drafting", agent_id=AGENT)
    world.show_agent("parked", d)
    _, doc, _ = world.run("list", schema="cli/list.json")
    assert (doc["drafts"][0]["status"], doc["drafts"][0]["agent"]) == ("orphan", "parked")


def test_list_drafting_stays_drafting_when_the_agent_is_unknown(world: World) -> None:
    world.draft(1, "drafting", agent_id=AGENT)
    world.sc.add("agent-spawn", match=["show"], exit=1, times=None)
    _, doc, _ = world.run("list", schema="cli/list.json")
    assert (doc["drafts"][0]["status"], doc["drafts"][0]["agent"]) == ("drafting", "unknown")


def test_list_no_agents_orphan_is_decided_by_the_lease_alone(world: World) -> None:
    world.draft(1, "drafting")
    held = world.draft(2, "drafting")
    world.hold(held)
    _, doc, _ = world.run("list", "--no-agents", schema="cli/list.json")
    by_id = {d["draft_id"]: d["status"] for d in doc["drafts"]}
    assert by_id == {did(1): "orphan", did(2): "drafting"}


def test_list_status_filter_orphan_and_drafting(world: World) -> None:
    world.listing([])
    world.draft(1, "drafting")
    held = world.draft(2, "drafting")
    world.hold(held)
    world.draft(3, "ready")
    _, doc, _ = world.run("list", "--status", "orphan", schema="cli/list.json")
    assert [d["draft_id"] for d in doc["drafts"]] == [did(1)]
    _, doc, _ = world.run("list", "--status", "drafting", schema="cli/list.json")
    assert [d["draft_id"] for d in doc["drafts"]] == [did(2)]
    _, doc, _ = world.run("list", "--status", "orphan", "--status", "ready", schema="cli/list.json")
    assert {d["draft_id"] for d in doc["drafts"]} == {did(1), did(3)}


def test_list_explicit_created_status_shows_created(world: World) -> None:
    world.listing([])
    world.draft(1, "created")
    _, doc, _ = world.run("list", "--status", "created", schema="cli/list.json")
    assert len(doc["drafts"]) == 1


def test_list_origin_and_limit(world: World) -> None:
    world.listing([])
    world.draft(1, "ready", origin="headless", created=T.format(1))
    world.draft(2, "ready", created=T.format(2))
    world.draft(3, "ready", origin="headless", created=T.format(3))
    _, doc, _ = world.run("list", "--origin", "headless", schema="cli/list.json")
    assert [d["draft_id"] for d in doc["drafts"]] == [did(3), did(1)]
    _, doc, _ = world.run("list", "--limit", "2", schema="cli/list.json")
    assert [d["draft_id"] for d in doc["drafts"]] == [did(3), did(2)]


def test_list_limit_counts_after_the_orphan_filter(world: World) -> None:
    world.listing([])
    world.draft(1, "drafting", created=T.format(1))
    held = world.draft(2, "drafting", created=T.format(2))
    world.hold(held)
    _, doc, _ = world.run("list", "--status", "orphan", "--limit", "1", schema="cli/list.json")
    assert [d["draft_id"] for d in doc["drafts"]] == [did(1)]


@pytest.mark.parametrize("value", ["0", "501", "-1", "x", ""])
def test_list_limit_grammar(world: World, value: str) -> None:
    assert world.run("list", "--limit", value)[0] == 2


def test_list_text_is_sanitized_and_one_line_per_draft(world: World) -> None:
    world.listing([])
    world.draft(1, "ready", title="evil\x1b[31m title\ninjected row")
    code, text, _ = world.run("list")
    assert code == 0 and "\x1b" not in text
    assert len(text.strip().splitlines()) == 1
    assert did(1)[:8] in text


def test_list_json_is_ascii_and_valid_for_non_ascii_titles(world: World) -> None:
    world.listing([])
    world.draft(1, "ready", title="café ‮")
    code, doc, _ = world.run("list", schema="cli/list.json")
    assert code == 0 and "‮" not in doc["drafts"][0]["title"]


def test_list_takes_no_lease_and_writes_nothing(world: World) -> None:
    world.listing([])
    world.draft(1, "drafting")
    before = world.store.conn.execute("SELECT * FROM drafts").fetchall()
    world.run("list")
    assert world.store.conn.execute("SELECT count(*) FROM lease").fetchone() == (0,)
    assert world.store.conn.execute("SELECT * FROM drafts").fetchall() == before


# --- show ----------------------------------------------------------------------------------


def test_show_prints_the_draft_without_body_or_token(world: World) -> None:
    d = world.draft(1, "ready", title="A title")
    code, doc, _ = world.run("show", d, schema="cli/show.json")
    assert code == 0
    assert doc["draft"]["title"] == "A title" and "body_md" not in doc["draft"]
    assert doc["draft"]["sizes"]["body"] == len("Stored body")
    assert "run_token" not in json.dumps(doc)


def test_show_body_flag_adds_the_body(world: World) -> None:
    d = world.draft(1, "ready")
    _, doc, _ = world.run("show", d, "--body", schema="cli/show.json")
    assert doc["draft"]["body_md"] == "Stored body"


def test_show_resolves_a_prefix_and_rejects_bad_ones(world: World) -> None:
    d = world.draft(1)
    assert world.run("show", d[:6], schema="cli/show.json")[1]["draft"]["draft_id"] == d
    assert world.run("show", d[:5])[0] == 2
    assert world.run("show", "ff" * 16)[0] == 10


def test_show_ambiguous_prefix_lists_sorted_candidates(world: World) -> None:
    from tests.test_transitions import build

    a, b = "ab12cd" + "0" * 26, "ab12cd" + "1" * 26
    build(world.store, "ready", b)
    build(world.store, "ready", a)
    code, doc, _ = world.run("show", "ab12cd", schema="cli/show.json")
    assert code == 21 and doc["error"]["details"]["candidates"] == [a, b]


def test_show_field_prints_one_value_as_text(world: World) -> None:
    d = world.draft(1, "ready", title="A title")
    assert world.run("show", d, "--field", "title") == (0, "A title\n", "")
    assert world.run("show", d, "--field", "body_md")[1] == "Stored body\n"
    assert world.run("show", d, "--field", "status")[1] == "ready\n"
    assert world.run("show", d, "--field", "ticket_labels")[1] == "[]\n"


def test_show_field_value_is_sanitized(world: World) -> None:
    d = world.draft(1, "ready")
    world.store.conn.execute("UPDATE drafts SET title = ? WHERE draft_id = ?", ("a\x1b[2Jb", d))
    code, text, _ = world.run("show", d, "--field", "title")
    assert code == 0 and "\x1b" not in text


def test_show_field_errors(world: World) -> None:
    d = world.draft(1)
    assert world.run("show", d, "--field", "nope")[0] == 2
    assert world.run("show", d, "--field", "run_token")[0] == 2
    assert world.run("show", d, "--field", "title", "--json")[0] == 2
    assert world.run("show", d, "--field", "title", "--body")[0] == 2


def test_show_text_has_the_hint_for_a_parked_agent_only(world: World) -> None:
    d = world.draft(1, "failed", agent_id=AGENT)
    world.show_agent("parked", d)
    code, text, _ = world.run("show", d)
    assert code == 0 and f"agent-spawn show {AGENT} shows the session's last report" in text
    assert "run_token" not in text and AGENT in text
    d2 = world.draft(2, "failed", agent_id="ag-bcdefghi")
    world.show_agent("torn_down", d2, agent_id="ag-bcdefghi")
    assert "last report" not in world.run("show", d2)[1]


def test_show_survives_an_agent_lookup_failure(world: World) -> None:
    d = world.draft(1, "failed", agent_id=AGENT)
    world.sc.add("agent-spawn", match=["show"], exit=1, times=None)
    code, text, _ = world.run("show", d)
    assert code == 0 and "last report" not in text


def test_show_text_is_sanitized_and_shows_attempts(world: World) -> None:
    d = world.draft(1, "created")
    world.store.conn.execute("UPDATE drafts SET title = ? WHERE draft_id = ?", ("t\x1b[2Jt", d))
    code, text, _ = world.run("show", d)
    assert code == 0 and "\x1b" not in text and "PROJ-1" in text


# --- discard -------------------------------------------------------------------------------


def test_discard_yes_deletes_rows_attempts_and_lease_rows(world: World) -> None:
    a = world.draft(1, "created")
    b = world.draft(2, "ready")
    world.listing([])
    code, doc, _ = world.run("discard", a, b, "--yes", schema="cli/discard.json")
    assert code == 0
    assert doc["results"] == [
        {"draft_id": x, "result": "discarded", "reason": None, "agent": "none", "csession_id": None}
        for x in (a, b)
    ]
    assert world.ids() == []
    assert world.store.conn.execute("SELECT count(*) FROM attempts").fetchone() == (0,)
    assert world.store.conn.execute("SELECT count(*) FROM lease").fetchone() == (0,)


def test_discard_without_human_and_without_yes_is_13_and_changes_nothing(world: World) -> None:
    d = world.draft(1)
    code, doc, _ = world.run("discard", d, schema="cli/discard.json")
    assert code == 13 and doc["error"]["code"] == "needs_human"
    assert world.ids() == [d] and world.spawn_calls() == []


def test_discard_asks_once_per_call_on_a_terminal(world: World) -> None:
    a, b = world.draft(1), world.draft(2)
    world.listing([])
    world.answers = [True]
    code, _, _ = world.run("discard", a, b, human=True)
    assert code == 0 and world.questions == ["Discard 2 draft(s)? [y/N] "]
    assert world.ids() == []


def test_discard_declined_exits_20_and_changes_nothing(world: World) -> None:
    d = world.draft(1)
    world.answers = [False]
    code, doc, _ = world.run("discard", d, schema="cli/discard.json", human=True)
    assert code == 20 and doc["error"]["reason"] == "declined"
    assert world.ids() == [d]


def test_discard_yes_skips_the_question_even_with_a_human(world: World) -> None:
    d = world.draft(1)
    world.listing([])
    assert world.run("discard", d, "--yes", human=True)[0] == 0
    assert world.questions == []


def test_discard_prompt_for_an_unknown_draft_says_a_ticket_may_exist(world: World) -> None:
    d = world.draft(1, "unknown")
    world.listing([])
    world.answers = [True]
    assert world.run("discard", d, human=True)[0] == 0
    assert "ticket may exist" in world.questions[0]


def test_discard_auto_actor_may_use_yes(world: World) -> None:
    d = world.draft(1)
    world.listing([])
    assert world.run("discard", d, "--yes", "--actor", "auto:bot")[0] == 0


def test_discard_refuses_a_held_lease_and_still_discards_the_others(world: World) -> None:
    held, free = world.draft(1), world.draft(2)
    world.hold(held)
    world.listing([])
    code, doc, _ = world.run("discard", held, free, "--yes", schema="cli/discard.json")
    assert code == 20 and doc["error"]["code"] == "refused"
    assert [(r["draft_id"], r["result"], r["reason"]) for r in doc["results"]] == [
        (held, "refused", "live"),
        (free, "discarded", None),
    ]
    assert world.ids() == [held]


def test_discard_refusal_text_lists_every_item(world: World) -> None:
    held, free = world.draft(1), world.draft(2)
    world.hold(held)
    world.listing([])
    code, _, err = world.run("discard", held, free, "--yes")
    assert code == 20 and held in err and free in err and "refused" in err


def test_discard_refuses_a_live_agent_for_any_status(world: World) -> None:
    d = world.draft(1, "failed", agent_id=AGENT)
    world.show_agent("live", d)
    code, doc, _ = world.run("discard", d, "--yes", schema="cli/discard.json")
    assert code == 20 and doc["results"][0]["result"] == "refused"
    assert world.ids() == [d]
    assert not any(c[0] == "teardown" for c in world.spawn_calls())


def test_discard_tears_down_the_parked_agent_and_prints_the_forget_hint(world: World) -> None:
    d = world.draft(1, "failed", agent_id=AGENT)
    world.show_agent("parked", d)
    world.teardown()
    code, doc, _ = world.run("discard", d, "--yes", schema="cli/discard.json")
    assert code == 0
    assert doc["results"][0] | {"draft_id": d} == {
        "draft_id": d,
        "result": "discarded",
        "reason": None,
        "agent": "torn_down",
        "csession_id": CSESSION,
    }
    assert world.ids() == []
    code, text, _ = world.run("discard", d, "--yes")
    assert code == 10


def test_discard_text_has_the_forget_hint(world: World) -> None:
    d = world.draft(1, "failed", agent_id=AGENT)
    world.show_agent("parked", d)
    world.teardown()
    code, text, _ = world.run("discard", d, "--yes")
    assert code == 0 and f"claude-session forget --purge {CSESSION}" in text


def test_discard_a_torn_down_agent_needs_no_teardown(world: World) -> None:
    d = world.draft(1, "failed", agent_id=AGENT)
    world.show_agent("torn_down", d)
    code, doc, _ = world.run("discard", d, "--yes", schema="cli/discard.json")
    assert code == 0 and doc["results"][0]["agent"] == "none"
    assert not any(c[0] == "teardown" for c in world.spawn_calls())


def test_discard_teardown_exit_10_counts_as_gone(world: World) -> None:
    d = world.draft(1, "failed", agent_id=AGENT)
    world.show_agent("parked", d)
    world.teardown(gone=True)
    code, doc, _ = world.run("discard", d, "--yes", schema="cli/discard.json")
    assert code == 0 and doc["results"][0]["agent"] == "torn_down"


def test_discard_failed_teardown_keeps_the_row(world: World) -> None:
    d = world.draft(1, "failed", agent_id=AGENT)
    world.show_agent("parked", d)
    world.sc.add("agent-spawn", match=["teardown", AGENT], exit=1, stderr="secret detail")
    code, doc, err = world.run("discard", d, "--yes", schema="cli/discard.json")
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert doc["error"]["details"] == {"tool": "agent-spawn"}
    assert (doc["results"][0]["result"], doc["results"][0]["agent"]) == (
        "teardown_failed",
        "teardown_failed",
    )
    assert world.ids() == [d] and "secret detail" not in err
    assert world.store.conn.execute("SELECT count(*) FROM lease").fetchone() == (0,)


def test_discard_refused_wins_over_a_failed_teardown(world: World) -> None:
    a = world.draft(1, "failed", agent_id=AGENT)
    held = world.draft(2)
    world.hold(held)
    world.show_agent("parked", a)
    world.listing([])
    world.sc.add("agent-spawn", match=["teardown"], exit=1)
    code, doc, _ = world.run("discard", a, held, "--yes", schema="cli/discard.json")
    assert code == 20 and [r["result"] for r in doc["results"]] == ["teardown_failed", "refused"]


def test_discard_lookup_failure_is_12_before_the_draft_is_touched(world: World) -> None:
    d = world.draft(1, "failed", agent_id=AGENT)
    world.sc.add("agent-spawn", match=["show"], exit=1, times=None)
    code, doc, _ = world.run("discard", d, "--yes", schema="cli/discard.json")
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert world.ids() == [d]
    assert world.store.conn.execute("SELECT count(*) FROM lease").fetchone() == (0,)


def test_discard_lookup_failure_reports_items_already_discarded(world: World) -> None:
    ok = world.draft(1, "ready")
    bad = world.draft(2, "failed", agent_id=AGENT)
    world.listing([])
    world.sc.add("agent-spawn", match=["show"], exit=1, times=None)
    code, doc, _ = world.run("discard", ok, bad, "--yes", schema="cli/discard.json")
    assert code == 12 and [(r["draft_id"], r["result"]) for r in doc["results"]] == [
        (ok, "discarded")
    ]
    assert world.ids() == [bad]


def test_discard_unknown_or_ambiguous_ref_exits_before_touching_anything(world: World) -> None:
    d = world.draft(1)
    assert world.run("discard", d, "ee" * 16, "--yes")[0] == 10
    assert world.ids() == [d]
    from tests.test_transitions import build

    build(world.store, "ready", "ab12cd" + "0" * 26)
    build(world.store, "ready", "ab12cd" + "1" * 26)
    assert world.run("discard", d, "ab12cd", "--yes")[0] == 21
    assert d in world.ids()


def test_discard_the_same_draft_twice_is_one_item(world: World) -> None:
    d = world.draft(1)
    world.listing([])
    code, doc, _ = world.run("discard", d, d[:8], "--yes", schema="cli/discard.json")
    assert code == 0 and len(doc["results"]) == 1


def test_discard_a_prefix_resolves_through_the_store(world: World) -> None:
    d = world.draft(1)
    world.listing([])
    assert world.run("discard", d[:6], "--yes")[0] == 0 and world.ids() == []


@pytest.mark.parametrize("status", ["drafting", "failed", "abandoned", "created", "sprint_failed"])
def test_discard_works_for_every_status(world: World, status: str) -> None:
    d = world.draft(1, status)
    world.listing([])
    assert world.run("discard", d, "--yes")[0] == 0 and world.ids() == []


def test_discard_never_touches_the_ticket_or_ticketctl(world: World) -> None:
    d = world.draft(1, "created")
    world.listing([])
    world.run("discard", d, "--yes")
    assert world.sc.calls("ticketctl") == []


def test_discard_logs_counts_without_text(world: World) -> None:
    d = world.draft(1, "ready", title="Secret title text")
    world.listing([])
    world.run("discard", d, "--yes")
    root = world.store.paths.root
    text = (root / "log.jsonl").read_text()
    assert "Secret title text" not in text
    events = log.read(root).records
    cmd = [e for e in events if e["event"] == "command"]
    assert cmd and cmd[-1]["command"] == "discard" and cmd[-1]["counts"] == {"discarded": 1}
    assert cmd[-1]["draft_id"] == d
    assert audit.read(root).records == []


def test_make_spawn_runs_agent_spawn_with_the_short_environment() -> None:
    from types import SimpleNamespace

    from ticket_create.manage import make_spawn

    env = {"PATH": "/x", "HOME": "/h", "SECRET_TOKEN": "s3cret", "XDG_STATE_HOME": "/s"}
    spawn = make_spawn(SimpleNamespace(env=env))  # type: ignore[arg-type]
    assert spawn.program == "agent-spawn"
    assert spawn.env == {"PATH": "/x", "HOME": "/h", "XDG_STATE_HOME": "/s"}


# --- review round 1 ------------------------------------------------------------------------


def test_discard_never_tears_down_an_agent_that_turned_live_after_the_gate(world: World) -> None:
    d = world.draft(1, "failed", agent_id=AGENT)
    world.show_agent("parked", d, times=2)  # the gate's two lookups
    world.show_agent("live", d)  # the lookup under the lease
    world.sc.add("agent-spawn", match=["teardown"], times=None)
    code, doc, _ = world.run("discard", d, "--yes", schema="cli/discard.json")
    assert code == 20 and doc["results"][0]["result"] == "refused"
    assert doc["results"][0]["reason"] == "live"
    assert not any(c[0] == "teardown" for c in world.spawn_calls())
    assert world.ids() == [d]
    assert world.store.conn.execute("SELECT count(*) FROM lease").fetchone() == (0,)


def test_discard_refused_wins_over_a_later_lookup_failure(world: World) -> None:
    held = world.draft(1)
    bad = world.draft(2, "failed", agent_id=AGENT)
    world.hold(held)
    world.sc.add("agent-spawn", match=["show"], exit=1, times=None)
    code, doc, _ = world.run("discard", held, bad, "--yes", schema="cli/discard.json")
    assert code == 20 and doc["error"]["code"] == "refused"
    assert [(r["draft_id"], r["result"]) for r in doc["results"]] == [(held, "refused")]
    assert world.ids() == [held, bad]


def test_discard_reports_an_item_whose_row_could_not_be_deleted_after_the_teardown(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create import transitions

    d = world.draft(1, "failed", agent_id=AGENT)
    world.show_agent("parked", d)
    world.teardown()

    def lost(*a: object, **k: object) -> None:
        raise transitions.LostRace("the row changed")

    monkeypatch.setattr(transitions, "apply", lost)
    code, doc, _ = world.run("discard", d, "--yes", schema="cli/discard.json")
    assert code == 12
    assert doc["results"] == [
        {
            "draft_id": d,
            "result": "teardown_failed",
            "reason": None,
            "agent": "torn_down",
            "csession_id": CSESSION,
        }
    ]
    assert world.ids() == [d]
    assert world.store.conn.execute("SELECT count(*) FROM lease").fetchone() == (0,)


def test_discard_row_kept_after_a_good_teardown_says_the_agent_was_torn_down(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create import transitions

    d = world.draft(1, "failed", agent_id=AGENT)
    world.show_agent("parked", d)
    world.teardown()

    def lost(*a: object, **k: object) -> None:
        raise transitions.LostRace("the row changed")

    monkeypatch.setattr(transitions, "apply", lost)
    code, doc, _ = world.run("discard", d, "--yes", schema="cli/discard.json")
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert doc["error"]["details"] == {"tool": "agent-spawn"}
    message = doc["error"]["message"]
    assert "was torn down" in message and "could not be torn down" not in message
    from ticket_create.manage import _item_text

    text = _item_text(doc["results"])
    assert "could not be torn down" not in text and "was torn down" in text
    assert f"claude-session forget --purge {CSESSION}" in text


def test_discard_question_puts_the_unknown_note_before_the_choice(world: World) -> None:
    d = world.draft(1, "unknown")
    world.listing([])
    world.answers = [True]
    world.run("discard", d, human=True)
    note = "(a ticket may exist for an unknown draft)"
    assert world.questions == [f"Discard 1 draft(s)? {note} [y/N] "]


def test_discard_options_may_sit_between_the_references(world: World) -> None:
    a, b = world.draft(1), world.draft(2)
    world.listing([])
    code, doc, _ = world.run("discard", a, "--yes", b, schema="cli/discard.json")
    assert code == 0 and [r["draft_id"] for r in doc["results"]] == [a, b]
    assert world.ids() == []


def test_quiet_does_not_hide_show_field_or_list(world: World) -> None:
    world.listing([])
    d = world.draft(1, "ready", title="Visible title")
    code, text, _ = world.run("show", d, "--field", "title", "--quiet")
    assert (code, text) == (0, "Visible title\n")
    code, text, _ = world.run("list", "--quiet")
    assert code == 0 and "Visible title" in text


def test_list_ties_on_created_at_are_broken_by_draft_id_descending(world: World) -> None:
    world.listing([])
    for n in (1, 3, 2):
        world.draft(n, "ready", created=T.format(1))
    _, doc, _ = world.run("list", schema="cli/list.json")
    assert [d["draft_id"] for d in doc["drafts"]] == [did(3), did(2), did(1)]


def test_commands_resolve_make_spawn_through_the_module_at_call_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_create import manage

    seen: list[object] = []

    def recording(ctx: object) -> object:
        seen.append(ctx)
        return world.spawn

    monkeypatch.setattr(manage, "make_spawn", recording)
    d = world.draft(1, "ready")
    world.listing([])
    for argv in (("list",), ("show", d), ("prune",), ("discard", d, "--yes")):
        before = len(seen)
        world.run(*argv)
        assert len(seen) == before + 1, argv


# --- a stored repo id over the 255 character limit (issue #106) -------------------------------

LEGACY_REPO = "h.example/" + "a" * 246


def _legacy(world: World, n: int, status: str = "ready", **kw: str) -> str:
    d = world.draft(n, status, **kw)  # type: ignore[arg-type]
    world.store.conn.execute("UPDATE drafts SET repo = ? WHERE draft_id = ?", (LEGACY_REPO, d))
    return d


def test_show_reads_a_legacy_repo_id_over_255_back_as_stored(world: World) -> None:
    d = _legacy(world, 1)
    code, text, _ = world.run("show", d)
    assert code == 0 and f"repo: {LEGACY_REPO}" in text
    code, out, _ = world.run("show", d, "--json")
    assert code == 0 and json.loads(out)["draft"]["repo"] == LEGACY_REPO
    code, text, _ = world.run("show", d, "--field", "repo")
    assert (code, text.strip()) == (0, LEGACY_REPO)


def test_list_reads_a_legacy_repo_id_row_without_failing(world: World) -> None:
    world.listing([])
    d = _legacy(world, 1)
    code, text, _ = world.run("list")
    assert code == 0 and d[:8] in text


def test_discard_removes_a_draft_with_a_legacy_repo_id_over_255(world: World) -> None:
    d = _legacy(world, 1, "failed")
    world.listing([])
    code, doc, _ = world.run("discard", d, "--yes", schema="cli/discard.json")
    assert code == 0 and doc["results"][0]["result"] == "discarded"
    assert world.ids() == []


def test_prune_removes_a_draft_with_a_legacy_repo_id_over_255(world: World) -> None:
    from tests.test_manage_goldens import old

    _legacy(world, 1, "failed", updated=old())
    world.listing([])
    code, _, _ = world.run("prune")
    assert code == 0
    assert world.ids() == []
