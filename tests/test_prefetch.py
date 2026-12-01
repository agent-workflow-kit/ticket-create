"""The prefetch: form facts, near-duplicates and the parent summary (issue #22).

Every call runs the fake ticketctl by absolute path; its JSON is validated against the pinned
schemas when a scenario entry is added. One test per exit code of the "Lower tool exits" table
that the prefetch reads.
"""

from __future__ import annotations

import copy
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from tests.support import Scenario, load_sample
from ticket_create import gateway, prefetch
from ticket_create import ticketctl_client as tc
from ticket_create.errors import CliError

ENV_ERR = "ticketctl/cli/error.json"
GET = load_sample("ticketctl", "get-fields")
SEARCH = load_sample("ticketctl", "search-basic")


def envelope(
    code: str,
    *,
    reason: str | None = None,
    details: dict[str, Any] | None = None,
    message: str = "provider text",
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "reason": reason,
            "retryable": False,
            "retry_after_s": None,
            "outcome_unknown": False,
            "site": "main",
            "key": None,
            "details": details,
        }
    }


class Fixture:
    def __init__(self, tmp: Path) -> None:
        self.sc = Scenario(tmp)
        self.timeouts: list[float] = []

    def make_client(self, timeout: float) -> tc.Client:
        self.timeouts.append(timeout)
        return tc.Client(self.sc.env(), program=self.sc.program("ticketctl"), timeout=timeout)

    def fail(self, match: list[str], exit: int, payload: Any, **kw: Any) -> None:
        self.sc.add("ticketctl", match=match, stdout_json=payload, schema=ENV_ERR, exit=exit, **kw)

    def ok(self, match: list[str], payload: Any, schema: str, **kw: Any) -> None:
        self.sc.add("ticketctl", match=match, stdout_json=payload, schema=schema, **kw)

    def raw(self, match: list[str], exit: int, stdout: str = "", **kw: Any) -> None:
        self.sc.add("ticketctl", match=match, exit=exit, stdout=stdout, **kw)

    def form_ok(self, candidates: list[str] | None = None, fields: Any = None, **kw: Any) -> None:
        details: dict[str, Any] = {}
        if candidates is not None:
            details["candidates"] = candidates
        if fields is not None:
            details["required_fields"] = fields
        self.fail(
            ["create", "--dry-run"],
            22,
            envelope(
                "invalid_request",
                reason="invalid_value" if candidates is not None else "missing_required_fields",
                details=details,
            ),
            **kw,
        )

    def run(self, **kw: Any) -> prefetch.Prefetch:
        base: dict[str, Any] = {
            "site": "main",
            "project": "DEMO",
            "actor": "human:me",
            "type": None,
            "seed": "fix the login page",
            "parent": None,
        }
        return prefetch.run(self.make_client, **{**base, **kw})

    def calls(self) -> list[list[str]]:
        return [c["argv"] for c in self.sc.calls("ticketctl")]


@pytest.fixture
def f(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


# --- the search text ------------------------------------------------------------------


def test_a_search_text_from_an_800_character_seed_is_cut_at_80_characters_on_a_word_boundary() -> (
    None
):
    seed = " ".join(["alpha"] * 160)[:800]
    assert len(seed) == 800
    text = prefetch.search_text(seed)
    assert text is not None
    assert len(text) <= 80
    assert text == " ".join(["alpha"] * 13)  # 13 words = 77 characters; a 14th would pass 80
    assert seed.startswith(text + " ")


def test_a_cut_at_exactly_the_boundary_keeps_the_last_word() -> None:
    text = "a" * 79 + " tail"
    assert prefetch.search_text(text) == "a" * 79
    exact = "b" * 40 + " " + "c" * 39
    assert len(exact) == 80
    assert prefetch.search_text(exact + " more") == exact


def test_a_first_line_of_80_characters_or_fewer_is_kept_whole() -> None:
    assert prefetch.search_text("  short line  \nsecond") == "short line"


def test_one_long_word_is_cut_hard_at_80_characters() -> None:
    assert prefetch.search_text("x" * 800) == "x" * 80


def test_the_search_text_is_the_first_non_empty_line() -> None:
    assert prefetch.search_text("\n  \r\n\t\n  second line \nthird") == "second line"


def test_a_seed_with_no_text_has_no_search_text() -> None:
    for seed in ("", "   \n\t\n", "​​\n\x07", None):
        assert prefetch.search_text(seed) is None


def test_the_search_text_has_no_control_or_invisible_characters() -> None:
    text = prefetch.search_text("fix\x07 the‮login\x00 page​ now")
    assert text == "fix the login page now"


def test_the_search_text_counts_characters_not_bytes() -> None:
    text = prefetch.search_text("é" * 100)
    assert text == "é" * 80


# --- form facts -----------------------------------------------------------------------


def test_the_form_probe_uses_the_invalid_type_when_no_type_is_fixed(f: Fixture) -> None:
    f.form_ok(candidates=["Bug", "Task"])
    got = f.run(seed=None)
    assert got.form_facts == prefetch.FormFacts(types=("Bug", "Task"), required_fields=())
    argv = f.calls()[0]
    assert argv[:2] == ["create", "--dry-run"]
    assert f"--type={prefetch.PROBE_TYPE}" in argv
    assert "--site=main" in argv and "--json" in argv
    assert not any(a.startswith(("--title-file", "--body-file", "--dedupe-key")) for a in argv)


def test_a_fixed_type_gets_its_required_fields(f: Fixture) -> None:
    fields = [{"name": "Component", "kind": "option", "allowed_values": ["A", "B"]}]
    f.form_ok(fields=fields)
    got = f.run(type="Task", seed=None)
    assert got.form_facts is not None
    assert got.form_facts.required_fields == tuple(fields)
    assert "--type=Task" in f.calls()[0]


@pytest.mark.parametrize(
    ("exit", "code", "reason"),
    [
        (22, "invalid_request", "missing_required_fields"),
        (22, "invalid_request", "invalid_value"),
        (10, "not_found", None),
        (2, "usage", "invalid_combination"),
        (21, "ambiguous_field", None),
    ],
)
def test_blocked_answers_of_the_form_probe_are_facts(
    f: Fixture, exit: int, code: str, reason: str | None
) -> None:
    f.fail(
        ["create", "--dry-run"],
        exit,
        envelope(code, reason=reason, details={"candidates": ["Task"]}),
    )
    got = f.run(seed=None)
    assert got.form_facts is not None and got.form_facts.types == ("Task",)
    assert got.warnings == ()


@pytest.mark.parametrize("exit", [12, 11, 13, 20, 1])
def test_a_failed_form_probe_is_the_warning_form_facts_unavailable(f: Fixture, exit: int) -> None:
    f.fail(["create", "--dry-run"], exit, envelope("unavailable"))
    got = f.run(seed=None)
    assert got.form_facts is None
    assert [w["code"] for w in got.warnings] == ["form_facts_unavailable"]
    assert "form" in got.failed


def test_a_ready_plan_or_garbage_from_the_form_probe_is_unavailable(f: Fixture) -> None:
    f.ok(
        ["create", "--dry-run"],
        load_sample("ticketctl", "create-dry-run"),
        "ticketctl/cli/plan.json",
    )
    got = f.run(seed=None)
    assert got.form_facts is None
    assert [w["code"] for w in got.warnings] == ["form_facts_unavailable"]


def test_unreadable_output_from_the_form_probe_is_unavailable(f: Fixture) -> None:
    f.raw(["create", "--dry-run"], 22, "not json")
    got = f.run(seed=None)
    assert got.form_facts is None
    assert [w["code"] for w in got.warnings] == ["form_facts_unavailable"]


def test_a_missing_ticketctl_is_a_warning_for_every_item(tmp_path: Path) -> None:
    sc = Scenario(tmp_path)

    def make(timeout: float) -> tc.Client:
        return tc.Client(sc.env(), program=str(tmp_path / "no-such-ticketctl"), timeout=timeout)

    got = prefetch.run(
        make,
        site="main",
        project="DEMO",
        actor="human:me",
        type=None,
        seed="a seed",
        parent="DEMO-2",
    )
    assert got.form_facts is None and got.duplicates is None and got.parent is None
    assert [w["code"] for w in got.warnings] == ["form_facts_unavailable"]
    assert set(got.failed) == {"form", "duplicates", "parent"}


def test_form_facts_are_sanitized_and_capped(f: Fixture) -> None:
    fields = [
        {"name": f"F{i}\x07", "kind": "option", "allowed_values": [f"v‮{j}" for j in range(5)]}
        for i in range(300)
    ]
    f.fail(
        ["create", "--dry-run"],
        22,
        envelope(
            "invalid_request",
            reason="invalid_value",
            details={
                "candidates": [f"T{i}\x1b[31m" for i in range(500)],
                "required_fields": fields,
            },
        ),
    )
    got = f.run(seed=None)
    facts = got.form_facts
    assert facts is not None
    assert len(facts.types) <= prefetch.MAX_ITEMS
    assert len(facts.required_fields) <= prefetch.MAX_ITEMS
    flat = repr(facts)
    for bad in ("\x07", "\x1b", "‮"):
        assert bad not in flat


# --- near-duplicates ------------------------------------------------------------------


def test_duplicates_list_what_ticketctl_returns(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    f.ok(["search"], SEARCH, "ticketctl/cli/search.json")
    got = f.run(duplicates_limit=10)
    assert got.duplicates is not None
    assert [(r.key, r.title, r.status) for r in got.duplicates] == [
        ("DEMO-1", "Seeded backlog task", "Backlog"),
        ("DEMO-2", "Seeded task in progress", "In Progress"),
        ("DEMO-3", "Seeded finished bug", "Done"),
    ]
    argv = f.calls()[1]
    assert argv[0] == "search"
    for want in (
        "--project=DEMO",
        "--site=main",
        "--status-category=new",
        "--status-category=indeterminate",
        "--limit=10",
        "--fields=key,title,status",
        "--json",
    ):
        assert want in argv


def test_the_search_phrase_travels_in_a_private_file_that_is_deleted(
    f: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f.form_ok(candidates=["Task"])
    f.ok(["search"], SEARCH, "ticketctl/cli/search.json")
    seen: list[dict[str, Any]] = []
    real = gateway.run

    def spy(argv: Any, **kw: Any) -> Any:
        flag = next((a for a in argv if str(a).startswith("--text-file=")), None)
        if flag is not None:
            path = Path(str(flag).split("=", 1)[1])
            seen.append(
                {
                    "path": path,
                    "text": path.read_text(),
                    "mode": stat.S_IMODE(os.lstat(path).st_mode),
                    "dir_mode": stat.S_IMODE(os.lstat(path.parent).st_mode),
                    "argv": " ".join(map(str, argv)),
                    "env": " ".join(kw["env"].values()),
                }
            )
        return real(argv, **kw)

    monkeypatch.setattr(tc.gateway, "run", spy)
    secret = "needle-phrase-for-search " * 2
    f.run(seed=secret + "\nsecond line")
    assert len(seen) == 1
    one = seen[0]
    assert one["text"] == secret.strip()
    assert one["mode"] == 0o600 and one["dir_mode"] == 0o700
    assert "needle-phrase" not in one["argv"].replace(str(one["path"]), "")
    assert "needle-phrase" not in one["env"]
    assert not one["path"].exists() and not one["path"].parent.exists()


def test_the_search_file_is_deleted_when_the_search_fails(
    f: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f.form_ok(candidates=["Task"])
    f.fail(["search"], 12, envelope("unavailable"))
    paths: list[Path] = []
    real = gateway.run

    def spy(argv: Any, **kw: Any) -> Any:
        for a in argv:
            if str(a).startswith("--text-file="):
                paths.append(Path(str(a).split("=", 1)[1]))
        return real(argv, **kw)

    monkeypatch.setattr(tc.gateway, "run", spy)
    f.run()
    assert len(paths) == 1 and not paths[0].parent.exists()


@pytest.mark.parametrize("exit", [12, 11, 10, 2, 21, 1])
def test_a_search_error_yields_no_duplicates_block_and_no_failure(f: Fixture, exit: int) -> None:
    f.form_ok(candidates=["Task"])
    f.fail(["search"], exit, envelope("unavailable"))
    got = f.run()
    assert got.duplicates is None
    assert got.form_facts is not None
    assert got.warnings == ()
    assert got.failed == ("duplicates",)


def test_unreadable_search_output_yields_no_duplicates_block(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    f.raw(["search"], 0, "<html>")
    assert f.run().duplicates is None


def test_a_search_with_no_hits_is_an_empty_listing(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    f.ok(["search"], {"tickets": [], "truncated": False, "next": None}, "ticketctl/cli/search.json")
    assert f.run().duplicates == ()


def test_duplicates_are_capped_at_the_limit_and_sanitized(f: Fixture) -> None:
    rows = copy.deepcopy(SEARCH)
    base = rows["tickets"][0]
    rows["tickets"] = []
    for i in range(30):
        row = copy.deepcopy(base)
        row["key"] = f"DEMO-{i + 1}"
        row["title"] = f"title\x07 {i}‮"
        rows["tickets"].append(row)
    f.form_ok(candidates=["Task"])
    f.ok(["search"], rows, "ticketctl/cli/search.json")
    got = f.run(duplicates_limit=5)
    assert got.duplicates is not None and len(got.duplicates) == 5
    assert "\x07" not in repr(got.duplicates) and "‮" not in repr(got.duplicates)


def test_duplicates_disabled_skips_the_searches(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    got = f.run(duplicates_enabled=False)
    assert got.duplicates is None
    assert all(argv[0] != "search" for argv in f.calls())
    assert got.failed == ()


def test_no_seed_text_means_no_search(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    got = f.run(seed="  \n ​\n")
    assert got.duplicates is None
    assert all(argv[0] != "search" for argv in f.calls())


def test_ticket_create_compares_nothing_it_lists_what_ticketctl_returns(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    f.ok(["search"], SEARCH, "ticketctl/cli/search.json")
    got = f.run(seed="completely unrelated words")
    assert got.duplicates is not None and len(got.duplicates) == 3


# --- the parent summary ---------------------------------------------------------------


def test_the_parent_summary_asks_for_four_fields(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    f.ok(["get"], GET, "ticketctl/cli/get.json")
    got = f.run(parent="DEMO-2", seed=None)
    assert got.parent == tc.Ticket(
        key="DEMO-2", type="Task", title="Seeded task", status="In Progress", url=None
    )
    argv = [a for a in f.calls() if a[0] == "get"][0]
    assert argv[1] == "DEMO-2"
    assert "--fields=key,type,title,status" in argv
    assert "--site=main" in argv and "--json" in argv


def test_a_parent_that_does_not_exist_exits_2_naming_parent(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    f.fail(["get"], 10, envelope("not_found"))
    with pytest.raises(CliError) as e:
        f.run(parent="DEMO-99", seed=None)
    assert e.value.exit_code == 2
    assert (e.value.code, e.value.reason) == ("usage", "invalid_argument")
    assert "--parent" in e.value.message


@pytest.mark.parametrize("exit", [12, 11, 2, 21, 1])
def test_a_failed_parent_read_is_not_a_failure_of_the_draft(f: Fixture, exit: int) -> None:
    f.form_ok(candidates=["Task"])
    f.fail(["get"], exit, envelope("unavailable"))
    got = f.run(parent="DEMO-2", seed=None)
    assert got.parent is None
    assert got.failed == ("parent",)


@pytest.mark.parametrize(
    "parent", ["--x", "demo-1", "DEMO-1\n", "DEMO-", "DEMO-1 --json", "DEMO-1234567890123", ""]
)
def test_a_parent_that_fails_the_key_grammar_is_exit_2_and_calls_nothing(
    f: Fixture, parent: str
) -> None:
    with pytest.raises(CliError) as e:
        f.run(parent=parent, seed=None)
    assert e.value.exit_code == 2 and "--parent" in e.value.message
    assert f.calls() == []


def test_a_parent_title_is_sanitized(f: Fixture) -> None:
    sample = copy.deepcopy(GET)
    sample["tickets"][0]["title"] = "bad\x07 title‮"
    f.form_ok(candidates=["Task"])
    f.ok(["get"], sample, "ticketctl/cli/get.json")
    got = f.run(parent="DEMO-2", seed=None)
    assert got.parent is not None and got.parent.title is not None
    assert "\x07" not in got.parent.title and "‮" not in got.parent.title


def test_no_parent_means_no_get(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    got = f.run(seed=None)
    assert got.parent is None
    assert all(argv[0] != "get" for argv in f.calls())


# --- the budget -----------------------------------------------------------------------


def test_every_call_carries_the_remaining_budget(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    f.ok(["search"], SEARCH, "ticketctl/cli/search.json")
    f.ok(["get"], GET, "ticketctl/cli/get.json")
    clock = iter([0.0, 0.0, 10.0, 25.0, 40.0, 40.0]).__next__
    prefetch.run(
        f.make_client,
        site="main",
        project="DEMO",
        actor="human:me",
        type=None,
        seed="x",
        parent="DEMO-2",
        clock=clock,
    )
    assert f.timeouts == [60.0, 50.0, 35.0]


def test_an_exhausted_budget_skips_the_remaining_calls_with_warnings(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    clock = iter([0.0, 0.0, 61.0, 61.0, 61.0, 61.0]).__next__
    got = prefetch.run(
        f.make_client,
        site="main",
        project="DEMO",
        actor="human:me",
        type=None,
        seed="x",
        parent="DEMO-2",
        clock=clock,
    )
    assert got.form_facts is not None
    assert got.duplicates is None and got.parent is None
    assert set(got.failed) == {"duplicates", "parent"}
    assert [argv[0] for argv in f.calls()] == ["create"]


def test_a_timeout_is_a_warning_not_a_failure(f: Fixture) -> None:
    f.form_ok(candidates=["Task"], delay=5)
    got = prefetch.run(
        f.make_client,
        site="main",
        project="DEMO",
        actor="human:me",
        type=None,
        seed=None,
        parent=None,
        budget=0.5,
    )
    assert got.form_facts is None
    assert [w["code"] for w in got.warnings] == ["form_facts_unavailable"]


# --- the post-draft duplicate check ---------------------------------------------------


def post(f: Fixture, **kw: Any) -> tuple[dict[str, str], ...]:
    base: dict[str, Any] = {"site": "main", "project": "DEMO", "title": "Fix the login page"}
    return prefetch.duplicate_warnings(f.make_client, **{**base, **kw})


def test_the_post_draft_check_gives_one_warning_per_hit(f: Fixture) -> None:
    f.ok(["search"], SEARCH, "ticketctl/cli/search.json")
    got = post(f, limit=2)
    assert [w["code"] for w in got] == ["duplicate_candidates"] * 2
    assert got[0]["message"].startswith("DEMO-1")
    assert "Seeded backlog task" in got[0]["message"]
    assert "--limit=2" in f.calls()[0]


def test_the_post_draft_check_never_raises(f: Fixture) -> None:
    f.fail(["search"], 12, envelope("unavailable"))
    assert post(f) == ()


def test_the_post_draft_check_with_an_empty_title_searches_nothing(f: Fixture) -> None:
    assert post(f, title="  \n ") == ()
    assert f.calls() == []


def test_the_post_draft_check_can_be_disabled(f: Fixture) -> None:
    assert post(f, enabled=False) == ()
    assert f.calls() == []


def test_the_post_draft_check_sanitizes_hits(f: Fixture) -> None:
    rows = copy.deepcopy(SEARCH)
    rows["tickets"][0]["title"] = "x\x1b[31m red‮"
    f.ok(["search"], rows, "ticketctl/cli/search.json")
    msg = post(f)[0]["message"]
    assert "\x1b" not in msg and "‮" not in msg


# --- counts ---------------------------------------------------------------------------


def test_counts_match_the_dry_run_plan_shape(f: Fixture) -> None:
    f.form_ok(candidates=["Bug", "Task"], fields=[{"name": "C", "kind": "option"}])
    f.ok(["search"], SEARCH, "ticketctl/cli/search.json")
    f.ok(["get"], GET, "ticketctl/cli/get.json")
    got = f.run(parent="DEMO-2")
    assert got.counts() == {"allowed_types": 2, "required_fields": 1, "duplicates": 3, "parent": 1}


def test_counts_of_an_empty_prefetch_are_zero() -> None:
    assert prefetch.Prefetch().counts() == {
        "allowed_types": 0,
        "required_fields": 0,
        "duplicates": 0,
        "parent": 0,
    }


def test_a_client_factory_builds_clients_with_the_given_timeout(tmp_path: Path) -> None:
    sc = Scenario(tmp_path)
    make = prefetch.client_factory(sc.env(), program=sc.program("ticketctl"), config=None)
    sc.add("ticketctl", match=["get"], stdout_json=GET, schema="ticketctl/cli/get.json")
    assert make(5.0).get("DEMO-2", site="main") is not None
