"""The prefetch: form facts, near-duplicates and the parent summary (issue #22).

Every call runs the fake ticketctl by absolute path; its JSON is validated against the pinned
schemas when a scenario entry is added. One test per exit code of the "Lower tool exits" table
that the prefetch reads.
"""

from __future__ import annotations

import copy
import errno
import json
import os
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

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
    f.ok(["search", "--text-file"], SEARCH, "ticketctl/cli/search.json")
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
    f.ok(["search", "--text-file"], SEARCH, "ticketctl/cli/search.json")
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
    got = f.run(duplicates_enabled=False, epics_enabled=False)
    assert got.duplicates is None
    assert all(argv[0] != "search" for argv in f.calls())
    assert got.failed == ()


def test_no_seed_text_means_no_search(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    got = f.run(seed="  \n ​\n", epics_enabled=False, sprints_enabled=False)
    assert got.duplicates is None
    assert all(argv[0] != "search" for argv in f.calls())


def test_ticket_create_compares_nothing_it_lists_what_ticketctl_returns(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    f.ok(["search", "--text-file"], SEARCH, "ticketctl/cli/search.json")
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
    f.ok(["search", "--text-file"], SEARCH, "ticketctl/cli/search.json")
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
        sprints_enabled=False,
        epics_enabled=False,
        clock=clock,
    )
    assert f.timeouts == [60.0, 50.0, 35.0]


def test_an_exhausted_budget_skips_the_remaining_calls_and_names_them_failed(f: Fixture) -> None:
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
    assert got.warnings == ()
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
    f.ok(["search", "--text-file"], SEARCH, "ticketctl/cli/search.json")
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
    f.ok(["search", "--text-file"], SEARCH, "ticketctl/cli/search.json")
    f.ok(["get"], GET, "ticketctl/cli/get.json")
    got = f.run(parent="DEMO-2")
    counts = got.counts()
    assert counts == {
        "allowed_types": 2,
        "required_fields": 1,
        "duplicates": 3,
        "parent": 1,
        "sprints": 0,
        "epics": 0,
    }
    defs = json.loads((Path(__file__).parent.parent / "schemas" / "defs.json").read_text())
    Draft202012Validator(defs["$defs"]["draft_plan"]["properties"]["prefetch"]).validate(counts)


def test_counts_of_an_empty_prefetch_are_zero() -> None:
    assert prefetch.Prefetch().counts() == {
        "allowed_types": 0,
        "required_fields": 0,
        "duplicates": 0,
        "parent": 0,
        "sprints": 0,
        "epics": 0,
    }


def test_a_client_factory_builds_clients_with_the_given_timeout(tmp_path: Path) -> None:
    sc = Scenario(tmp_path)
    make = prefetch.client_factory(sc.env(), program=sc.program("ticketctl"), config=None)
    sc.add("ticketctl", match=["get"], stdout_json=GET, schema="ticketctl/cli/get.json")
    assert make(5.0).get("DEMO-2", site="main") is not None


# --- the search text: raw lines -------------------------------------------------------


def test_a_first_line_of_only_invisible_characters_means_no_search() -> None:
    assert prefetch.search_text("​​\nreal second line") is None


def test_lines_of_plain_whitespace_are_still_skipped() -> None:
    assert prefetch.search_text(" \t \n\r\n  real  ") == "real"


# --- caps never leave half a marker ---------------------------------------------------


def test_a_cap_never_cuts_a_replacement_marker_in_half() -> None:
    got = prefetch._clean("a" * 1020 + "\x00", 1024)
    assert got is not None
    assert len(got) <= 1024
    assert got == "a" * 1020
    assert prefetch._clean("a" * 1016 + "\x00", 1024) == "a" * 1016 + "<U+0000>"


def test_a_cap_after_a_lone_surrogate_keeps_no_partial_marker() -> None:
    got = prefetch._clean("a" * 1022 + "\ud800", 1024)
    assert got is not None and len(got) <= 1024
    assert got == "a" * 1022
    assert prefetch._clean("\ud800", 1024) == "<U+D800>"


# --- one-line messages ----------------------------------------------------------------


def test_a_hostile_title_and_status_give_a_one_line_message(f: Fixture) -> None:
    rows = copy.deepcopy(SEARCH)
    rows["tickets"] = rows["tickets"][:1]
    rows["tickets"][0]["title"] = "line1\nFAKE: forged\tx\r\n  y"
    rows["tickets"][0]["status"]["name"] = "In\nProgress\t!"
    f.ok(["search"], rows, "ticketctl/cli/search.json")
    msg = post(f)[0]["message"]
    assert msg == "DEMO-1: line1 FAKE: forged x<U+000D> y (In Progress !)"  # the client marks \r
    assert "\n" not in msg and "\t" not in msg and "\r" not in msg


@pytest.mark.parametrize(
    ("title", "status", "want"),
    [
        ("A title", "Done", "DEMO-1: A title (Done)"),
        ("", "Done", "DEMO-1 (Done)"),
        ("A title", "", "DEMO-1: A title"),
        ("", "", "DEMO-1"),
        (" \n ", " \t", "DEMO-1"),
    ],
)
def test_a_message_omits_absent_parts_without_double_spaces(
    f: Fixture, title: str, status: str, want: str
) -> None:
    rows = copy.deepcopy(SEARCH)
    rows["tickets"] = rows["tickets"][:1]
    rows["tickets"][0]["title"] = title
    rows["tickets"][0]["status"]["name"] = status
    f.ok(["search"], rows, "ticketctl/cli/search.json")
    assert post(f)[0]["message"] == want


# --- the scratch directory ------------------------------------------------------------


def _spy_text_files(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    paths: list[Path] = []
    real = gateway.run

    def spy(argv: Any, **kw: Any) -> Any:
        for a in argv:
            if str(a).startswith("--text-file="):
                paths.append(Path(str(a).split("=", 1)[1]))
        return real(argv, **kw)

    monkeypatch.setattr(tc.gateway, "run", spy)
    return paths


def test_run_makes_its_scratch_directory_inside_the_given_tmp_dir(
    f: Fixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_tmp = tmp_path / "state-tmp"
    state_tmp.mkdir()
    f.form_ok(candidates=["Task"])
    f.ok(["search", "--text-file"], SEARCH, "ticketctl/cli/search.json")
    paths = _spy_text_files(monkeypatch)
    f.run(tmp_dir=state_tmp)
    assert len(paths) == 1 and paths[0].parent.parent == state_tmp
    assert list(state_tmp.iterdir()) == []


def test_the_post_draft_check_makes_its_scratch_directory_inside_the_given_tmp_dir(
    f: Fixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_tmp = tmp_path / "state-tmp"
    state_tmp.mkdir()
    f.ok(["search", "--text-file"], SEARCH, "ticketctl/cli/search.json")
    paths = _spy_text_files(monkeypatch)
    post(f, tmp_dir=state_tmp)
    assert len(paths) == 1 and paths[0].parent.parent == state_tmp
    assert list(state_tmp.iterdir()) == []


def test_the_scratch_directory_is_gone_after_a_failed_search(
    f: Fixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_tmp = tmp_path / "state-tmp"
    state_tmp.mkdir()
    f.fail(["search"], 12, envelope("unavailable"))
    post(f, tmp_dir=state_tmp)
    assert list(state_tmp.iterdir()) == []


def test_the_scratch_directory_is_gone_after_an_exception_in_the_client(
    f: Fixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_tmp = tmp_path / "state-tmp"
    state_tmp.mkdir()
    seen: list[Path] = []

    def boom(self: tc.Client, **kw: Any) -> Any:
        seen.append(Path(kw["text_file"]).parent)
        assert seen[0].parent == state_tmp and seen[0].is_dir()
        raise RuntimeError("client bug")

    monkeypatch.setattr(tc.Client, "search", boom)
    with pytest.raises(RuntimeError):
        post(f, tmp_dir=state_tmp)
    assert len(seen) == 1 and not seen[0].exists()
    assert list(state_tmp.iterdir()) == []


# --- local file errors are a failed search --------------------------------------------


def _no_space(*args: Any, **kw: Any) -> Any:
    raise OSError(errno.ENOSPC, "No space left on device")


def test_a_scratch_directory_that_cannot_be_made_is_a_failed_search(
    f: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    f.form_ok(candidates=["Task"])
    monkeypatch.setattr(prefetch.tempfile, "mkdtemp", _no_space)
    got = f.run()
    assert got.duplicates is None and got.failed == ("duplicates",)
    assert got.form_facts is not None and got.warnings == ()


def test_the_post_draft_check_survives_a_scratch_directory_that_cannot_be_made(
    f: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prefetch.tempfile, "mkdtemp", _no_space)
    assert post(f) == ()
    assert f.calls() == []


def test_a_write_error_on_the_search_file_is_a_failed_search(
    f: Fixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_tmp = tmp_path / "state-tmp"
    state_tmp.mkdir()
    f.form_ok(candidates=["Task"])

    def closing(fd: int, *args: Any, **kw: Any) -> Any:
        os.close(fd)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(prefetch.os, "fdopen", closing)
    got = f.run(tmp_dir=state_tmp)
    assert got.duplicates is None and got.failed == ("duplicates",)
    assert list(state_tmp.iterdir()) == []
    assert post(f, tmp_dir=state_tmp) == ()
    assert list(state_tmp.iterdir()) == []


# --- a parent read that ends in exit 10 with no usable body ---------------------------


@pytest.mark.parametrize("body", ["", "not json"])
def test_a_missing_parent_with_an_empty_or_unreadable_body_is_still_exit_2(
    f: Fixture, body: str
) -> None:
    f.form_ok(candidates=["Task"])
    f.raw(["get"], 10, body)
    with pytest.raises(CliError) as e:
        f.run(parent="DEMO-99", seed=None)
    assert e.value.exit_code == 2 and "--parent" in e.value.message


# --- open sprints and epics (issue #49) -----------------------------------------------

SPRINTS = "ticketctl/cli/sprints-list.json"


def sprint(i: int, state: str, name: str | None = None, **kw: Any) -> dict[str, Any]:
    return {
        "id": i,
        "name": name if name is not None else f"Sprint {i}",
        "state": state,
        "start": kw.get("start", "2026-02-02T15:00:00Z" if state != "future" else None),
        "end": kw.get("end", "2026-02-16T15:00:00Z" if state != "future" else None),
        "board": 1,
    }


def sprint_calls(f: Fixture) -> list[list[str]]:
    return [c for c in f.calls() if c[:2] == ["sprints", "list"]]


def epic_calls(f: Fixture) -> list[list[str]]:
    return [c for c in f.calls() if c[0] == "search" and "--type=Epic" in c]


def add_sprints(f: Fixture, active: list[dict[str, Any]], future: list[dict[str, Any]]) -> None:
    f.ok(["sprints", "list", "--state=active"], {"site": "main", "sprints": active}, SPRINTS)
    f.ok(["sprints", "list", "--state=future"], {"site": "main", "sprints": future}, SPRINTS)


def epic_payload(rows: Sequence[tuple[str, str | None, str]], truncated: bool = False) -> Any:
    tickets = []
    for key, title, status in rows:
        one: dict[str, Any] = {
            "key": key,
            "site": "main",
            "status": {"name": status, "category": "new"},
            "type": {"name": "Epic", "subtask": False},
        }
        if title is not None:
            one["title"] = title
        tickets.append(one)
    return {"tickets": tickets, "truncated": truncated, "next": "c" if truncated else None}


def test_open_sprints_are_listed_active_first_then_future(f: Fixture) -> None:
    add_sprints(f, [sprint(2, "active", "Sprint two")], [sprint(3, "future", "Sprint three")])
    got = f.run(seed=None, epics_enabled=False)
    assert got.sprints is not None
    assert [(s.id, s.name, s.state) for s in got.sprints] == [
        (2, "Sprint two", "active"),
        (3, "Sprint three", "future"),
    ]
    assert got.sprints_more is False
    calls = sprint_calls(f)
    assert len(calls) == 2
    for argv, state in zip(calls, ("active", "future"), strict=True):
        assert argv[:3] == ["sprints", "list", "--json"]
        for want in ("--site=main", "--project=DEMO", f"--state={state}", "--limit=26"):
            assert want in argv
        assert not any(a.startswith("--board") for a in argv)
    assert "sprints" not in got.failed


def test_a_sprint_of_the_wrong_state_in_either_answer_is_left_out(f: Fixture) -> None:
    add_sprints(
        f,
        [sprint(2, "active"), sprint(8, "closed"), sprint(9, "future")],
        [sprint(3, "future"), sprint(7, "active"), sprint(6, "closed")],
    )
    got = f.run(seed=None, epics_enabled=False)
    assert got.sprints is not None
    assert [(s.id, s.state) for s in got.sprints] == [(2, "active"), (3, "future")]


def test_no_open_sprint_is_an_empty_list_not_a_missing_block(f: Fixture) -> None:
    add_sprints(f, [], [])
    got = f.run(seed=None, epics_enabled=False)
    assert got.sprints == ()


def test_a_sprint_list_is_cut_at_25_per_state_and_says_more(f: Fixture) -> None:
    add_sprints(
        f,
        [sprint(1, "active")],
        [sprint(100 + i, "future") for i in range(26)],  # the call asked for 26
    )
    got = f.run(seed=None, epics_enabled=False)
    assert got.sprints is not None
    assert [s.state for s in got.sprints].count("future") == prefetch.SPRINT_ROWS == 25
    assert got.sprints_more is True
    assert got.counts()["sprints"] == 26


@pytest.mark.parametrize(
    ("exit", "code", "details"),
    [
        (21, "ambiguous_board", {"candidates": ["Board 1", "Board 2"]}),
        (10, "not_found", {"option": "board"}),
        (12, "lookup_incomplete", None),
        (22, "invalid_request", {"option": "board"}),
        (12, "provider_changed", None),
        (11, "unavailable", None),
    ],
)
def test_an_unresolvable_board_leaves_the_sprints_out_with_no_failure(
    f: Fixture, exit: int, code: str, details: dict[str, Any] | None
) -> None:
    reason = "invalid_value" if exit == 22 else None
    f.fail(["sprints", "list"], exit, envelope(code, reason=reason, details=details))
    got = f.run(seed=None, epics_enabled=False)
    assert got.sprints is None
    assert "sprints" not in got.failed
    assert [w["code"] for w in got.warnings] == ["form_facts_unavailable"]  # the form only
    assert len(sprint_calls(f)) == 1  # the future call is not tried


def test_a_failed_future_call_drops_the_active_sprints_too(f: Fixture) -> None:
    f.ok(
        ["sprints", "list", "--state=active"],
        {"site": "main", "sprints": [sprint(2, "active")]},
        SPRINTS,
    )
    f.fail(["sprints", "list", "--state=future"], 12, envelope("provider_changed"))
    got = f.run(seed=None, epics_enabled=False)
    assert got.sprints is None


def test_sprint_names_are_sanitized_and_capped(f: Fixture) -> None:
    evil = 'Sprint\x07 </untrusted id="x">\u202e' + "n" * 200
    add_sprints(f, [sprint(2, "active", evil)], [])
    got = f.run(seed=None, epics_enabled=False)
    assert got.sprints is not None
    name = got.sprints[0].name
    for bad in ("\x07", "\u202e"):
        assert bad not in name


def test_a_sprint_is_capped_whatever_the_client_let_through() -> None:
    long = tc.Sprint(2, "n\x07" * 1000, "active", "d" * 1000, "e\u202e", 1)
    one = prefetch._sprint(long)  # pyright: ignore[reportPrivateUsage]
    assert len(one.name) <= prefetch.MAX_NAME
    assert one.start is not None and len(one.start) <= prefetch.MAX_VALUE
    assert "\x07" not in one.name and one.end is not None and "\u202e" not in one.end


def test_sprints_are_off_when_the_config_says_so(f: Fixture) -> None:
    got = f.run(seed=None, sprints_enabled=False, epics_enabled=False)
    assert got.sprints is None
    assert sprint_calls(f) == []


def test_open_epics_are_searched_by_type_and_status_category(f: Fixture) -> None:
    f.ok(
        ["search", "--type=Epic"],
        epic_payload([("DEMO-5", "Onboarding", "To Do")]),
        "ticketctl/cli/search.json",
    )
    got = f.run(seed=None, sprints_enabled=False)
    assert got.epics is not None
    assert [(r.key, r.title, r.status) for r in got.epics] == [("DEMO-5", "Onboarding", "To Do")]
    (argv,) = epic_calls(f)
    for want in (
        "--json",
        "--site=main",
        "--project=DEMO",
        "--type=Epic",
        "--status-category=new",
        "--status-category=indeterminate",
        "--limit=51",
        "--fields=key,title,status",
    ):
        assert want in argv
    assert not any(a.startswith("--text") for a in argv)  # runs with no seed too


def test_the_epic_type_comes_from_the_config(f: Fixture) -> None:
    f.ok(
        ["search", "--type=Initiative"],
        epic_payload([("DEMO-5", "x", "To Do")]),
        "ticketctl/cli/search.json",
    )
    got = f.run(seed=None, sprints_enabled=False, epic_type="Initiative")
    assert got.epics is not None and len(got.epics) == 1
    assert "--type=Initiative" in f.calls()[-1]


def test_no_open_epic_is_an_empty_list(f: Fixture) -> None:
    f.ok(["search", "--type=Epic"], epic_payload([]), "ticketctl/cli/search.json")
    got = f.run(seed=None, sprints_enabled=False)
    assert got.epics == ()


def test_an_epic_list_is_cut_at_50_and_says_more(f: Fixture) -> None:
    rows = [(f"DEMO-{i}", f"Epic {i}", "To Do") for i in range(1, 52)]  # 51 rows came back
    f.ok(["search", "--type=Epic"], epic_payload(rows), "ticketctl/cli/search.json")
    got = f.run(seed=None, sprints_enabled=False)
    assert got.epics is not None and len(got.epics) == prefetch.EPIC_ROWS == 50
    assert got.epics_more is True


def test_a_truncated_epic_search_says_more_too(f: Fixture) -> None:
    f.ok(
        ["search", "--type=Epic"],
        epic_payload([("DEMO-1", "a", "To Do")], truncated=True),
        "ticketctl/cli/search.json",
    )
    got = f.run(seed=None, sprints_enabled=False)
    assert got.epics_more is True


@pytest.mark.parametrize("exit", [12, 11, 13, 20, 22, 1])
def test_a_failed_epic_search_leaves_the_block_out_with_no_failure(f: Fixture, exit: int) -> None:
    f.fail(["search", "--type=Epic"], exit, envelope("unavailable"))
    got = f.run(seed=None, sprints_enabled=False)
    assert got.epics is None
    assert "epics" not in got.failed
    assert [w["code"] for w in got.warnings] == ["form_facts_unavailable"]


def test_epics_are_off_when_the_config_says_so(f: Fixture) -> None:
    got = f.run(seed=None, sprints_enabled=False, epics_enabled=False)
    assert got.epics is None
    assert epic_calls(f) == []


def test_epic_titles_are_sanitized_and_capped(f: Fixture) -> None:
    evil = "Epic\x1b[31m\u202e " + "t" * 4000
    f.ok(
        ["search", "--type=Epic"],
        epic_payload([("DEMO-7", evil, "Open\x07")]),
        "ticketctl/cli/search.json",
    )
    got = f.run(seed=None, sprints_enabled=False)
    assert got.epics is not None
    row = got.epics[0]
    assert row.title is not None and len(row.title) <= prefetch.MAX_NAME
    assert row.status is not None
    for bad in ("\x1b", "\x07", "\u202e"):
        assert bad not in row.title
        assert bad not in row.status
        assert bad not in row.key


def test_nothing_from_the_sprint_and_epic_reads_reaches_argv_or_the_environment(
    f: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "PROVIDER-TEXT-MARKER"
    add_sprints(f, [sprint(2, "active", marker + " sprint")], [])
    f.ok(
        ["search", "--type=Epic"],
        epic_payload([("DEMO-5", marker + " epic", "To Do")]),
        "ticketctl/cli/search.json",
    )
    f.ok(["get"], GET, "ticketctl/cli/get.json")
    seen: list[str] = []
    real = gateway.run

    def spy(argv: Any, **kw: Any) -> Any:
        seen.append(" ".join(map(str, argv)) + " " + " ".join(kw["env"].values()))
        return real(argv, **kw)

    monkeypatch.setattr(tc.gateway, "run", spy)
    got = f.run(seed="an idea", parent="DEMO-2")
    assert got.sprints and got.epics
    assert len(seen) >= 5
    assert not any(marker in line for line in seen)


def test_the_sprint_and_epic_reads_come_after_the_parent_and_share_the_budget(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    f.ok(["search", "--text-file"], SEARCH, "ticketctl/cli/search.json")
    f.ok(["get"], GET, "ticketctl/cli/get.json")
    add_sprints(f, [], [])
    f.ok(["search", "--type=Epic"], epic_payload([]), "ticketctl/cli/search.json")
    # start, form, search, parent, active, future, epics
    clock = iter([0.0, 0.0, 10.0, 25.0, 40.0, 45.0, 50.0]).__next__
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
    assert [c[0] for c in f.calls()] == ["create", "search", "get", "sprints", "sprints", "search"]
    assert f.timeouts == [60.0, 50.0, 35.0, 20.0, 15.0, 10.0]


def test_an_exhausted_budget_skips_the_sprint_and_epic_reads_with_no_warning(f: Fixture) -> None:
    f.form_ok(candidates=["Task"])
    clock = iter([0.0, 0.0, 61.0, 61.0, 61.0]).__next__
    got = prefetch.run(
        f.make_client,
        site="main",
        project="DEMO",
        actor="human:me",
        type=None,
        seed=None,
        parent=None,
        clock=clock,
    )
    assert got.sprints is None and got.epics is None
    assert got.failed == ()
    assert got.warnings == ()
    assert [c[0] for c in f.calls()] == ["create"]


def test_counts_include_the_sprints_and_epics() -> None:
    got = prefetch.Prefetch(
        sprints=(
            tc.Sprint(1, "a", "active", None, None, 1),
            tc.Sprint(2, "b", "future", None, None, 1),
        ),
        epics=(tc.SearchRow("DEMO-1", "t", "s"),),
    )
    counts = got.counts()
    assert counts["sprints"] == 2 and counts["epics"] == 1
    defs = json.loads((Path(__file__).parent.parent / "schemas" / "defs.json").read_text())
    Draft202012Validator(defs["$defs"]["draft_plan"]["properties"]["prefetch"]).validate(counts)


@pytest.mark.parametrize("now", [60.0, 60.5])
def test_a_budget_left_at_zero_or_below_skips_the_second_sprint_read(
    f: Fixture, now: float
) -> None:
    f.form_ok(candidates=["Task"])
    add_sprints(f, [], [])
    # start, form, active (60 s left), future (none or less than none left)
    clock = iter([0.0, 0.0, 0.0, now]).__next__
    got = f.run(seed=None, epics_enabled=False, clock=clock)
    assert got.sprints is None
    assert got.failed == () and got.warnings == ()
    assert [c[:2] for c in sprint_calls(f)] == [["sprints", "list"]]
    assert f.timeouts == [60.0, 60.0]  # no client was even made for the second read


@pytest.mark.parametrize("now", [60.0, 60.5])
def test_a_budget_left_at_zero_or_below_skips_the_epic_read(f: Fixture, now: float) -> None:
    f.form_ok(candidates=["Task"])
    f.ok(["search", "--type=Epic"], epic_payload([]), "ticketctl/cli/search.json")
    clock = iter([0.0, 0.0, now]).__next__
    got = f.run(seed=None, sprints_enabled=False, clock=clock)
    assert got.epics is None
    assert got.failed == () and got.warnings == ()
    assert epic_calls(f) == []
    assert f.timeouts == [60.0]


class _FakeSearch:
    """Hands ``rows`` to prefetch as a client's search answer, with no program involved."""

    def __init__(self, rows: tuple[tc.SearchRow, ...]) -> None:
        self._rows = rows

    def search(self, **_kw: Any) -> tc.SearchResult:
        return tc.SearchResult(self._rows, False)


def test_a_row_key_is_sanitized_whatever_the_client_let_through(tmp_path: Path) -> None:
    evil = "DEMO\x1b[31m-\x07‮1"
    rows = (tc.SearchRow(evil, "t", "s"),)
    (epic,) = prefetch._epics(  # pyright: ignore[reportPrivateUsage]
        _FakeSearch(rows),  # pyright: ignore[reportArgumentType]
        site="main",
        project="DEMO",
        epic_type="Epic",
    )[0]
    (dup,) = prefetch._search(  # pyright: ignore[reportPrivateUsage]
        _FakeSearch(rows),  # pyright: ignore[reportArgumentType]
        project="DEMO",
        site="main",
        text="x",
        limit=5,
        tmp_dir=tmp_path,
    )
    for got in (epic.key, dup.key):
        for bad in ("\x1b", "\x07", "‮"):
            assert bad not in got


def test_an_epic_title_is_capped_whatever_the_client_let_through() -> None:
    row = tc.SearchRow("DEMO-1", "t\x07" * 1000, "s")
    (made,) = tuple(
        prefetch._epics(  # pyright: ignore[reportPrivateUsage]
            _FakeSearch((row,)),  # pyright: ignore[reportArgumentType]
            site="main",
            project="DEMO",
            epic_type="Epic",
        )[0]
    )
    assert made.title is not None
    assert len(made.title) <= prefetch.MAX_NAME
    assert "\x07" not in made.title
