"""Builders shared by the ``create`` plan-round tests (issue #35)."""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ticket_create import drafts
from ticket_create.drafts import (
    ArtifactRef,
    Attempt,
    Draft,
    get_draft,
    insert_draft,
    update_draft,
)
from ticket_create.state import open_store

from .support import FAKEBIN, Scenario, load_sample
from .test_ticketctl_client import envelope

D0 = "0123456789abcdef0123456789abcdef"
NOW = "2026-01-02T03:04:05.123456Z"
BODY = "Stored body"
SHA = "a" * 64


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def attempt(n: int = 1, outcome: str = "unknown", generation: int = 0, **kw: Any) -> Attempt:
    suffix = "" if generation == 0 else f":{generation}"
    base: dict[str, Any] = {
        "n": n,
        "generation": generation,
        "key": f"ticket-create:{D0}{suffix}",
        "site": "main",
        "project": "PROJ",
        "plan_sha256": SHA,
        "body_sha256": sha(BODY),
        "started_at": NOW,
        "outcome": outcome,
        "attempt_id": f"att{n:019d}ab"[:22],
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


# --- a state directory, a config and a scripted ticketctl ----------------------------------

KEY0 = f"ticket-create:{D0}"
PLAN_SCHEMA = "ticketctl/cli/plan.json"
ERR_SCHEMA = "ticketctl/cli/error.json"
BASE_PLAN = load_sample("ticketctl", "create-dry-run")
HASH1 = "1" * 64
HASH2 = "2" * 64


def plan_doc(
    *,
    description: str = "Stored body\n\nDrafted with AI assistance and posted via ticketctl.",
    sha256: str = HASH1,
    key: str = KEY0,
    steps: bool = True,
    match: str | None = None,
    warnings: tuple[str, ...] = (),
) -> dict[str, object]:
    doc = copy.deepcopy(BASE_PLAN)
    doc["dedupe_key"] = key
    doc["dedupe_match"] = match
    doc["plan_sha256"] = sha256
    doc["warnings"] = list(warnings)
    if not steps:
        doc["steps"] = []
    doc["changes"] = [
        {"from": None, "name": "title", "to": "T"},
        {"from": None, "name": "description", "to": description},
    ]
    return doc


class Env:
    """A private state directory, a config file and the scenario of the fake ticketctl.

    ``run`` calls ``cli.main`` in this process with an explicit environment (no terminal: a
    ``create`` that needs the human runs in a child on a pseudo-terminal, see ``argv`` and ``env``).
    """

    def __init__(
        self,
        tmp_path: Path,
        *,
        editor: str | None = None,
        duplicates: bool = False,
        extra_config: dict[str, object] | None = None,
    ) -> None:
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.scenario = Scenario(tmp_path)
        self.state_home = self.home / ".local" / "state"
        self.config_path = tmp_path / "config.yaml"
        config: dict[str, object] = {
            "me": {"name": "tester"},
            "credential_env": ["TC_FAKE_SCENARIO", "TC_FAKE_PYTHON"],
            "duplicates": {"enabled": duplicates, "limit": 5},
        }
        if editor is not None:
            config["editor"] = editor
        config.update(extra_config or {})
        self.config_path.write_text(json.dumps(config))
        self.env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_DATA_HOME": str(self.home / ".local" / "share"),
            "XDG_STATE_HOME": str(self.state_home),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "PATH": str(FAKEBIN),
            "TERM": "xterm-256color",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TC_FAKE_SCENARIO": str(self.scenario.path),
            "TC_FAKE_PYTHON": sys.executable,
        }

    # the stored draft
    def seed(self, status: str = "ready", **changes: object) -> Draft:
        """Insert draft ``D0`` with a title, a body and a type, then apply ``changes``."""
        with open_store(self.env) as store:
            insert_draft(
                store.conn,
                draft_id=D0,
                origin="interactive",
                site="main",
                project="PROJ",
                run_token=None,
                now=NOW,
            )
            base: dict[str, object] = {
                "status": status,
                "type": "Task",
                "title": "Stored title",
                "body_md": BODY,
                "artifact": ArtifactRef("d" * 64, 11),
            }
            update_draft(store.conn, D0, {**base, **changes})
            got = get_draft(store.conn, D0)
        assert got is not None
        return got

    def row(self) -> Draft:
        with open_store(self.env) as store:
            got = get_draft(store.conn, D0)
        assert got is not None
        return got

    # the scripted ticketctl
    def plan(self, doc: dict[str, object] | None = None, *, times: int | None = 1) -> None:
        self.scenario.add(
            "ticketctl",
            match=["create", "--dry-run"],
            stdout_json=plan_doc() if doc is None else doc,
            schema=PLAN_SCHEMA,
            times=times,
        )

    def write_ok(self, *, times: int | None = 1) -> None:
        """The answer of ``create --yes``: a created ticket (``DEMO-4``)."""
        self.scenario.add(
            "ticketctl",
            match=["create", "--yes"],
            stdout_json=load_sample("ticketctl", "create-ok"),
            schema="ticketctl/cli/create.json",
            times=times,
        )

    def fail(
        self,
        exit: int,
        code: str,
        *,
        reason: str | None = None,
        details: dict[str, object] | None = None,
        message: str = "provider text",
        times: int | None = 1,
    ) -> None:
        self.scenario.add(
            "ticketctl",
            match=["create", "--dry-run"],
            stdout_json=envelope(code, reason=reason, details=details, message=message),
            schema=ERR_SCHEMA,
            exit=exit,
            times=times,
        )

    def calls(self) -> list[list[str]]:
        return [c["argv"] for c in self.scenario.calls("ticketctl")]

    def plan_calls(self) -> list[list[str]]:
        return [a for a in self.calls() if a[:2] == ["create", "--dry-run"]]

    # running
    def argv(self, *args: str, draft: str = D0[:12]) -> list[str]:
        return ["--config", str(self.config_path), "create", draft, *args]

    def run(self, *args: str, human: bool = False, draft: str = D0[:12]) -> tuple[int, str, str]:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        from ticket_create.cli import main

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(self.argv(*args, draft=draft), env=self.env, human_present=lambda: human)
        return code, out.getvalue(), err.getvalue()


Runner = Callable[..., tuple[int, str, str]]
