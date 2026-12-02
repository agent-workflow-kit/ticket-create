"""The cross-tool contracts: what ticket-create relies on from its siblings (issue #45).

``tests/sibling_contracts.py`` lists the facts, ``tests/sibling_facts.py`` pins the ones no
schema copy carries, and ``docs/contracts.md`` shows the table. The first block keeps the three
equal; the rest pins each fact that had no test. Sibling documents are never imported or run.
"""

from __future__ import annotations

import ast
import itertools
import json
import re
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from tests import sibling_contracts as registry
from tests import sibling_facts as facts
from tests import support
from tests.test_fakes import call as fake_call
from tests.test_ticketctl_client import HASH, OK, PLAN, SPRINT_PLAN, Fixture, write
from ticket_create import drafts, gate, grammars, manage, session, siblings
from ticket_create import ticketctl_client as tc
from ticket_create.errors import CliError
from ticket_create.session import Launch

ROOT = Path(__file__).parent.parent
TESTS = ROOT / "tests"
SRC = ROOT / "src" / "ticket_create"
INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
CONTRACTS = ROOT / "docs" / "contracts.md"
DRAFT = "0123456789abcdef0123456789abcdef"
AGENT = "ag-abcdefgh"
REPO = "host.example/group/project"


# --- the registry, the pinned copies and the document agree ---------------------------------


def _test_functions(file: str) -> set[str]:
    tree = ast.parse((TESTS / file).read_text(encoding="utf-8"))
    return {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}


def test_the_registry_ids_are_unique_and_named_by_tool() -> None:
    ids = [f.id for f in registry.FACTS]
    assert len(ids) == len(set(ids))
    prefix = {"ticketctl": "T-", "agent-spawn": "A-", "claude-session": "C-", "memoctl": "M-"}
    for f in registry.FACTS:
        assert f.id.startswith(prefix[f.tool]), f.id
    assert {f.tool for f in registry.FACTS} == set(support.PINNED_SIBLINGS)


def test_the_documented_versions_are_the_pinned_versions() -> None:
    assert registry.DOC_VERSIONS == support.pins()


def test_every_cited_test_and_pinned_copy_exists() -> None:
    for f in registry.FACTS:
        for pin in f.pins:
            assert (support.SCHEMAS / pin).is_file(), (f.id, pin)
        for cited in f.tests:
            file, _, name = cited.partition("::")
            assert name in _test_functions(file), (f.id, cited)


def test_every_fact_has_a_pin_or_a_test_or_says_what_is_missing() -> None:
    for f in registry.FACTS:
        assert f.status in ("pinned", "unverified"), f.id
        if f.status == "pinned":
            assert f.pins or f.tests, f.id
        if f.status == "unverified":
            assert f.note, f.id


def test_every_pinned_schema_is_cited_by_a_fact() -> None:
    cited = {pin for f in registry.FACTS for pin in f.pins}
    on_disk = {
        p.relative_to(support.SCHEMAS).as_posix()
        for p in support.SCHEMAS.rglob("*.json")
        if p.name != "PINS.json"
    }
    # the schemas that only back the tests of other schemas ($ref targets) need no row of their own
    refs_only = {
        "agent-spawn/defs.json",
        "ticketctl/defs.json",
        "memoctl/defs.json",
        "ticketctl/cli/sites.json",
        "ticketctl/cli/create.json",
    }
    assert on_disk - cited <= refs_only, sorted(on_disk - cited - refs_only)


def test_the_contracts_document_shows_the_registry() -> None:
    text = CONTRACTS.read_text(encoding="utf-8")
    begin, end = "<!-- contracts:begin -->", "<!-- contracts:end -->"
    block = text.split(begin)[1].split(end)[0].strip()
    assert block == registry.render_table(), (
        "docs/contracts.md differs from tests/sibling_contracts.py; "
        "regenerate the table with `python -m tests.sibling_contracts`"
    )


def test_the_dependencies_section_links_the_contracts_document() -> None:
    section = INTERFACE.split("## Dependencies")[1].split("## Upgrades")[0]
    assert "(contracts.md)" in section


# --- ticketctl ---------------------------------------------------------------------------------

ALL_TICKETCTL_FLAGS = facts.TICKETCTL_GLOBAL_FLAGS.union(*facts.TICKETCTL_COMMAND_FLAGS.values())


def _flags(argv: list[str]) -> set[str]:
    return {a.split("=", 1)[0] for a in argv if a.startswith("--")}


def test_every_ticketctl_flag_the_client_can_send_is_documented() -> None:
    tree = ast.parse((SRC / "ticketctl_client.py").read_text(encoding="utf-8"))
    sent: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_flag"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            sent.add("--" + node.args[0].value)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and re.fullmatch(r"--[a-z][a-z-]*", node.value)
        ):
            sent.add(node.value)
    assert {"--expect-plan", "--dedupe-key", "--text-file", "--probe"} <= sent
    assert sent <= ALL_TICKETCTL_FLAGS, sorted(sent - ALL_TICKETCTL_FLAGS)


@pytest.fixture
def f(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


def test_the_create_and_sprint_add_calls_use_only_their_documented_flags(
    f: Fixture, tmp_path: Path
) -> None:
    extra = tmp_path / "field.txt"
    extra.write_text("v")
    f.add(["create", "--dry-run"], PLAN, "ticketctl/cli/plan.json")
    f.add(["create", "--yes"], OK, "ticketctl/cli/create.json")
    f.client.create_plan(
        f.request(parent="DEMO-1", assign="me", labels=("a",), set_files=(("Points", extra),))
    )
    write(f, decision_ids=("d1",), override_escalation=True)
    allowed = facts.TICKETCTL_GLOBAL_FLAGS | facts.TICKETCTL_COMMAND_FLAGS["create"]
    for call in f.sc.calls("ticketctl"):
        assert call["argv"][0] == "create"
        assert _flags(call["argv"]) <= allowed, sorted(_flags(call["argv"]) - allowed)
        assert "--yes" in call["argv"] or "--dry-run" in call["argv"]
    (tmp_path / "s").mkdir()
    g = Fixture(tmp_path / "s")
    g.add(["sprint", "add"], SPRINT_PLAN, "ticketctl/cli/sprint-add.json", times=None)
    g.client.sprint_add_plan("DEMO-4", sprint_id=2, site="main", actor="human:me", board="B")
    g.client.sprint_add_write(
        "DEMO-4", sprint_id=2, site="main", actor="human:me", expect_plan="b" * 64,
        decision_ids=("d",), board="B", override_escalation=True,
    )  # fmt: skip
    allowed = facts.TICKETCTL_GLOBAL_FLAGS | facts.TICKETCTL_COMMAND_FLAGS["sprint add"]
    for call in g.sc.calls("ticketctl"):
        assert call["argv"][:2] == ["sprint", "add"]
        assert _flags(call["argv"]) <= allowed, sorted(_flags(call["argv"]) - allowed)


def test_every_ticketctl_yes_call_carries_expect_plan_and_a_create_carries_the_dedupe_key(
    f: Fixture,
) -> None:
    f.add(["create", "--yes"], OK, "ticketctl/cli/create.json")
    write(f)
    argv = f.argv()
    assert "--yes" in argv
    assert any(a == f"--expect-plan={HASH}" for a in argv)
    assert any(a.startswith("--dedupe-key=") for a in argv)
    f.add(["create", "--dry-run"], PLAN, "ticketctl/cli/plan.json")
    f.client.create_plan(f.request())
    plan_argv = f.argv()
    assert "--yes" not in plan_argv and "--expect-plan" not in " ".join(plan_argv)
    (f.tmp / "s").mkdir()
    g = Fixture(f.tmp / "s")
    g.add(["sprint", "add"], load_sprint_ok(), "ticketctl/cli/sprint-add.json")
    g.client.sprint_add_write(
        "DEMO-4", sprint_id=2, site="main", actor="human:me", expect_plan="b" * 64
    )
    assert "--yes" in g.argv() and "--expect-plan=" + "b" * 64 in g.argv()


def load_sprint_ok() -> Any:
    return support.load_sample("ticketctl", "sprint-add-ok")


LOWER_END = "An error before any run"


def _lower_section() -> str:
    parts = INTERFACE.split("## Lower tool exits")[1].split(LOWER_END)
    assert len(parts) == 2, f"the marker {LOWER_END!r} is gone: the Lower table has no end"
    assert "\n## " not in parts[0], "the Lower tool exits section ran into another section"
    return parts[0]


def _lower_rows(tool: str) -> list[tuple[str, str]]:
    """The (exit cell, ticket-create does cell) of each row of the Lower table for ``tool``."""
    current = ""
    rows: list[tuple[str, str]] = []
    for line in _lower_section().splitlines():
        if not line.startswith("|") or line.startswith("|---") or line.startswith("| Call"):
            continue
        parts = [p.strip() for p in line.strip().strip("|").split("|")]
        assert len(parts) == 4, f"a Lower table row must have 4 cells: {line[:60]!r}"
        if parts[0]:
            current = parts[0]
        if current.startswith(f"`{tool}") or current.startswith(f"`agent-spawn {tool}"):
            rows.append((parts[1], parts[2]))
    return rows


def _lower_table(tool: str) -> list[str]:
    """The exit cells of the Lower tool exits table's rows for ``tool``."""
    return [exit_cell for exit_cell, _ in _lower_rows(tool)]


def _leading_ints(cell: str) -> set[int]:
    m = re.match(r"\s*(\d+(?:\s*(?:,|to)\s*\d+)*)", cell)
    if not m:
        return set()
    nums = [int(n) for n in re.findall(r"\d+", m.group(1))]
    if " to " in m.group(1):
        return set(range(nums[0], nums[1] + 1))
    return set(nums)


def test_the_ticketctl_exits_the_lower_table_names_are_documented() -> None:
    rows = _lower_rows("ticketctl")
    assert len(rows) >= 20, len(rows)
    assert rows[0] == ("0", "records the key, URL and `reused`"), rows[0]  # the parse is whole
    named: set[int] = set()
    for exit_cell, _ in rows:
        named |= _leading_ints(exit_cell)
    # every exit the Lower table names, spelled out: a new exit in the constants (or a new one in
    # the table) must change this set on purpose
    expected = facts.TICKETCTL_LOWER_TABLE_EXITS
    assert named == expected, sorted(named ^ expected)
    assert facts.TICKETCTL_LOWER_TABLE_EXITS <= facts.TICKETCTL_EXITS
    assert {0, 1, 2, 10, 11, 12, 13, 20, 21, 22} <= named


def test_the_lower_table_names_only_exit_and_reason_pairs_ticketctl_documents() -> None:
    pairs: set[tuple[int, str]] = set()
    for exit_cell, _ in _lower_rows("ticketctl"):
        for m in re.finditer(r"\b(\d+) `([a-z_]+)`", exit_cell):
            pairs.add((int(m.group(1)), m.group(2)))
    assert {
        (20, "already_exists"), (12, "outcome_unknown"), (13, "escalated"), (12, "partial"),
        (20, "sprint_closed"), (20, "stale_ticket"),
    } <= pairs, sorted(pairs)  # fmt: skip
    for code, reason in sorted(pairs):
        assert reason in facts.TICKETCTL_EXIT_REASONS[code], (code, reason)


def test_the_lower_table_gives_each_create_exit_its_meaning() -> None:
    rows = _lower_rows("ticketctl")
    for exit_pattern, does in (
        (r"20 `already_exists`", "already_created"),
        (r"21", "exits 21 with the candidates"),
        (r"12 with `error\.outcome_unknown` true.*", "exits 12 `outcome_unknown`"),
        (r"13 `escalated`", "escalation question"),
        (r"22, 10", "`blocked` state"),
        (r"11", "exits 11"),
    ):
        hits = [d for e, d in rows if re.fullmatch(exit_pattern, e) and does in d]
        assert hits, (exit_pattern, does)


def _anchored(pattern: str) -> str:
    return pattern.removeprefix("^").removesuffix("$").replace("(?:", "(")


def test_our_grammars_fit_ticketctls_dedupe_key_and_actor() -> None:
    assert tc._DEDUPE_KEY == facts.TICKETCTL_DEDUPE_KEY
    assert grammars.MAX_DECISION_IDS <= facts.TICKETCTL_DECISION_IDS_MAX
    assert _anchored(grammars.DECISION_ID) == facts.TICKETCTL_DEDUPE_KEY
    assert _anchored(grammars.ACTOR) == facts.TICKETCTL_ACTOR
    assert re.fullmatch(facts.TICKETCTL_DEDUPE_KEY, PLAN["dedupe_key"])
    assert re.fullmatch(facts.TICKETCTL_ACTOR, "auto:ticket-create")


def test_override_escalation_is_only_sent_when_asked_and_never_by_a_plan_call(
    f: Fixture, tmp_path: Path
) -> None:
    f.add(["create", "--dry-run"], PLAN, "ticketctl/cli/plan.json")
    f.add(["create", "--yes"], OK, "ticketctl/cli/create.json", times=None)
    f.client.create_plan(f.request())
    assert "--override-escalation" not in " ".join(f.argv())
    write(f)
    assert not any(a.startswith("--override-escalation") for a in f.argv())
    # the flag is human-only (an `auto:` actor exits 2 `human_only`), so a call that carries it
    # carries a `human:` actor
    assert facts.TICKETCTL_OVERRIDE_ESCALATION_HUMAN_ONLY is True
    write(f, override_escalation=True)
    argv = f.argv()
    assert "--override-escalation=ticketctl" in argv
    assert any(a.startswith("--actor=human:") for a in argv)
    (tmp_path / "s").mkdir()
    g = Fixture(tmp_path / "s")
    g.add(["sprint", "add"], SPRINT_PLAN, "ticketctl/cli/sprint-add.json", times=None)
    g.client.sprint_add_plan("DEMO-4", sprint_id=2, site="main", actor="human:me", board="B")
    assert not any(a.startswith("--override-escalation") for a in g.argv())


def test_the_recorded_plan_has_a_string_description_change() -> None:
    plan = support.load_sample("ticketctl", "create-dry-run")
    (change,) = [c for c in plan["changes"] if c["name"] == "description"]
    assert isinstance(change["to"], str)
    assert change["to"].startswith("Drafted with AI assistance")


# --- agent-spawn -------------------------------------------------------------------------------


def make_launch(**kw: Any) -> Launch:
    base: dict[str, Any] = {
        "draft_id": DRAFT,
        "mode": "headless",
        "skill": "ticket-create:draft-ticket",
        "plugin_dirs": (Path("/opt/plugins/bundled"),),
        "prompt_file": Path("/state/prompts/p.md"),
        "profile": Path("/opt/plugins/bundled/permission-profile.json"),
        "sandbox": "off",
        "setting_sources": (),
        "env_allowlist": (),
        "actor": "auto:ticket-create",
        "input_file": Path("/t/template.md"),
        "repo": REPO,
        "model": "m",
        "timeout_s": 5,
        "cwd": "session-dir",
        "decision_ids": ("d1",),
    }
    base.update(kw)
    return Launch(**base)


def _launch_argvs() -> list[list[str]]:
    out: list[list[str]] = []
    for mode in ("interactive", "headless"):
        launch = make_launch(mode=mode, actor="human:me" if mode == "interactive" else "auto:x")
        out.append(session.build_argv(launch, result_file=Path("/r/f.json")))
        out.append(session.build_argv(launch, result_file=None, dry_run=True))
    window = make_launch(mode="interactive", actor="human:me", placement="window",
                         term_placement="side")  # fmt: skip
    out.append(session.build_argv(window, result_file=Path("/r/f.json")))
    return out


def _resume_argvs() -> list[list[str]]:
    out: list[list[str]] = []
    for mode in ("interactive", "headless"):
        launch = make_launch(mode=mode, actor="human:me" if mode == "interactive" else "auto:x")
        out.append(session.build_resume_argv(launch, AGENT, result_file=Path("/r/f.json")))
    window = make_launch(mode="interactive", actor="human:me", placement="window",
                         term_placement="side")  # fmt: skip
    out.append(session.build_resume_argv(window, AGENT, result_file=Path("/r/f.json")))
    return out


def test_the_launch_flags_are_documented_by_agent_spawn() -> None:
    used: set[str] = set()
    for argv in _launch_argvs():
        used |= _flags(argv)
    assert used <= facts.AGENT_SPAWN_LAUNCH_FLAGS, sorted(used - facts.AGENT_SPAWN_LAUNCH_FLAGS)
    assert {"--no-implicit-done", "--placement", "--result-file", "--label", "--wait"} <= used


def test_the_window_flags_are_documented_by_agent_spawn() -> None:
    """A-19: ``--placement window``, ``--wait`` and ``--term-placement`` exist on launch and resume,
    and the window needs no terminal flag; the first release with the windows is the pinned
    minimum or older."""
    for argvs, documented in (
        (_launch_argvs(), facts.AGENT_SPAWN_LAUNCH_FLAGS),
        (_resume_argvs(), facts.AGENT_SPAWN_RESUME_FLAGS),
    ):
        windows = [a for a in argvs if "window" in a]
        assert windows
        for argv in windows:
            assert {"--placement", "--wait", "--term-placement"} <= _flags(argv) <= documented
            assert argv[argv.index("--placement") + 1] == "window"
    assert facts.AGENT_SPAWN_SINCE["--placement window and --term-placement"] <= _minimum(
        "agent-spawn"
    )


def test_the_resume_flags_are_documented_and_none_is_refused() -> None:
    used: set[str] = set()
    for argv in _resume_argvs():
        used |= _flags(argv)
    assert used <= facts.AGENT_SPAWN_RESUME_FLAGS, sorted(used - facts.AGENT_SPAWN_RESUME_FLAGS)
    assert not used & facts.AGENT_SPAWN_RESUME_REFUSED_FLAGS


def test_the_result_file_mode_is_the_documented_one(tmp_path: Path) -> None:
    sc = support.Scenario(tmp_path)
    sc.add(
        "agent-spawn",
        stdout_json=support.load_sample("agent-spawn", "launch-done"),
        schema="agent-spawn/cli/launch.json",
    )
    target = tmp_path / "result.json"
    assert fake_call(sc, "agent-spawn", "launch", "--json", "--result-file", str(target)).ok
    assert stat.S_IMODE(target.stat().st_mode) == facts.AGENT_SPAWN_RESULT_FILE_MODE == 0o600


def test_every_launch_needs_wtctl_unless_its_cwd_is_the_session_directory() -> None:
    # agent-spawn needs wtctl whenever the launch's cwd is real, also with `--worktree none`
    assert facts.AGENT_SPAWN_WTCTL_NOT_NEEDED_FOR_CWD == "session-dir"
    interactive = session.build_argv(
        make_launch(mode="interactive", actor="human:me", cwd=None), result_file=Path("/r/f.json")
    )
    assert "--cwd" not in interactive  # the caller's cwd is real
    for argv in _launch_argvs():
        assert argv[argv.index("--worktree") + 1] == "none"
    # ticket-create checks wtctl for every launch, its own stricter rule (V-8)
    assert "wtctl" in siblings.WTCTL_NOTE and "--worktree none" in siblings.WTCTL_NOTE


def test_the_agent_id_grammar_is_the_pinned_one() -> None:
    defs = support.load_schema("agent-spawn/defs.json")["$defs"]
    assert _anchored(defs["agent_id"]["pattern"]) == drafts.AGENT_ID_RE
    assert re.fullmatch(drafts.AGENT_ID_RE, AGENT)


def _label_values(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--label"]


def test_our_labels_fit_the_agent_spawn_label_grammar() -> None:
    labels = _label_values(session.build_argv(make_launch(), result_file=Path("/r/f.json")))
    assert len(labels) == 3
    assert len(labels) <= 64
    for label in labels:
        key, sep, value = label.partition("=")
        assert sep == "="
        assert re.fullmatch(facts.AGENT_SPAWN_LABEL_KEY, key)
        assert re.fullmatch(facts.AGENT_SPAWN_LABEL_VALUE, value)
        assert key not in facts.AGENT_SPAWN_RESERVED_LABEL_KEYS


def test_our_actor_and_decision_ids_fit_agent_spawn() -> None:
    assert _anchored(grammars.ACTOR) == facts.AGENT_SPAWN_ACTOR
    assert _anchored(grammars.DECISION_ID) == facts.AGENT_SPAWN_DECISION_ID
    assert grammars.MAX_DECISION_IDS <= facts.AGENT_SPAWN_DECISION_IDS_MAX


class _Writer:
    def try_append(self, *args: Any, **kw: Any) -> None:
        return None


def _teardown_with(code: int) -> bool:
    spawn = SimpleNamespace(
        program="agent-spawn",
        env={},
        timeout=10,
        run=lambda *a, **kw: SimpleNamespace(returncode=code, timed_out=False, not_found=False),
    )
    return manage.teardown(spawn, AGENT, DRAFT, _Writer())  # type: ignore[arg-type]


def test_the_teardown_exits_we_accept_are_documented() -> None:
    for code in sorted(facts.AGENT_SPAWN_TEARDOWN_EXITS):
        assert _teardown_with(code) is (code in (0, 10)), code
    assert gate.AGENT_KIND == "draft-ticket"


def _minimum(tool: str) -> tuple[int, ...]:
    row = [
        ln
        for ln in INTERFACE.split("## Dependencies")[1].splitlines()
        if ln.startswith(f"| {tool} ")
    ]
    m = re.search(r"`?(\d+)\.(\d+)\.(\d+)`?", row[0].split("|")[3])
    assert m
    return tuple(int(g) for g in m.groups())


def test_the_dependency_minimums_cover_the_flags_we_use() -> None:
    assert _minimum("ticketctl") >= max(facts.TICKETCTL_SINCE.values())
    assert _minimum("agent-spawn") >= max(facts.AGENT_SPAWN_SINCE.values())
    assert _minimum("claude-session") >= facts.CLAUDE_SESSION_IMPLICIT_DONE_FLAG_SINCE
    for tool in siblings.TOOLS:
        assert _minimum(tool) == tuple(
            int(n) for n in siblings.SIBLING_BY_TOOL[tool].minimum.split(".")
        )


# --- claude-session ----------------------------------------------------------------------------

OUTCOME = "claude-session/cli/outcome.json"


def _def(name: str) -> Draft202012Validator:
    return Draft202012Validator({"$ref": f"{OUTCOME}#/$defs/{name}"}, registry=support.registry())


def _outcome_defs() -> dict[str, Any]:
    return support.load_schema(OUTCOME)["$defs"]


def test_the_run_fields_we_read_exist_in_claude_sessions_outcome_schema() -> None:
    outcome = _outcome_defs()["outcome"]
    assert {"phase", "outcome", "end_reason", "exit_code", "report", "message"} <= set(
        outcome["properties"]
    )
    report = _outcome_defs()["report"]
    assert {"status", "implicit", "summary", "reason", "artifact"} <= set(report["properties"])
    artifact = _outcome_defs()["artifact"]
    assert {"name", "path", "sha256", "size"} <= set(artifact["properties"])
    # first_working_at is agent-spawn's member (A-16), not claude-session's outcome object
    assert "first_working_at" not in outcome["properties"]
    launch = support.load_schema("agent-spawn/cli/launch.json")
    assert "first_working_at" in launch["properties"]


def test_the_recorded_run_matches_claude_sessions_report_and_outcome_enums() -> None:
    run = support.load_sample("agent-spawn", "launch-done")["run"]
    _def("report").validate(run["report"])
    _def("outcome_value").validate(run["outcome"])
    _def("end_reason").validate(run["end_reason"])
    _def("artifact").validate(
        {"name": "draft.json", "path": "/state/a/draft.json", "sha256": "a" * 64, "size": 10}
    )
    defs = _outcome_defs()
    assert session._REPORT_STATUSES == set(defs["report"]["properties"]["status"]["enum"])
    assert session._OUTCOMES == set(defs["outcome_value"]["enum"]) - {None}


def _schema_exit_map() -> dict[str, int]:
    rules = _outcome_defs()["exit_code_rules"]["allOf"]
    return {
        r["if"]["properties"]["outcome"]["const"]: r["then"]["properties"]["exit_code"]["const"]
        for r in rules
        if "const" in r["if"]["properties"]["outcome"]
    }


def test_the_outcome_exits_of_the_interface_table_are_claude_sessions() -> None:
    section = INTERFACE.split("## Session outcomes")[1].split("Ending with exit 11")[0]
    table: dict[str, int] = {}
    rows = 0
    for line in section.splitlines():
        if not line.startswith("| ") or line.startswith("| Outcome"):
            continue
        assert len(line.split("|")) == 7, f"a Session outcomes row has 5 cells: {line[:60]!r}"
        if rows == 0:
            assert line.startswith("| done (0), report `done`"), line[:60]
        rows += 1
        first = line.split("|")[1]
        for m in re.finditer(r"([a-z]+(?:-[a-z]+)*)(?: or ([a-z]+(?:-[a-z]+)*))? \((\d+)\)", first):
            for name in (m.group(1), m.group(2)):
                if name:
                    table[name] = int(m.group(3))
    assert rows >= 8, rows
    assert set(table) == {
        "done", "blocked", "needs-input", "exited-unreported", "killed", "timeout", "lost",
        "failed",
    }  # fmt: skip
    expected = _schema_exit_map()
    for name, code in table.items():
        assert expected[name] == code, name
    assert set(table.values()) == facts.AGENT_SPAWN_OUTCOME_EXITS


def test_the_draft_ticket_kind_defaults_the_launch_assumes() -> None:
    kind = facts.CLAUDE_SESSION_DRAFT_TICKET_KIND
    assert gate.AGENT_KIND == "draft-ticket"
    # implicit_done is on by default, so a headless launch turns it off (an implicit done is
    # refused) and an interactive one has nothing to turn off
    assert kind["implicit_done"] is True
    headless = session.build_argv(make_launch(), result_file=Path("/r/f.json"))
    interactive = session.build_argv(
        make_launch(mode="interactive", actor="human:me", cwd=None), result_file=Path("/r/f.json")
    )
    assert "--no-implicit-done" in headless and "--no-implicit-done" not in interactive
    assert "--implicit-done" not in headless + interactive
    # cwd is the caller's by default; only a headless launch names one
    assert kind["cwd"] == "caller"
    assert "--cwd" in headless and "--cwd" not in interactive
    # the kind is trusted (not third-party-reading) and inherits MCP servers, which the kind
    # check reports as the warning `mcp_inherited`
    assert kind["reads_third_party"] is False and kind["mcp"] == "inherit"
    assert kind["notes_context"] is True


def test_secret_env_is_never_unlocked_by_us() -> None:
    assert facts.CLAUDE_SESSION_SECRET_ENV_DEFAULT == []
    # `--env-allowlist-only` replaces the kind's `env.allow`, so no `secret_env` variable reaches
    # the session, not even one the kind's `env.allow` names; a per-call `--env-allow` is never sent
    argvs = _launch_argvs() + _resume_argvs()
    assert len(argvs) == 6
    for argv in argvs:
        assert "--env-allowlist-only" in argv, argv
        assert not any(a == "--env-allow" or a.startswith("--env-allow=") for a in argv), argv


def test_the_notes_context_command_gets_labels_and_repo_memoctl_accepts() -> None:
    assert facts.CLAUDE_SESSION_NOTES_CONTEXT_CMD == ["memoctl", "context"]
    argv = session.build_argv(make_launch(), result_file=Path("/r/f.json"))
    appended = [f"--repo={REPO}"] + [f"--label={label}" for label in _label_values(argv)]
    assert appended[0].removeprefix("--repo=") == REPO
    assert re.fullmatch(facts.MEMOCTL_REPO, REPO)
    for token in appended[1:]:
        key, _, value = token.removeprefix("--label=").partition("=")
        assert re.fullmatch(facts.MEMOCTL_LABEL_KEY, key)
        assert re.fullmatch(facts.MEMOCTL_LABEL_VALUE, value)
    assert "--repo" in argv  # a session with a repo is the one that gets notes
    without = session.build_argv(make_launch(repo=None), result_file=Path("/r/f.json"))
    assert "--repo" not in without
    assert all(not label.startswith("repo=") for label in _label_values(without))


# --- memoctl -----------------------------------------------------------------------------------


def test_memoctl_context_output_validates_against_the_pinned_schema() -> None:
    notes = {
        "text": "memoctl notes for host.example/group/project (1 of 1 shown)\n- a note\n",
        "note_ids": [1],
        "shown": 1,
        "eligible": 1,
        "omitted": 0,
    }
    support.validate("memoctl/cli/context.json", notes)
    none = {"text": "", "note_ids": [], "shown": 0, "eligible": 0, "omitted": 0}
    support.validate("memoctl/cli/context.json", none)
    with pytest.raises(Exception):  # noqa: B017 - any schema violation
        support.validate("memoctl/cli/context.json", {**notes, "text": ""})


def test_our_repo_grammar_fits_memoctls() -> None:
    alphabet = "a0-.:/A_"
    for n in range(1, 6):
        for chars in itertools.product(alphabet, repeat=n):
            s = "".join(chars)
            if re.fullmatch(grammars.REPO, s):
                assert re.fullmatch(facts.MEMOCTL_REPO, s), s
    for ok in (REPO, "host.example:8080/g/sub/p.git", "h/a"):
        assert re.fullmatch(grammars.REPO, ok) and re.fullmatch(facts.MEMOCTL_REPO, ok)


def test_our_repo_limit_is_memoctls_and_fits_the_agent_spawn_label_value() -> None:
    # memoctl refuses a repo id over 255 characters; agent-spawn caps the value of `repo=<id>`
    # at 256, so the memoctl limit is the tighter one and the one ticket-create enforces.
    assert grammars.REPO_MAX == drafts.REPO_MAX == facts.MEMOCTL_REPO_MAX == 255
    assert facts.MEMOCTL_REPO_MAX <= facts.AGENT_SPAWN_LABEL_VALUE_MAX == 256
    at_limit = "h/" + "a" * (facts.MEMOCTL_REPO_MAX - 2)
    for repo, accepted in ((at_limit, True), (at_limit + "a", False)):
        assert bool(re.fullmatch(facts.MEMOCTL_REPO, repo)) is True  # the pattern has no length
        assert (len(repo) <= facts.MEMOCTL_REPO_MAX) is accepted
        try:
            argv = session.build_argv(make_launch(repo=repo), result_file=Path("/r/f.json"))
        except ValueError:
            assert not accepted
        else:
            assert accepted
            (label,) = [v for v in _label_values(argv) if v.startswith("repo=")]
            assert len(label.partition("=")[2]) <= facts.AGENT_SPAWN_LABEL_VALUE_MAX


def test_ticket_create_never_runs_memoctl() -> None:
    for path in sorted(SRC.glob("*.py")):
        assert "memoctl" not in path.read_text(encoding="utf-8"), path.name


def test_the_profile_denies_the_memoctl_writes_because_draft_notes_are_shown() -> None:
    assert gate.AGENT_KIND in facts.MEMOCTL_DEFAULT_AUTHOR_KINDS
    profile = json.loads((ROOT / "plugin" / "permission-profile.json").read_text(encoding="utf-8"))
    deny = set(profile["permissions"]["deny"])
    assert {"Bash(memoctl add:*)", "Bash(memoctl delete:*)", "Bash(memoctl cron:*)"} <= deny


def test_our_env_names_fit_claude_sessions_env_grammar() -> None:
    for name in session.BASE_ENV_NAMES:
        assert re.fullmatch(facts.CLAUDE_SESSION_ENV_NAME, name), name
    assert _anchored(session._ENV_NAME).startswith("[A-Za-z_][A-Za-z0-9_]")
    for bad in ("LC_*", "1X", "A-B", "", "A B"):
        assert not re.fullmatch(session._ENV_NAME, bad)
        with pytest.raises(CliError):
            session.build_argv(make_launch(env_allowlist=(bad,)), result_file=Path("/r/f.json"))
