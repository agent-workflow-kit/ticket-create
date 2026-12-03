"""Shared fixtures of the ``list``, ``show``, ``discard`` and ``prune`` tests.

``World`` holds the state store of the test's own state directory (the autouse fixture of
conftest points ``XDG_STATE_HOME`` into ``tmp_path``) and the fake agent-spawn. The commands run
through ``cli.main`` with a fake spawn (``manage.make_spawn``) and a scripted prompt
(``manage.ask``); nothing here reaches the real ``PATH`` or terminal.
"""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from tests import golden
from tests.support import Scenario, load_sample
from tests.test_transitions import build
from ticket_create import gate, lease, manage
from ticket_create.cli import main
from ticket_create.state import Store, open_store

AGENT = "ag-abcdefgh"
CSESSION = "cs-abcdefgh"


def did(n: int) -> str:
    """A draft id whose first six characters differ from every other ``did``."""
    return f"{n:02x}" * 16


def mkagent(
    status: str = "parked", *, draft: str, agent_id: str = AGENT, kind: str | None = "draft-ticket"
) -> dict[str, Any]:
    agent = copy.deepcopy(load_sample("agent-spawn", "launch-done")["agent"])
    agent.update(
        agent_id=agent_id,
        status=status,
        kind=kind,
        labels=["owner=ticket-create", f"draft={draft}"],
        csession_id=CSESSION,
    )
    if status == "torn_down":
        agent["torn_down_at"] = "2026-11-03T10:00:00Z"
    return agent


@dataclass
class World:
    store: Store
    other: Store
    sc: Scenario
    spawn: gate.AgentSpawn
    answers: list[bool] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    held: list[lease.Lease] = field(default_factory=list)

    @property
    def env(self) -> dict[str, str]:
        return dict(os.environ)

    def draft(
        self,
        n: int,
        status: str = "ready",
        *,
        agent_id: str | None = None,
        updated: str | None = None,
        created: str | None = None,
        title: str | None = None,
        origin: str = "interactive",
    ) -> str:
        draft_id = did(n)
        build(self.store, status, draft_id, origin=origin)
        sets: list[str] = []
        args: list[object] = []
        for column, value in (
            ("agent_id", agent_id),
            ("updated_at", updated),
            ("created_at", created),
            ("title", title),
        ):
            if value is not None:
                sets.append(f"{column} = ?")
                args.append(value)
        if sets:
            self.store.conn.execute(
                f"UPDATE drafts SET {', '.join(sets)} WHERE draft_id = ?",  # noqa: S608
                (*args, draft_id),
            )
        return draft_id

    def hold(self, draft_id: str) -> lease.Lease:
        got = lease.acquire(self.other, draft_id, opener=lambda: open_store(self.env))
        self.held.append(got)
        return got

    def show_agent(
        self, status: str, draft_id: str, *, agent_id: str = AGENT, times: int | None = None
    ) -> None:
        doc = {
            "agent": mkagent(status, draft=draft_id, agent_id=agent_id),
            "runs": [],
            "session": None,
            "supervisor": None,
            "third_party_run": None,
            "repo_config_changed": None,
            "warnings": [],
        }
        self.sc.add(
            "agent-spawn",
            match=["show", agent_id],
            stdout_json=doc,
            schema="agent-spawn/cli/show.json",
            times=times,
        )

    def teardown(self, *, gone: bool = False, agent_id: str = AGENT) -> None:
        """``agent-spawn teardown``: the pinned success object (exit 0), or, with ``gone``, the
        pinned ``not_found`` envelope (exit 10, an agent that no longer exists)."""
        if gone:
            self.sc.add(
                "agent-spawn",
                match=["teardown", agent_id],
                exit=10,
                stdout_json=load_sample("agent-spawn", "error-not-found"),
                schema="agent-spawn/cli/error.json",
            )
            return
        self.sc.add(
            "agent-spawn",
            match=["teardown", agent_id],
            stdout_json=load_sample("agent-spawn", "teardown-ok"),
            schema="agent-spawn/cli/teardown.json",
        )

    def listing(self, agents: list[dict[str, Any]]) -> None:
        self.sc.add(
            "agent-spawn",
            match=["list"],
            stdout_json={"agents": agents},
            schema="agent-spawn/cli/list.json",
            times=None,
        )

    def spawn_calls(self) -> list[list[str]]:
        return [c["argv"] for c in self.sc.calls("agent-spawn")]

    def ids(self) -> list[str]:
        return [r[0] for r in self.store.conn.execute("SELECT draft_id FROM drafts ORDER BY 1")]

    def run(
        self, *argv: str, human: bool = False, schema: str | None = None
    ) -> tuple[int, Any, str]:
        """Run the CLI: ``(exit, parsed json or stdout text, stderr)``; ``--json`` is added when
        a schema is given and the document is checked against it."""
        import io
        from contextlib import redirect_stderr, redirect_stdout

        args = list(argv)
        if schema is not None:
            args.append("--json")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(args, human_present=lambda: human)
        text = out.getvalue()
        if schema is None:
            return code, text, err.getvalue()
        doc = json.loads(text)
        if set(doc) != {"error"}:  # a bare envelope has its own schema
            golden.validator(schema).validate(doc)
        return code, doc, err.getvalue()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    (tmp_path / "fake").mkdir()
    env = dict(os.environ)
    store, other = open_store(env), open_store(env)
    sc = Scenario(tmp_path / "fake")
    spawn = gate.AgentSpawn(env=sc.env(), program=sc.program("agent-spawn"), timeout=20.0)
    w = World(store, other, sc, spawn)

    def fake_ask(question: str) -> bool:
        w.questions.append(question)
        return w.answers.pop(0) if w.answers else False

    monkeypatch.setattr(manage, "make_spawn", lambda ctx: spawn)
    monkeypatch.setattr(manage, "ask", fake_ask)
    yield w
    for got in w.held:
        try:
            got.release(other.conn)
        except Exception:  # noqa: S110
            pass
    store.close()
    other.close()


Run = Callable[..., tuple[int, Any, str]]


# The golden files of the four commands: ``cli/<command>/<case>.json`` (the drift test of
# ``test_golden_cases`` reads this table, ``test_manage_goldens`` renders the cases).
GOLDEN_CASES: dict[str, tuple[str, ...]] = {
    "list": ("empty", "rows"),
    "show": ("ready", "with-body", "failed"),
    "discard": ("discarded", "refused", "teardown-failed"),
    "prune": ("deleted", "dry-run", "skipped"),
    "browse": ("create", "continue", "back"),
}
