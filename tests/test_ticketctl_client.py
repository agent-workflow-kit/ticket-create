"""The ticketctl client: reads, plans and the mapping of every ticketctl answer (issue #21).

Every call runs a fake ticketctl by absolute path through the gateway with an explicit
environment; the fakes' JSON is validated against the pinned schemas when a scenario entry is
added (``tests/support.py``). One test per row of the interface's "Lower tool exits" table.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from tests.support import Scenario, load_sample
from ticket_create import gateway, sanitize, siblings
from ticket_create import ticketctl_client as tc
from ticket_create.errors import CliError

DEDUPE_KEY = "ticket-create:" + "a" * 32
PLAN = {**load_sample("ticketctl", "create-dry-run"), "dedupe_key": DEDUPE_KEY}
OK = load_sample("ticketctl", "create-ok")
REUSED = load_sample("ticketctl", "create-reused")
HASH = PLAN["plan_sha256"]
ENV_ERR = "ticketctl/cli/error.json"


def envelope(
    code: str,
    *,
    reason: str | None = None,
    details: dict[str, Any] | None = None,
    message: str = "provider text",
    outcome_unknown: bool = False,
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "reason": reason,
            "retryable": False,
            "retry_after_s": None,
            "outcome_unknown": outcome_unknown,
            "site": "main",
            "key": None,
            "details": details,
        }
    }


class Fixture:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.sc = Scenario(tmp)
        self.client = tc.Client(self.sc.env(), program=self.sc.program("ticketctl"))
        self.title = tmp / "title.txt"
        self.body = tmp / "body.md"
        self.title.write_text("T")
        self.body.write_text("B")

    def add(self, match: list[str], payload: Any, schema: str, exit: int = 0, **kw: Any) -> None:
        self.sc.add("ticketctl", match=match, stdout_json=payload, schema=schema, exit=exit, **kw)

    def fail(self, match: list[str], exit: int, payload: Any | None = None, **kw: Any) -> None:
        """An error envelope with ``exit`` (a payload given as ``envelope(...)``)."""
        self.add(match, payload, ENV_ERR, exit=exit, **kw)

    def raw(self, match: list[str], exit: int, stdout: str = "", **kw: Any) -> None:
        self.sc.add("ticketctl", match=match, exit=exit, stdout=stdout, **kw)

    def request(self, **kw: Any) -> tc.CreateRequest:
        base: dict[str, Any] = {
            "site": "main",
            "project": "DEMO",
            "actor": "human:me",
            "type": "Task",
            "title_file": self.title,
            "body_file": self.body,
            "dedupe_key": DEDUPE_KEY,
        }
        return tc.CreateRequest(**{**base, **kw})

    def argv(self, n: int = -1) -> list[str]:
        return self.sc.calls("ticketctl")[n]["argv"]


@pytest.fixture
def f(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


# --- the environment and the call boundary -------------------------------------------


def test_build_env_is_the_child_allowlist_plus_named_credentials() -> None:
    env = {"PATH": "/x", "HOME": "/h", "TOK": "s", "OTHER": "o", "LANG": "C"}
    assert tc.build_env(env, ["TOK", "MISSING"]) == {
        "PATH": "/x",
        "HOME": "/h",
        "LANG": "C",
        "TOK": "s",
    }
    assert tc.build_env(env) == siblings.child_env(env)


def test_every_call_goes_through_the_gateway_with_an_explicit_env(
    f: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    real = gateway.run

    def spy(argv: Any, **kw: Any) -> Any:
        seen.append({"argv": list(argv), **kw})
        return real(argv, **kw)

    monkeypatch.setattr(tc.gateway, "run", spy)
    f.add(["get"], load_sample("ticketctl", "get-fields"), "ticketctl/cli/get.json")
    f.client.get("DEMO-2", site="main")
    assert len(seen) == 1
    assert seen[0]["env"] == f.sc.env()
    assert seen[0]["timeout"] == tc.CALL_TIMEOUT
    assert seen[0]["max_output"] == tc.MAX_CALL_OUTPUT
    assert seen[0]["argv"][0] == f.sc.program("ticketctl")


def test_config_and_site_flags_use_the_equals_form(f: Fixture, tmp_path: Path) -> None:
    cfg = tmp_path / "t.yaml"
    client = tc.Client(f.sc.env(), program=f.sc.program("ticketctl"), config=cfg)
    f.add(["get"], load_sample("ticketctl", "get-fields"), "ticketctl/cli/get.json")
    client.get("DEMO-2", site="main")
    assert f.argv() == [
        "get",
        "DEMO-2",
        "--json",
        f"--config={cfg}",
        "--site=main",
        "--fields=key,type,title,status,url",
    ]


@pytest.mark.parametrize("bad", ["-x", "--config=/x", "DEMO-1\n", "demo-1", "DEMO-", "D EMO-1", ""])
def test_a_ticket_key_that_fails_its_grammar_is_refused_before_a_call(f: Fixture, bad: str) -> None:
    with pytest.raises(CliError) as e:
        f.client.get(bad, site="main")
    assert e.value.code == "internal"
    assert f.sc.calls("ticketctl") == []


@pytest.mark.parametrize(
    ("kw", "bad"),
    [
        ({"site": "-bad"}, "site"),
        ({"project": "demo"}, "project"),
        ({"type": "-Task"}, "type"),
        ({"parent": "--x"}, "parent"),
        ({"assign": "-me"}, "assign"),
        ({"labels": ("ok", "-no")}, "label"),
        ({"dedupe_key": "-k"}, "dedupe key"),
        ({"actor": "robot"}, "actor"),
    ],
)
def test_a_create_value_that_fails_its_grammar_is_internal_and_nothing_is_sent(
    f: Fixture, kw: dict[str, Any], bad: str
) -> None:
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request(**kw))
    assert e.value.code == "internal"
    assert f.sc.calls("ticketctl") == []


def test_stdout_text_never_reaches_an_error_message(f: Fixture) -> None:
    secret = "hunter2-provider-text"
    f.fail(["get"], 12, envelope("unavailable", message=secret))
    with pytest.raises(CliError) as e:
        f.client.get("DEMO-2", site="main")
    assert secret not in str(e.value) and secret not in e.value.message


# --- reads ---------------------------------------------------------------------------


def test_get_returns_the_ticket_fields_it_needs(f: Fixture) -> None:
    f.add(["get"], load_sample("ticketctl", "get-fields"), "ticketctl/cli/get.json")
    t = f.client.get("DEMO-2", site="main")
    assert t == tc.Ticket(
        key="DEMO-2",
        type="Task",
        title="Seeded task",
        status="In Progress",
        url="https://tracker.example.test/browse/DEMO-2",
    )


def test_get_ignores_unknown_keys(f: Fixture) -> None:
    sample = copy.deepcopy(load_sample("ticketctl", "get-fields"))
    sample["extra"] = {"x": 1}
    sample["tickets"][0]["new_member"] = [1]
    f.sc.add("ticketctl", match=["get"], stdout=json.dumps(sample))
    assert f.client.get("DEMO-2", site="main") is not None


def test_get_exit_10_is_none(f: Fixture) -> None:
    f.fail(["get"], 10, envelope("not_found"))
    assert f.client.get("DEMO-2", site="main") is None


@pytest.mark.parametrize("body", ["", "not json", "{}"])
def test_get_exit_10_is_none_whatever_the_body(f: Fixture, body: str) -> None:
    f.raw(["get"], 10, body)
    assert f.client.get("DEMO-2", site="main") is None


def test_get_with_no_ticket_for_the_key_is_a_failure(f: Fixture) -> None:
    f.add(["get"], {"tickets": [], "errors": []}, "ticketctl/cli/get.json")
    with pytest.raises(CliError) as e:
        f.client.get("DEMO-2", site="main")
    assert e.value.code == "lower_failed"


def test_get_of_another_key_is_a_failure(f: Fixture) -> None:
    f.add(["get"], load_sample("ticketctl", "get-fields"), "ticketctl/cli/get.json")
    with pytest.raises(CliError) as e:
        f.client.get("DEMO-9", site="main")
    assert e.value.code == "lower_failed"


def test_get_missing_required_key_is_a_failure(f: Fixture) -> None:
    f.sc.add("ticketctl", match=["get"], stdout=json.dumps({"errors": []}))
    with pytest.raises(CliError) as e:
        f.client.get("DEMO-2", site="main")
    assert e.value.code == "lower_failed"


def test_get_with_a_ticket_lacking_its_key_is_a_failure(f: Fixture) -> None:
    f.sc.add(
        "ticketctl", match=["get"], stdout=json.dumps({"tickets": [{"site": "m"}], "errors": []})
    )
    with pytest.raises(CliError):
        f.client.get("DEMO-2", site="main")


def test_search_passes_the_phrase_by_file_and_lists_rows(f: Fixture, tmp_path: Path) -> None:
    text = tmp_path / "search.txt"
    text.write_text("a phrase")
    f.add(["search"], load_sample("ticketctl", "search-basic"), "ticketctl/cli/search.json")
    rows = f.client.search(project="DEMO", text_file=text, site="main")
    assert [r.key for r in rows.tickets][0] == "DEMO-1"
    assert rows.tickets[0].title == "Seeded backlog task"
    argv = f.argv()
    assert argv[:2] == ["search", "--json"]
    for want in (
        "--project=DEMO",
        f"--text-file={text}",
        "--status-category=new",
        "--status-category=indeterminate",
        "--limit=10",
        "--fields=key,title,status",
        "--site=main",
    ):
        assert want in argv
    assert "a phrase" not in " ".join(argv)


def test_search_flags_a_truncated_listing(f: Fixture, tmp_path: Path) -> None:
    sample = copy.deepcopy(load_sample("ticketctl", "search-basic"))
    sample["truncated"] = True
    sample["next"] = "abc"
    f.add(["search"], sample, "ticketctl/cli/search.json")
    assert f.client.search(project="DEMO", text_file=tmp_path / "x", site="main").truncated is True


def test_search_by_type_lists_rows_with_no_text_file(f: Fixture) -> None:
    f.add(["search"], load_sample("ticketctl", "search-basic"), "ticketctl/cli/search.json")
    rows = f.client.search(project="DEMO", site="main", types=("Epic",), limit=51)
    assert rows.tickets[0].key == "DEMO-1"
    argv = f.argv()
    assert argv[:2] == ["search", "--json"]
    for want in (
        "--project=DEMO",
        "--type=Epic",
        "--status-category=new",
        "--status-category=indeterminate",
        "--limit=51",
        "--fields=key,title,status",
        "--site=main",
    ):
        assert want in argv
    assert not any(a.startswith("--text") for a in argv)


@pytest.mark.parametrize("bad", ["--x", "", "a\nb", "x" * 65, "\x07"])
def test_search_refuses_a_type_outside_the_type_grammar(f: Fixture, bad: str) -> None:
    with pytest.raises(CliError):
        f.client.search(project="DEMO", site="main", types=(bad,))
    assert f.sc.calls("ticketctl") == []


def test_sprints_list_by_project_and_state_passes_no_board(f: Fixture) -> None:
    f.add(
        ["sprints", "list"],
        load_sample("ticketctl", "sprints-list"),
        "ticketctl/cli/sprints-list.json",
    )
    f.client.sprints_list(site="main", project="DEMO", state="active", limit=26)
    argv = f.argv()
    assert argv[:3] == ["sprints", "list", "--json"]
    for want in ("--site=main", "--project=DEMO", "--state=active", "--limit=26"):
        assert want in argv
    assert not any(a.startswith("--board") for a in argv)


def test_search_rejects_a_project_that_could_be_a_flag(f: Fixture, tmp_path: Path) -> None:
    with pytest.raises(CliError):
        f.client.search(project="--x", text_file=tmp_path / "x", site="main")
    assert f.sc.calls("ticketctl") == []


def test_sprints_list_and_show(f: Fixture) -> None:
    f.add(
        ["sprints", "list"],
        load_sample("ticketctl", "sprints-list"),
        "ticketctl/cli/sprints-list.json",
    )
    f.add(
        ["sprints", "show"],
        load_sample("ticketctl", "sprints-show"),
        "ticketctl/cli/sprints-show.json",
    )
    sprints = f.client.sprints_list(
        site="main", project="DEMO", state="future", board="Board 1", limit=500
    )
    assert [s.id for s in sprints] == [1, 2, 3]
    assert sprints[2] == tc.Sprint(
        id=3, name="Sprint three", state="future", start=None, end=None, board=1
    )
    argv = f.argv()
    assert argv[:3] == ["sprints", "list", "--json"]
    for want in (
        "--site=main",
        "--project=DEMO",
        "--state=future",
        "--board=Board 1",
        "--limit=500",
    ):
        assert want in argv
    one = f.client.sprints_show(2, site="main")
    assert one is not None and one.state == "active" and one.board == 1
    assert f.argv()[:4] == ["sprints", "show", "2", "--json"]


@pytest.mark.parametrize("bad", [-1, True, 10**19])
def test_a_sprint_id_outside_its_grammar_is_refused(f: Fixture, bad: Any) -> None:
    with pytest.raises(CliError):
        f.client.sprints_show(bad, site="main")
    assert f.sc.calls("ticketctl") == []


def test_sprints_show_exit_10_is_none(f: Fixture) -> None:
    f.fail(["sprints", "show"], 10, envelope("not_found"))
    assert f.client.sprints_show(7, site="main") is None


def test_sprints_list_with_a_sprint_missing_a_member_is_a_failure(f: Fixture) -> None:
    f.sc.add(
        "ticketctl",
        match=["sprints", "list"],
        stdout=json.dumps({"site": "main", "sprints": [{"id": 1, "name": "x"}]}),
    )
    with pytest.raises(CliError) as e:
        f.client.sprints_list(site="main")
    assert e.value.code == "lower_failed"


def test_sprints_list_ambiguous_is_exit_21_with_candidates(f: Fixture) -> None:
    f.fail(
        ["sprints", "list"],
        21,
        envelope("ambiguous_board", details={"candidates": ["Board 1", "Board 2"]}),
    )
    with pytest.raises(CliError) as e:
        f.client.sprints_list(site="main")
    assert (e.value.code, e.value.exit_code) == ("ambiguous", 21)
    assert e.value.details["candidates"] == ["Board 1", "Board 2"]


def test_validate_probe_reports_problems_and_bad_queries(f: Fixture) -> None:
    f.add(["validate"], load_sample("ticketctl", "validate-probe"), "ticketctl/cli/validate.json")
    report = f.client.validate_probe(site="main")
    assert report.ok is False
    assert report.problems == (tc.ProbeProblem(site="main", logical="estimate", problem="missing"),)
    assert f.argv() == ["validate", "--probe", "--json", "--site=main"]


def test_validate_probe_with_no_findings_is_ok(f: Fixture) -> None:
    clean = {
        "probe": True,
        "valid": True,
        "warnings": [],
        "sites": [{"site": "main", "problems": []}],
    }
    f.add(["validate"], clean, "ticketctl/cli/validate.json")
    report = f.client.validate_probe()
    assert report.ok is True and report.problems == () and report.bad_queries == ()
    assert f.argv() == ["validate", "--probe", "--json"]


def test_validate_probe_invalid_query_is_data(f: Fixture) -> None:
    bad = {
        "probe": True,
        "valid": True,
        "warnings": ["w\x1b[31m"],
        "sites": [{"site": "main", "queries": [{"name": "mine", "valid": False, "error": "bad"}]}],
    }
    f.add(["validate"], bad, "ticketctl/cli/validate.json")
    report = f.client.validate_probe()
    assert report.ok is False
    assert report.bad_queries == (("main", "mine"),)
    assert "\x1b" not in report.warnings[0]


def test_validate_probe_failure_names_the_lower_code(f: Fixture) -> None:
    f.fail(["validate"], 12, envelope("auth_required"))
    with pytest.raises(CliError) as e:
        f.client.validate_probe()
    assert e.value.code == "lower_failed"
    assert e.value.details["lower_error"]["code"] == "auth_required"


def test_validate_probe_missing_required_key_is_a_failure(f: Fixture) -> None:
    f.sc.add("ticketctl", match=["validate"], stdout=json.dumps({"valid": True}))
    with pytest.raises(CliError):
        f.client.validate_probe()


class FakeConfig:
    def __init__(self, path: Path | None) -> None:
        self.ticketctl_config = path


def test_sites_resolve_returns_the_site(f: Fixture) -> None:
    f.add(
        ["sites", "resolve"],
        load_sample("ticketctl", "sites-resolve-project"),
        "ticketctl/cli/sites-resolve.json",
    )
    got = tc.sites_resolve(FakeConfig(None), f.sc.env(), "DEMO", program=f.sc.program("ticketctl"))  # type: ignore[arg-type]
    assert got == "zed"
    assert f.argv() == ["sites", "resolve", "DEMO-1", "--json"]


def test_sites_resolve_passes_the_config_path(f: Fixture, tmp_path: Path) -> None:
    f.add(
        ["sites", "resolve"],
        load_sample("ticketctl", "sites-resolve-project"),
        "ticketctl/cli/sites-resolve.json",
    )
    cfg = tmp_path / "tc.yaml"
    tc.sites_resolve(FakeConfig(cfg), f.sc.env(), "DEMO", program=f.sc.program("ticketctl"))  # type: ignore[arg-type]
    assert f.argv()[-1] == f"--config={cfg}"


def test_sites_resolve_ambiguity_is_exit_21_with_the_site_names(f: Fixture) -> None:
    f.fail(["sites", "resolve"], 21, load_sample("ticketctl", "error-ambiguous-site"))
    with pytest.raises(CliError) as e:
        tc.sites_resolve(FakeConfig(None), f.sc.env(), "DEMO", program=f.sc.program("ticketctl"))  # type: ignore[arg-type]
    assert (e.value.code, e.value.exit_code) == ("ambiguous", 21)
    assert e.value.details["candidates"] == ["main", "zed"]


@pytest.mark.parametrize("bad", ["--config=/x", "demo", "DEMO\n", ""])
def test_sites_resolve_refuses_a_project_outside_its_grammar(f: Fixture, bad: str) -> None:
    with pytest.raises(CliError) as e:
        tc.sites_resolve(FakeConfig(None), f.sc.env(), bad, program=f.sc.program("ticketctl"))  # type: ignore[arg-type]
    assert (e.value.code, e.value.reason) == ("usage", "invalid_argument")
    assert f.sc.calls("ticketctl") == []


def test_sites_resolve_with_a_site_outside_its_grammar_is_a_failure(f: Fixture) -> None:
    f.sc.add(
        "ticketctl",
        match=["sites", "resolve"],
        stdout=json.dumps({"key": None, "site": "-x", "rule": "project"}),
    )
    with pytest.raises(CliError) as e:
        tc.sites_resolve(FakeConfig(None), f.sc.env(), "DEMO", program=f.sc.program("ticketctl"))  # type: ignore[arg-type]
    assert e.value.code == "lower_failed"


def test_sites_resolve_missing_program_is_tool_missing(f: Fixture, tmp_path: Path) -> None:
    with pytest.raises(CliError) as e:
        tc.sites_resolve(FakeConfig(None), f.sc.env(), "DEMO", program=str(tmp_path / "nope"))  # type: ignore[arg-type]
    assert e.value.code == "tool_missing" and e.value.details["tool"] == "ticketctl"


# --- create --dry-run: the plan and the screen state ----------------------------------


def test_the_plan_call_passes_files_never_text(f: Fixture, tmp_path: Path) -> None:
    f.add(["create", "--dry-run"], PLAN, "ticketctl/cli/plan.json")
    extra = tmp_path / "f1.txt"
    extra.write_text("v")
    plan = f.client.create_plan(
        f.request(
            parent="DEMO-1", assign="me", labels=("a", "b"), set_files=(("Story points", extra),)
        )
    )
    assert plan.state == "ready"
    argv = f.argv()
    assert argv[:3] == ["create", "--dry-run", "--json"]
    for want in (
        "--actor=human:me",
        "--site=main",
        "--project=DEMO",
        "--type=Task",
        f"--title-file={f.title}",
        f"--body-file={f.body}",
        "--parent=DEMO-1",
        "--assign=me",
        "--label=a",
        "--label=b",
        f"--set=Story points=@{extra}",
        "--dedupe-key=ticket-create:" + "a" * 32,
    ):
        assert want in argv
    assert "--yes" not in argv and "--expect-plan" not in " ".join(argv)
    assert f.sc.calls("ticketctl")[0]["stdin"] == ""


def test_the_form_probe_call_has_no_values(f: Fixture) -> None:
    f.fail(
        ["create", "--dry-run"],
        22,
        envelope(
            "invalid_request",
            reason="missing_required_fields",
            details={
                "required_fields": [
                    {"name": "Component", "kind": "option", "allowed_values": ["A"]}
                ]
            },
        ),
    )
    got = f.client.create_plan(
        tc.CreateRequest(site="main", project="DEMO", actor="human:me", type="Task")
    )
    assert got.state == "blocked" and got.blocked is not None
    assert got.blocked.reason == "missing_required_fields"
    assert got.blocked.required_fields == (
        {"name": "Component", "kind": "option", "allowed_values": ["A"]},
    )
    argv = f.argv()
    assert not any(a.startswith(("--title-file", "--body-file", "--dedupe-key")) for a in argv)


def test_the_form_probe_with_the_probe_type_lists_the_candidates(f: Fixture) -> None:
    f.fail(
        ["create", "--dry-run"],
        22,
        envelope(
            "invalid_request", reason="invalid_value", details={"candidates": ["Bug", "Task"]}
        ),
    )
    got = f.client.create_plan(
        tc.CreateRequest(site="main", project="DEMO", actor="human:me", type=tc.PROBE_TYPE)
    )
    assert tc.PROBE_TYPE == "ticket-create-probe"
    assert got.blocked is not None and got.blocked.candidates == ("Bug", "Task")
    assert "--type=ticket-create-probe" in f.argv()


def test_a_ready_plan_exposes_the_description_and_the_hash(f: Fixture) -> None:
    f.add(["create", "--dry-run"], PLAN, "ticketctl/cli/plan.json")
    got = f.client.create_plan(f.request())
    assert got.plan is not None
    assert got.plan.description == "Drafted with AI assistance and posted via ticketctl."
    assert got.plan.plan_sha256 == HASH
    assert got.plan.dedupe_key == DEDUPE_KEY and got.plan.dedupe_match is None
    assert got.plan.steps and got.plan.warnings == ()
    assert got.existing_key is None and got.blocked is None


def test_plan_warnings_are_kept_as_codes(f: Fixture) -> None:
    plan = copy.deepcopy(PLAN)
    plan["warnings"] = ["body_near_limit"]
    f.add(["create", "--dry-run"], plan, "ticketctl/cli/plan.json")
    assert f.client.create_plan(f.request()).plan.warnings == ("body_near_limit",)  # type: ignore[union-attr]


def test_plan_ignores_unknown_keys(f: Fixture) -> None:
    plan = copy.deepcopy(PLAN)
    plan["future_member"] = {"a": 1}
    plan["changes"][0]["extra"] = 1
    plan["steps"][0]["new"] = "x"
    f.sc.add("ticketctl", match=["create", "--dry-run"], stdout=json.dumps(plan))
    assert f.client.create_plan(f.request()).state == "ready"


def test_the_description_is_the_to_of_the_description_change_even_when_not_first(
    f: Fixture,
) -> None:
    plan = copy.deepcopy(PLAN)
    plan["changes"].reverse()
    f.add(["create", "--dry-run"], plan, "ticketctl/cli/plan.json")
    assert f.client.create_plan(f.request()).plan.description.startswith("Drafted")  # type: ignore[union-attr]


def _plan_without_description(kind: str) -> dict[str, Any]:
    plan = copy.deepcopy(PLAN)
    if kind == "missing":
        plan["changes"] = [c for c in plan["changes"] if c["name"] != "description"]
    elif kind == "null":
        plan["changes"][1]["to"] = None
    elif kind == "object":
        plan["changes"][1]["to"] = {"type": "doc", "content": []}
    elif kind == "list":
        plan["changes"][1]["to"] = ["a"]
    elif kind == "number":
        plan["changes"][1]["to"] = 5
    elif kind == "changes_not_list":
        plan["changes"] = "x"
    return plan


@pytest.mark.parametrize(
    "kind", ["missing", "null", "object", "list", "number", "changes_not_list"]
)
def test_a_plan_whose_description_is_missing_or_not_a_string_is_lower_failed(
    f: Fixture, kind: str
) -> None:
    f.sc.add(
        "ticketctl",
        match=["create", "--dry-run"],
        stdout=json.dumps(_plan_without_description(kind)),
    )
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request())
    assert (e.value.code, e.value.exit_code) == ("lower_failed", 12)
    assert e.value.details["tool"] == "ticketctl"


def test_an_empty_string_description_is_a_string(f: Fixture) -> None:
    plan = copy.deepcopy(PLAN)
    plan["changes"][1]["to"] = ""
    f.add(["create", "--dry-run"], plan, "ticketctl/cli/plan.json")
    assert f.client.create_plan(f.request()).plan.description == ""  # type: ignore[union-attr]


@pytest.mark.parametrize("key", ["steps", "changes", "plan_sha256", "warnings"])
def test_a_plan_missing_a_required_key_is_lower_failed(f: Fixture, key: str) -> None:
    plan = copy.deepcopy(PLAN)
    del plan[key]
    f.sc.add("ticketctl", match=["create", "--dry-run"], stdout=json.dumps(plan))
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request())
    assert e.value.code == "lower_failed"


def test_a_plan_hash_that_is_not_a_sha256_is_lower_failed(f: Fixture) -> None:
    plan = copy.deepcopy(PLAN)
    plan["plan_sha256"] = "zz"
    f.sc.add("ticketctl", match=["create", "--dry-run"], stdout=json.dumps(plan))
    with pytest.raises(CliError):
        f.client.create_plan(f.request())


def test_the_description_is_sanitized_when_kept(f: Fixture) -> None:
    plan = copy.deepcopy(PLAN)
    plan["changes"][1]["to"] = "a\x1b[2Jb"
    f.sc.add("ticketctl", match=["create", "--dry-run"], stdout=json.dumps(plan))
    got = f.client.create_plan(f.request())
    assert got.plan is not None and got.plan.description is not None
    assert "\x1b" not in got.plan.description
    assert got.plan.description == sanitize.sanitize("a\x1b[2Jb")


def test_an_empty_plan_with_a_dedupe_match_is_already_created_with_the_key(f: Fixture) -> None:
    plan = copy.deepcopy(PLAN)
    plan["steps"] = []
    plan["dedupe_match"] = "DEMO-4"
    f.add(["create", "--dry-run"], plan, "ticketctl/cli/plan.json")
    got = f.client.create_plan(f.request())
    assert (got.state, got.existing_key) == ("already_created", "DEMO-4")


def test_an_empty_plan_whose_match_is_not_a_key_is_already_created_without_a_key(
    f: Fixture,
) -> None:
    plan = copy.deepcopy(PLAN)
    plan["steps"] = []
    plan["dedupe_match"] = "10042"
    f.add(["create", "--dry-run"], plan, "ticketctl/cli/plan.json")
    got = f.client.create_plan(f.request())
    assert (got.state, got.existing_key) == ("already_created", None)


def test_an_empty_plan_with_no_match_is_lower_failed(f: Fixture) -> None:
    plan = copy.deepcopy(PLAN)
    plan["steps"] = []
    f.add(["create", "--dry-run"], plan, "ticketctl/cli/plan.json")
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request())
    assert e.value.code == "lower_failed"


def test_dry_run_exit_20_already_exists_is_already_created_with_the_existing_key(
    f: Fixture,
) -> None:
    f.fail(["create", "--dry-run"], 20, load_sample("ticketctl", "error-already-exists"))
    got = f.client.create_plan(f.request())
    assert (got.state, got.existing_key, got.plan) == ("already_created", "DEMO-4", None)


def test_dry_run_exit_20_already_exists_with_a_bad_key_has_no_key(f: Fixture) -> None:
    f.fail(
        ["create", "--dry-run"],
        20,
        envelope("already_exists", reason="already_exists", details={"existing_id": "10042"}),
    )
    assert f.client.create_plan(f.request()).existing_key is None


@pytest.mark.parametrize(
    ("exit", "code", "reason"),
    [
        (22, "invalid_request", "missing_required_fields"),
        (22, "invalid_request", "invalid_value"),
        (22, "invalid_request", "body_too_large"),
        (22, "invalid_request", "empty_body"),
        (22, "invalid_request", "node_not_allowed"),
        (22, "invalid_request", "secret_in_body"),
        (22, "invalid_request", "unknown_field"),
        (10, "not_found", None),
        (2, "usage", "invalid_combination"),
        (21, "ambiguous_field", None),
    ],
)
def test_dry_run_blocked_rows(f: Fixture, exit: int, code: str, reason: str | None) -> None:
    f.fail(
        ["create", "--dry-run"],
        exit,
        envelope(code, reason=reason, details={"candidates": ["x"]}, message="msg\x07"),
    )
    got = f.client.create_plan(f.request())
    assert got.state == "blocked" and got.plan is None
    assert got.blocked is not None
    assert got.blocked.reason == (reason or code)
    assert got.blocked.code == code
    assert "\x07" not in got.blocked.message


@pytest.mark.parametrize("code", ["ambiguous_site", "ambiguous_board", "ambiguous_sprint"])
def test_dry_run_other_exit_21_is_exit_21_with_candidates(f: Fixture, code: str) -> None:
    f.fail(["create", "--dry-run"], 21, envelope(code, details={"candidates": ["a", "b"]}))
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request())
    assert (e.value.code, e.value.exit_code, e.value.details["candidates"]) == (
        "ambiguous",
        21,
        ["a", "b"],
    )


@pytest.mark.parametrize(
    ("exit", "code", "reason"),
    [
        (12, "unavailable", None),
        (12, "auth_required", None),
        (11, "vetoed", None),
        (13, "escalated", None),
        (2, "usage", "human_only"),
        (20, "stale_ticket", "stale_ticket"),
        (1, "internal", None),
        (3, "internal", None),
    ],
)
def test_dry_run_every_other_exit_is_lower_failed(
    f: Fixture, exit: int, code: str, reason: str | None
) -> None:
    f.fail(["create", "--dry-run"], exit, envelope(code, reason=reason, message="SECRET-TEXT"))
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request())
    assert (e.value.code, e.value.exit_code) == ("lower_failed", 12)
    assert "SECRET-TEXT" not in e.value.message
    assert e.value.details["lower_error"]["code"] == code


@pytest.mark.parametrize("exit", [0, 1, 12, 22, 130])
def test_dry_run_unreadable_output_is_lower_failed(f: Fixture, exit: int) -> None:
    f.raw(["create", "--dry-run"], exit, "this is not json")
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request())
    assert e.value.code == "lower_failed"


def test_dry_run_death_by_signal_is_lower_failed(f: Fixture) -> None:
    f.sc.add("ticketctl", match=["create", "--dry-run"], signal="SIGTERM")
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request())
    assert e.value.code == "lower_failed"


def test_dry_run_timeout_is_lower_failed(f: Fixture) -> None:
    f.add(["create", "--dry-run"], PLAN, "ticketctl/cli/plan.json", delay=5)
    client = tc.Client(f.sc.env(), program=f.sc.program("ticketctl"), timeout=0.3)
    with pytest.raises(CliError) as e:
        client.create_plan(f.request())
    assert e.value.code == "lower_failed"


def test_output_over_the_cap_is_unreadable(f: Fixture) -> None:
    f.add(["create", "--dry-run"], PLAN, "ticketctl/cli/plan.json")
    client = tc.Client(f.sc.env(), program=f.sc.program("ticketctl"), max_output=64)
    with pytest.raises(CliError) as e:
        client.create_plan(f.request())
    assert e.value.code == "lower_failed"


def test_hostile_json_shapes_are_failures_not_crashes(f: Fixture) -> None:
    for text in ("[]", "null", '{"a":1,"a":2}', "NaN", '{"steps": NaN}', "{" * 100000):
        f.sc.add("ticketctl", match=["create", "--dry-run"], stdout=text)
        with pytest.raises(CliError) as e:
            f.client.create_plan(f.request())
        assert e.value.code == "lower_failed"


# --- create --yes: result mapping, one test per row of the Lower tool exits table --------


def write(f: Fixture, **kw: Any) -> tc.CreateWrite:
    return f.client.create_write(f.request(), expect_plan=HASH, **kw)


def test_the_write_call_argv(f: Fixture) -> None:
    f.add(["create", "--yes"], OK, "ticketctl/cli/create.json")
    write(f, decision_ids=("d1", "d2"), override_escalation=True)
    argv = f.argv()
    assert argv[:3] == ["create", "--yes", "--json"]
    for want in (
        f"--expect-plan={HASH}",
        "--dedupe-key=ticket-create:" + "a" * 32,
        "--actor=human:me",
        "--decision-id=d1",
        "--decision-id=d2",
        "--override-escalation=ticketctl",
        f"--title-file={f.title}",
        f"--body-file={f.body}",
    ):
        assert want in argv
    assert "--dry-run" not in argv


def test_the_write_call_without_an_override_has_no_override_flag(f: Fixture) -> None:
    f.add(["create", "--yes"], OK, "ticketctl/cli/create.json")
    write(f)
    assert not any("override" in a or "decision" in a for a in f.argv())


def test_the_write_call_refuses_a_bad_plan_hash(f: Fixture) -> None:
    for bad in ("", "--x", HASH.upper(), HASH + "0"):
        with pytest.raises(CliError):
            f.client.create_write(f.request(), expect_plan=bad)
    assert f.sc.calls("ticketctl") == []


def test_the_write_call_refuses_a_missing_dedupe_key(f: Fixture) -> None:
    with pytest.raises(CliError):
        f.client.create_write(f.request(dedupe_key=None), expect_plan=HASH)
    assert f.sc.calls("ticketctl") == []


def test_row_exit_0_created(f: Fixture) -> None:
    f.add(["create", "--yes"], OK, "ticketctl/cli/create.json")
    got = write(f)
    assert (got.outcome, got.kind, got.key, got.error) == ("created", "created", "DEMO-4", None)
    assert got.url == "https://tracker.example.test/browse/DEMO-4"
    assert got.ticketctl_attempt_id == "0123456789abcdef"


def test_row_exit_0_reused(f: Fixture) -> None:
    f.add(["create", "--yes"], REUSED, "ticketctl/cli/create.json")
    got = write(f)
    assert (got.outcome, got.kind, got.key, got.error) == ("reused", "reused", "DEMO-4", None)


def test_exit_0_with_no_key_is_unknown_because_the_ticket_may_exist(f: Fixture) -> None:
    body = copy.deepcopy(OK)
    body["key"] = None
    body["url"] = None
    f.add(["create", "--yes"], body, "ticketctl/cli/create.json")
    got = write(f)
    assert got.outcome == "unknown" and got.error is not None and got.error.code == "internal"


def test_exit_0_that_is_not_a_result_is_unknown(f: Fixture) -> None:
    f.add(["create", "--yes"], PLAN, "ticketctl/cli/create.json")  # a plan: no result member
    assert write(f).outcome == "unknown"


def test_exit_0_with_an_unknown_result_word_is_unknown(f: Fixture) -> None:
    body = copy.deepcopy(OK)
    body["result"] = "weird"
    f.sc.add("ticketctl", match=["create", "--yes"], stdout=json.dumps(body))
    assert write(f).outcome == "unknown"


def test_a_url_that_is_not_http_is_never_kept_the_outcome_is_unknown(f: Fixture) -> None:
    body = copy.deepcopy(OK)
    body["url"] = "javascript:alert(1)"
    f.sc.add("ticketctl", match=["create", "--yes"], stdout=json.dumps(body))
    got = write(f)
    assert got.outcome == "unknown" and got.url is None


def test_row_exit_11_vetoed(f: Fixture) -> None:
    f.fail(
        ["create", "--yes"],
        11,
        envelope("vetoed", details={"hook": "pre-create", "hook_stderr": "no\x1b[2J"}),
    )
    got = write(f)
    assert (got.outcome, got.kind) == ("failed", "vetoed")
    assert got.error is not None and (got.error.code, got.error.exit_code) == ("vetoed", 11)
    assert "hook" not in got.error.details  # ticketctl's hook name is not one of ours
    assert "\x1b" not in json.dumps(got.error.details)


def test_row_exit_12_outcome_unknown(f: Fixture) -> None:
    f.fail(
        ["create", "--yes"],
        12,
        envelope(
            "outcome_unknown", outcome_unknown=True, details={"attempt_id": "0123456789abcdef"}
        ),
    )
    got = write(f)
    assert (got.outcome, got.kind) == ("unknown", "outcome_unknown")
    assert got.error is not None and (got.error.code, got.error.exit_code) == (
        "outcome_unknown",
        12,
    )
    assert got.ticketctl_attempt_id == "0123456789abcdef"


@pytest.mark.parametrize(
    "code",
    [
        "auth_required",
        "bad_credentials",
        "forbidden",
        "rejected",
        "unavailable",
        "timeout",
        "rate_limited",
        "provider_changed",
    ],
)
def test_row_exit_12_other_codes_are_lower_failed(f: Fixture, code: str) -> None:
    f.fail(["create", "--yes"], 12, envelope(code, message="provider\x07 text"))
    got = write(f)
    assert (got.outcome, got.kind) == ("failed", "lower_failed")
    assert got.error is not None and (got.error.code, got.error.exit_code) == ("lower_failed", 12)
    assert got.error.details["tool"] == "ticketctl"
    assert got.error.details["lower_error"]["code"] == code
    assert "\x07" not in got.error.details["lower_error"]["message"]
    assert got.error.details["lower_error"]["message"].startswith("provider")


def test_row_exit_12_rejected_on_labels_says_the_site_refuses_the_dedupe_label(f: Fixture) -> None:
    f.fail(
        ["create", "--yes"],
        12,
        envelope("rejected", details={"field_errors": {"labels": "not allowed"}}),
    )
    got = write(f)
    assert got.kind == "lower_failed" and got.error is not None
    assert "dedupe label" in got.error.message and "ticketctl directly" in got.error.message


def test_rejected_on_another_field_has_the_plain_message(f: Fixture) -> None:
    f.fail(
        ["create", "--yes"], 12, envelope("rejected", details={"field_errors": {"summary": "x"}})
    )
    got = write(f)
    assert got.error is not None and "dedupe label" not in got.error.message


def test_row_exit_12_partial_is_unknown_because_a_write_may_have_landed(f: Fixture) -> None:
    f.fail(
        ["create", "--yes"],
        12,
        envelope("partial", details={"result": load_sample("ticketctl", "create-ok")}),
    )
    got = write(f)
    assert (got.outcome, got.kind) == ("unknown", "outcome_unknown")


def test_row_exit_12_lookup_incomplete_is_lower_failed(f: Fixture) -> None:
    f.fail(["create", "--yes"], 12, envelope("lookup_incomplete"))
    got = write(f)
    assert (got.outcome, got.kind) == ("failed", "lower_failed")


def test_row_exit_13_escalated(f: Fixture) -> None:
    f.fail(
        ["create", "--yes"],
        13,
        envelope(
            "escalated",
            details={
                "plan": PLAN,
                "escalated_hooks": ["pre-create"],
                "decision_ids": ["dec-1"],
                "hook": "pre-create",
                "hook_stderr": "needs\x1b[31m review",
            },
        ),
    )
    got = write(f)
    assert (got.outcome, got.kind) == ("failed", "escalated")
    assert got.escalation == tc.Escalation(
        hooks=("pre-create",),
        decision_ids=("dec-1",),
        reason=sanitize.sanitize("needs\x1b[31m review"),
    )
    assert got.error is not None and (got.error.code, got.error.exit_code) == ("escalated", 13)
    assert got.escalation is not None and "\x1b" not in got.escalation.reason


def test_escalation_without_details_still_maps(f: Fixture) -> None:
    f.fail(["create", "--yes"], 13, envelope("escalated"))
    got = write(f)
    assert got.kind == "escalated" and got.escalation == tc.Escalation(
        hooks=(), decision_ids=(), reason=""
    )


@pytest.mark.parametrize(
    ("exit", "code", "reason"),
    [
        (13, "confirmation_required", None),
        (2, "usage", "invalid_combination"),
        (2, "usage", "yes_requires_expect_plan"),
        (2, "invalid_config", "config_invalid"),
        (20, "declined", "declined"),
    ],
)
def test_row_cannot_happen_with_yes_is_internal_and_failed(
    f: Fixture, exit: int, code: str, reason: str | None
) -> None:
    f.fail(["create", "--yes"], exit, envelope(code, reason=reason))
    got = write(f)
    assert (got.outcome, got.kind) == ("failed", "internal")
    assert got.error is not None and (got.error.code, got.error.exit_code) == ("internal", 1)


@pytest.mark.parametrize(
    ("exit", "code", "reason"),
    [
        (20, "stale_ticket", "stale_ticket"),
        (20, "precondition_failed", "precondition_failed"),
        (13, "unavailable", None),  # an undocumented pairing: not in the schema, so sent raw
        (14, "internal", None),
        (30, "no_such_transition", "no_such_transition"),
    ],
)
def test_row_any_other_exit_and_code_is_lower_failed(
    f: Fixture, exit: int, code: str, reason: str | None
) -> None:
    f.raw(["create", "--yes"], exit, json.dumps(envelope(code, reason=reason)))
    got = write(f)
    assert got.outcome == "failed"
    assert got.error is not None and (got.error.code, got.error.exit_code) == ("lower_failed", 12)


def test_row_exit_20_already_exists(f: Fixture) -> None:
    f.fail(["create", "--yes"], 20, load_sample("ticketctl", "error-already-exists"))
    got = write(f)
    assert (got.outcome, got.kind, got.existing_key) == ("failed", "already_exists", "DEMO-4")
    assert got.error is not None and (got.error.code, got.error.reason) == (
        "refused",
        "already_created",
    )
    assert got.error.details["existing_key"] == "DEMO-4"


def test_row_exit_21_ambiguous(f: Fixture) -> None:
    f.fail(["create", "--yes"], 21, envelope("ambiguous_site", details={"candidates": ["a", "b"]}))
    got = write(f)
    assert (got.outcome, got.kind) == ("failed", "ambiguous")
    assert got.error is not None and got.error.exit_code == 21
    assert got.error.details["candidates"] == ["a", "b"]


@pytest.mark.parametrize(
    ("exit", "code", "reason"),
    [
        (22, "invalid_request", "invalid_value"),
        (22, "invalid_request", "secret_in_body"),
        (10, "not_found", None),
    ],
)
def test_row_exit_22_and_10_are_blocked(
    f: Fixture, exit: int, code: str, reason: str | None
) -> None:
    f.fail(["create", "--yes"], exit, envelope(code, reason=reason))
    got = write(f)
    assert (got.outcome, got.kind) == ("failed", "blocked")
    assert got.blocked is not None and got.blocked.reason == (reason or code)
    assert got.error is not None and got.error.exit_code == 22


def test_blocked_missing_required_fields_maps_to_its_own_code(f: Fixture) -> None:
    f.fail(
        ["create", "--yes"],
        22,
        envelope(
            "invalid_request",
            reason="missing_required_fields",
            details={"required_fields": [{"name": "C", "kind": "option"}]},
        ),
    )
    got = write(f)
    assert got.error is not None and got.error.code == "missing_required_fields"
    assert got.error.details["required_fields"] == [{"name": "C", "kind": "option"}]


def test_row_exit_1_stays_unknown(f: Fixture) -> None:
    f.fail(["create", "--yes"], 1, envelope("internal", reason="audit_failed"))
    got = write(f)
    assert (got.outcome, got.kind) == ("unknown", "unknown")
    assert got.error is not None and (got.error.code, got.error.exit_code) == ("internal", 1)


def test_row_death_by_signal_stays_unknown(f: Fixture) -> None:
    f.sc.add("ticketctl", match=["create", "--yes"], signal="SIGINT")
    got = write(f)
    assert (got.outcome, got.kind) == ("unknown", "unknown")
    assert got.error is not None and got.error.exit_code == 1


@pytest.mark.parametrize("exit", [0, 12, 22, 130, 99])
def test_row_unreadable_output_stays_unknown(f: Fixture, exit: int) -> None:
    f.raw(["create", "--yes"], exit, "<html>nope</html>")
    got = write(f)
    assert (got.outcome, got.kind) == ("unknown", "unknown")
    assert got.error is not None and got.error.exit_code == 1


def test_an_envelope_without_a_code_is_unreadable_and_unknown(f: Fixture) -> None:
    f.sc.add(
        "ticketctl",
        match=["create", "--yes"],
        exit=22,
        stdout=json.dumps({"error": {"message": "x"}}),
    )
    assert write(f).outcome == "unknown"


def test_a_timeout_on_the_write_stays_unknown(f: Fixture) -> None:
    f.add(["create", "--yes"], OK, "ticketctl/cli/create.json", delay=5)
    client = tc.Client(f.sc.env(), program=f.sc.program("ticketctl"), write_timeout=0.3)
    got = client.create_write(f.request(), expect_plan=HASH)
    assert (got.outcome, got.kind) == ("unknown", "unknown")


def test_a_missing_ticketctl_on_the_write_is_failed_tool_missing(
    f: Fixture, tmp_path: Path
) -> None:
    client = tc.Client(f.sc.env(), program=str(tmp_path / "absent"))
    got = client.create_write(f.request(), expect_plan=HASH)
    assert (got.outcome, got.kind) == ("failed", "tool_missing")
    assert got.error is not None and got.error.code == "tool_missing"


def test_truncated_write_output_stays_unknown(f: Fixture) -> None:
    f.add(["create", "--yes"], OK, "ticketctl/cli/create.json")
    client = tc.Client(f.sc.env(), program=f.sc.program("ticketctl"), max_output=64)
    assert client.create_write(f.request(), expect_plan=HASH).outcome == "unknown"


def test_an_error_message_never_holds_provider_text(f: Fixture) -> None:
    for exit, code in (
        (11, "vetoed"),
        (12, "rejected"),
        (13, "escalated"),
        (22, "invalid_request"),
    ):
        f.fail(
            ["create", "--yes"],
            exit,
            envelope(code, reason="invalid_value" if exit == 22 else None, message="LEAK-ME"),
        )
        got = write(f)
        assert got.error is not None and "LEAK-ME" not in got.error.message


# --- sprint add -----------------------------------------------------------------------


def sprint_plan(f: Fixture, **kw: Any) -> Any:
    return f.client.sprint_add_plan("DEMO-4", sprint_id=2, site="main", actor="human:me", **kw)


SPRINT_PLAN = {
    "action": "sprint_add",
    "site": "main",
    "key": "DEMO-4",
    "actor": "human:me",
    "steps": [{"kind": "sprint_add", "sprint": "2"}],
    "changes": [{"name": "sprints", "from": [], "to": ["2: Sprint two"]}],
    "warnings": ["sprint_moved"],
    "dedupe_key": None,
    "dedupe_match": None,
    "plan_sha256": "b" * 64,
}


def test_sprint_add_plan_argv_and_parse(f: Fixture) -> None:
    f.add(["sprint", "add"], SPRINT_PLAN, "ticketctl/cli/sprint-add.json")
    got = sprint_plan(f, board="Board 1")
    assert got.plan_sha256 == "b" * 64 and got.warnings == ("sprint_moved",)
    assert got.steps_empty is False
    assert got.sprint_changes == ("2: Sprint two",)
    assert f.argv() == [
        "sprint",
        "add",
        "DEMO-4",
        "--dry-run",
        "--json",
        "--sprint=2",
        "--site=main",
        "--board=Board 1",
        "--actor=human:me",
    ]


def test_sprint_add_plan_with_no_steps_means_already_in_the_sprint(f: Fixture) -> None:
    plan = {**SPRINT_PLAN, "steps": [], "warnings": []}
    f.add(["sprint", "add"], plan, "ticketctl/cli/sprint-add.json")
    assert sprint_plan(f).steps_empty is True


@pytest.mark.parametrize("exit", [12, 20, 21, 10, 2, 22])
def test_sprint_add_plan_failures_raise(f: Fixture, exit: int) -> None:
    code = {
        12: "unavailable",
        20: "sprint_closed",
        21: "ambiguous_sprint",
        10: "not_found",
        2: "usage",
        22: "invalid_request",
    }[exit]
    reason = {20: "sprint_closed", 2: "invalid_combination", 22: "invalid_value"}.get(exit)
    details = {"candidates": ["a"]} if exit == 21 else None
    f.fail(["sprint", "add"], exit, envelope(code, reason=reason, details=details))
    with pytest.raises(CliError) as e:
        sprint_plan(f)
    assert e.value.exit_code in (12, 20, 21, 22)
    if exit == 20:
        assert (e.value.code, e.value.reason) == ("refused", "sprint_closed")


def test_sprint_add_write_argv(f: Fixture) -> None:
    f.add(
        ["sprint", "add"],
        load_sample("ticketctl", "sprint-add-ok"),
        "ticketctl/cli/sprint-add.json",
    )
    got = f.client.sprint_add_write(
        "DEMO-4",
        sprint_id=2,
        site="main",
        actor="human:me",
        expect_plan="b" * 64,
        decision_ids=("d",),
    )
    assert got.step == "done" and got.error is None
    argv = f.argv()
    assert argv[:4] == ["sprint", "add", "DEMO-4", "--yes"]
    for want in (
        "--expect-plan=" + "b" * 64,
        "--sprint=2",
        "--site=main",
        "--actor=human:me",
        "--decision-id=d",
    ):
        assert want in argv
    assert "--dry-run" not in argv


def test_sprint_add_unchanged_is_done(f: Fixture) -> None:
    unchanged = {**load_sample("ticketctl", "create-reused"), "action": "sprint_add"}
    f.add(["sprint", "add"], unchanged, "ticketctl/cli/sprint-add.json")
    assert (
        f.client.sprint_add_write(
            "DEMO-4", sprint_id=2, site="main", actor="human:me", expect_plan="b" * 64
        ).step
        == "done"
    )


@pytest.mark.parametrize(
    ("exit", "code", "reason", "step"),
    [
        (20, "stale_ticket", "stale_ticket", "stale"),
        (13, "escalated", None, "escalated"),
        (11, "vetoed", None, "failed"),
        (12, "rejected", None, "failed"),
        (20, "sprint_closed", "sprint_closed", "failed"),
        (2, "usage", "invalid_combination", "failed"),
        (21, "ambiguous_sprint", None, "failed"),
        (12, "outcome_unknown", None, "unknown"),
        (1, "internal", None, "unknown"),
    ],
)
def test_sprint_add_write_exits(
    f: Fixture, exit: int, code: str, reason: str | None, step: str
) -> None:
    f.fail(
        ["sprint", "add"],
        exit,
        envelope(code, reason=reason, details={"candidates": ["x"]} if exit == 21 else None),
    )
    got = f.client.sprint_add_write(
        "DEMO-4", sprint_id=2, site="main", actor="human:me", expect_plan="b" * 64
    )
    assert got.step == step
    if step == "done":
        assert got.error is None
    else:
        assert got.error is not None


def test_sprint_add_write_unreadable_and_signal_are_unknown(f: Fixture) -> None:
    f.raw(["sprint", "add"], 0, "garbage")
    f.sc.add("ticketctl", match=["sprint", "add"], signal="SIGINT")
    a = f.client.sprint_add_write(
        "DEMO-4", sprint_id=2, site="main", actor="human:me", expect_plan="b" * 64
    )
    b = f.client.sprint_add_write(
        "DEMO-4", sprint_id=2, site="main", actor="human:me", expect_plan="b" * 64
    )
    assert (a.step, b.step) == ("unknown", "unknown")


def test_sprint_add_refuses_a_bad_key_or_hash_before_a_call(f: Fixture) -> None:
    with pytest.raises(CliError):
        f.client.sprint_add_plan("-x", sprint_id=2, site="main", actor="human:me")
    with pytest.raises(CliError):
        f.client.sprint_add_write(
            "DEMO-4", sprint_id=2, site="main", actor="human:me", expect_plan="nope"
        )
    assert f.sc.calls("ticketctl") == []


# --- sanitized text -------------------------------------------------------------------


def test_lower_error_is_sanitized_and_capped(f: Fixture) -> None:
    long = "x" * 4000 + "\x1b[2J"
    f.fail(["create", "--yes"], 12, envelope("unavailable", message=long))
    got = write(f)
    assert got.error is not None
    msg = got.error.details["lower_error"]["message"]
    assert "\x1b" not in msg and len(msg) <= tc.MAX_LOWER_MESSAGE


# --- round 1 review fixes (F1-F15) --------------------------------------------------------


def sprint_write(f: Fixture) -> tc.SprintWrite:
    return f.client.sprint_add_write(
        "DEMO-4", sprint_id=2, site="main", actor="human:me", expect_plan="b" * 64
    )


# F1: an exit 12 envelope that says outcome_unknown is unknown, whatever its code.
@pytest.mark.parametrize(
    "code", ["provider_changed", "timeout", "unavailable", "rejected", "rate_limited"]
)
def test_f1_exit_12_with_the_outcome_unknown_flag_keeps_a_create_unknown(
    f: Fixture, code: str
) -> None:
    f.fail(["create", "--yes"], 12, envelope(code, outcome_unknown=True))
    got = write(f)
    assert (got.outcome, got.kind) == ("unknown", "outcome_unknown")
    assert got.error is not None and got.error.code == "outcome_unknown"


@pytest.mark.parametrize(
    "code", ["provider_changed", "timeout", "unavailable", "rejected", "rate_limited"]
)
def test_f1_exit_12_with_the_outcome_unknown_flag_keeps_a_sprint_add_unknown(
    f: Fixture, code: str
) -> None:
    f.fail(["sprint", "add"], 12, envelope(code, outcome_unknown=True))
    got = sprint_write(f)
    assert (got.step, got.kind) == ("unknown", "outcome_unknown")


@pytest.mark.parametrize("code", ["provider_changed", "timeout", "unavailable"])
def test_f1_exit_12_with_the_flag_false_is_still_failed(f: Fixture, code: str) -> None:
    f.fail(["create", "--yes"], 12, envelope(code, outcome_unknown=False))
    got = write(f)
    assert (got.outcome, got.kind) == ("failed", "lower_failed")
    f.fail(["sprint", "add"], 12, envelope(code, outcome_unknown=False))
    assert sprint_write(f).step == "failed"


def test_f1_a_flag_that_is_not_the_boolean_true_does_not_count(f: Fixture) -> None:
    body = envelope("timeout")
    body["error"]["outcome_unknown"] = "true"
    f.sc.add("ticketctl", match=["create", "--yes"], exit=12, stdout=json.dumps(body))
    assert write(f).outcome == "failed"
    del body["error"]["outcome_unknown"]
    f.sc.add("ticketctl", match=["create", "--yes"], exit=12, stdout=json.dumps(body))
    assert write(f).outcome == "failed"


# F2 / F4: a malformed probe answer is a failure, never a crash and never ok.
@pytest.mark.parametrize("key", ["problems", "queries"])
@pytest.mark.parametrize("value", [5, True, False, {}, {"a": 1}, "x", ""])
def test_f2_probe_members_that_are_not_lists_are_lower_failed(
    f: Fixture, key: str, value: Any
) -> None:
    body = {"probe": True, "valid": True, "warnings": [], "sites": [{"site": "main", key: value}]}
    f.sc.add("ticketctl", match=["validate"], stdout=json.dumps(body))
    with pytest.raises(CliError) as e:
        f.client.validate_probe()
    assert e.value.code == "lower_failed"


def test_f2_absent_or_null_probe_members_are_fine(f: Fixture) -> None:
    body = {
        "probe": True,
        "valid": True,
        "warnings": [],
        "sites": [{"site": "main", "problems": None, "queries": None}, {"site": "b"}],
    }
    f.sc.add("ticketctl", match=["validate"], stdout=json.dumps(body))
    assert f.client.validate_probe().ok is True


@pytest.mark.parametrize("probe", [False, None, "true", 1, 0])
def test_f4_a_probe_flag_that_is_not_true_is_lower_failed(f: Fixture, probe: Any) -> None:
    body = {"probe": probe, "valid": True, "warnings": [], "sites": []}
    f.sc.add("ticketctl", match=["validate"], stdout=json.dumps(body))
    with pytest.raises(CliError) as e:
        f.client.validate_probe()
    assert e.value.code == "lower_failed"


@pytest.mark.parametrize("sites", ["missing", None, {}, "x", 5])
def test_f4_sites_that_is_not_a_list_is_lower_failed(f: Fixture, sites: Any) -> None:
    body: dict[str, Any] = {"probe": True, "valid": True, "warnings": []}
    if sites != "missing":
        body["sites"] = sites
    f.sc.add("ticketctl", match=["validate"], stdout=json.dumps(body))
    with pytest.raises(CliError) as e:
        f.client.validate_probe()
    assert e.value.code == "lower_failed"


# F3: the write budget is above ticketctl's own 120 s deadline plus its hooks.
def test_f3_the_write_budget_is_above_ticketctls_own_deadline() -> None:
    assert tc.WRITE_TIMEOUT >= 300.0


def test_f3_a_write_call_uses_the_write_budget_and_a_read_the_read_budget(
    f: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []
    real = gateway.run

    def spy(argv: Any, **kw: Any) -> Any:
        seen.append(kw["timeout"])
        return real(argv, **kw)

    monkeypatch.setattr(tc.gateway, "run", spy)
    f.add(["create", "--yes"], OK, "ticketctl/cli/create.json")
    f.add(["get"], load_sample("ticketctl", "get-fields"), "ticketctl/cli/get.json")
    write(f)
    f.client.get("DEMO-2", site="main")
    assert seen == [tc.WRITE_TIMEOUT, tc.CALL_TIMEOUT]
    assert tc.CALL_TIMEOUT == 60.0


# F5: a plan must echo the request.
def test_f5_a_create_plan_with_another_action_is_lower_failed(f: Fixture) -> None:
    f.sc.add(
        "ticketctl",
        match=["create", "--dry-run"],
        stdout=json.dumps({**PLAN, "action": "sprint_add"}),
    )
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request())
    assert e.value.code == "lower_failed"


@pytest.mark.parametrize("echoed", ["other-key", None])
def test_f5_a_create_plan_with_another_dedupe_key_is_lower_failed(
    f: Fixture, echoed: str | None
) -> None:
    f.sc.add(
        "ticketctl",
        match=["create", "--dry-run"],
        stdout=json.dumps({**PLAN, "dedupe_key": echoed}),
    )
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request())
    assert e.value.code == "lower_failed"


def test_f5_a_sprint_plan_with_another_action_is_lower_failed(f: Fixture) -> None:
    f.sc.add(
        "ticketctl",
        match=["sprint", "add"],
        stdout=json.dumps({**SPRINT_PLAN, "action": "create"}),
    )
    with pytest.raises(CliError) as e:
        sprint_plan(f)
    assert e.value.code == "lower_failed"


# F8: exit 21 is ambiguity for every read, even with an unreadable body.
@pytest.mark.parametrize("body", ["<html>", ""])
def test_f8_exit_21_with_an_unreadable_body_is_ambiguous_with_no_candidates(
    f: Fixture, body: str
) -> None:
    f.raw(["get"], 21, body)
    with pytest.raises(CliError) as e:
        f.client.get("DEMO-2", site="main")
    assert (e.value.code, e.value.exit_code) == ("ambiguous", 21)
    assert e.value.details["candidates"] == []
    f.raw(["create", "--dry-run"], 21, body)
    with pytest.raises(CliError) as e2:
        f.client.create_plan(f.request())
    assert (e2.value.code, e2.value.exit_code) == ("ambiguous", 21)


def test_f8_an_unreadable_exit_21_write_stays_unknown(f: Fixture) -> None:
    f.raw(["create", "--yes"], 21, "<html>")
    assert write(f).outcome == "unknown"


# F9: the retry advice is for create only.
def test_f9_the_unknown_message_of_a_sprint_add_has_no_same_key_clause(f: Fixture) -> None:
    f.fail(["sprint", "add"], 12, envelope("outcome_unknown", outcome_unknown=True))
    got = sprint_write(f)
    assert got.error is not None and "same key" not in got.error.message
    f.fail(["create", "--yes"], 12, envelope("outcome_unknown", outcome_unknown=True))
    got_create = write(f)
    assert got_create.error is not None and "same key" in got_create.error.message


# F10: a landed create needs a key and an http(s) url.
@pytest.mark.parametrize("url", [None, "javascript:alert(1)", "ftp://x/y", ""])
def test_f10_exit_0_without_a_usable_url_is_unknown(f: Fixture, url: str | None) -> None:
    body = copy.deepcopy(OK)
    body["url"] = url
    f.sc.add("ticketctl", match=["create", "--yes"], stdout=json.dumps(body))
    got = write(f)
    assert (got.outcome, got.kind) == ("unknown", "outcome_unknown")
    assert got.key is None and got.error is not None


def test_f10_exit_0_with_no_url_member_is_unknown(f: Fixture) -> None:
    body = copy.deepcopy(OK)
    del body["url"]
    f.sc.add("ticketctl", match=["create", "--yes"], stdout=json.dumps(body))
    assert write(f).outcome == "unknown"


# F11: a create plan carries its dedupe members (null allowed).
@pytest.mark.parametrize("key", ["dedupe_key", "dedupe_match", "action"])
def test_f11_a_create_plan_missing_a_dedupe_member_is_lower_failed(f: Fixture, key: str) -> None:
    plan = copy.deepcopy(PLAN)
    del plan[key]
    f.sc.add("ticketctl", match=["create", "--dry-run"], stdout=json.dumps(plan))
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request())
    assert e.value.code == "lower_failed"


# F12: an interrupted write is unknown, whatever it printed.
@pytest.mark.parametrize("exit", [129, 130, 143])
def test_f12_a_signal_end_answer_with_an_envelope_is_unknown_for_a_create(
    f: Fixture, exit: int
) -> None:
    f.raw(["create", "--yes"], exit, json.dumps(envelope("internal")))
    got = write(f)
    assert (got.outcome, got.kind) == ("unknown", "unknown")


@pytest.mark.parametrize("exit", [129, 130, 143])
def test_f12_a_signal_end_answer_with_an_envelope_is_unknown_for_a_sprint_add(
    f: Fixture, exit: int
) -> None:
    f.raw(["sprint", "add"], exit, json.dumps(envelope("internal")))
    assert sprint_write(f).step == "unknown"


# F14: --set names follow the field-name rules, reserved names included.
@pytest.mark.parametrize("name", ["title", "Description", "labels", "parent", "Bad\x00", ""])
def test_f14_a_reserved_or_invalid_set_name_is_internal_and_nothing_is_sent(
    f: Fixture, name: str
) -> None:
    value = f.tmp / "v.txt"
    value.write_text("v")
    with pytest.raises(CliError) as e:
        f.client.create_plan(f.request(set_files=((name, value),)))
    assert e.value.code == "internal"
    assert f.sc.calls("ticketctl") == []


# F15: a board follows the board grammar, categories included.
@pytest.mark.parametrize("bad", ["a b", "a\ud800b", "a​b", "ab", "a͸b", ""])
def test_f15_a_board_with_a_rejected_category_is_refused_before_a_call(
    f: Fixture, bad: str
) -> None:
    with pytest.raises(CliError) as e:
        f.client.sprints_list(site="main", board=bad)
    assert e.value.code == "internal"
    with pytest.raises(CliError):
        f.client.sprint_add_plan("DEMO-4", sprint_id=2, site="main", actor="human:me", board=bad)
    assert f.sc.calls("ticketctl") == []


def test_a_sprint_date_cut_never_leaves_half_a_replacement_marker(f: Fixture) -> None:
    start = "d" * 60 + "\x1b\u202e\r\x85"
    f.sc.add(
        "ticketctl",
        match=["sprints", "list"],
        stdout=json.dumps(
            {
                "site": "main",
                "sprints": [{"id": 1, "name": "x", "state": "active", "board": 1, "start": start}],
            }
        ),
    )
    (one,) = f.client.sprints_list(site="main", project="DEMO", state="active", limit=26)
    assert one.start == "d" * 60
