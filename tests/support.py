"""Test support: pinned-schema validation and the scenario writer for the fake siblings.

``Scenario`` builds the file that ``tests/fakebin/_fake.py`` reads. Every
``stdout_json`` payload must name the pinned schema it conforms to and is
validated against it when added, so a fake can never print output the real
sibling's schema would reject. ``validate_scenario_file`` re-checks a written
file (used by the regression test and by any hand-written scenario file).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

TESTS = Path(__file__).parent
FAKEBIN = TESTS / "fakebin"
SCHEMAS = TESTS / "schemas"
SAMPLES = TESTS / "samples"
TOOLS = ("ticketctl", "agent-spawn")  # the siblings with a fake binary
# every sibling with a pinned copy of its published schemas (see tests/schemas/PINS.json)
PINNED_SIBLINGS = ("ticketctl", "agent-spawn", "claude-session", "memoctl")


def pins() -> dict[str, str]:
    """The sibling versions the copies under ``tests/schemas/`` are pinned to."""
    return json.loads((SCHEMAS / "PINS.json").read_text())


def _registry() -> Registry:
    reg: Registry = Registry()
    for path in sorted(SCHEMAS.rglob("*.json")):
        if path.name == "PINS.json":
            continue
        doc = json.loads(path.read_text())
        reg = reg.with_resource(doc["$id"], Resource.from_contents(doc))
    return reg


_REGISTRY: Registry | None = None


def registry() -> Registry:
    """The registry of every pinned schema, keyed by ``$id``."""
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = _registry()
    return _REGISTRY


def load_schema(schema_ref: str) -> Any:
    """A pinned schema document, named by its ``$id``."""
    return json.loads((SCHEMAS / schema_ref).read_text())


def validator(schema_ref: str) -> Draft202012Validator:
    """Validator for a pinned schema, named by its ``$id`` such as ``ticketctl/cli/plan.json``."""
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = _registry()
    doc = _REGISTRY.get_or_retrieve(schema_ref).value.contents
    return Draft202012Validator(doc, registry=_REGISTRY)


def validate(schema_ref: str, instance: object) -> None:
    """Raise ``jsonschema.ValidationError`` when ``instance`` does not match the pinned schema."""
    validator(schema_ref).validate(instance)


def load_sample(tool: str, name: str) -> Any:
    """A recorded sibling output (a golden file of the pinned version)."""
    return json.loads((SAMPLES / tool / f"{name}.json").read_text())


class ScenarioError(ValueError):
    """A scenario entry is malformed or its output does not match its schema."""


SIGNALS = ("SIGINT", "SIGTERM")

# agent-spawn's documented exit codes by kind of output (its interface, "Output by exit code"):
# the result object for 0, 11 to 18 and 22; the error envelope for the other failures.
_AGENT_SPAWN_RESULT_EXITS = frozenset({0, 11, 12, 13, 14, 15, 16, 17, 18, 22})
_AGENT_SPAWN_ENVELOPE_EXITS = frozenset({1, 2, 10, 11, 12, 13, 20, 21})


def _check_exit_matches_schema(schema: str, code: int) -> None:
    """Reject a pairing of exit code and schema that the sibling's interface contradicts.

    Only clear contradictions are rejected: a success schema with a failure exit, an
    error envelope with a success exit, and the exits that print no envelope.
    """
    tool, _, rest = schema.partition("/")
    name = rest.removeprefix("cli/")
    where = f"exit {code} with schema {schema}"
    if tool == "ticketctl":
        if name == "error.json":
            if code in (0, 130):  # 130 prints one stderr line and no envelope
                raise ScenarioError(
                    f"{where}: ticketctl prints an error envelope only for failures"
                )
        elif code != 0:
            raise ScenarioError(f"{where}: ticketctl prints a success schema only for exit 0")
    elif tool == "agent-spawn":
        if name == "error.json":
            if code not in _AGENT_SPAWN_ENVELOPE_EXITS:
                raise ScenarioError(
                    f"{where}: agent-spawn prints an error envelope only for exits "
                    "1, 2, 10, 11, 12, 13, 20, 21"
                )
        elif name in ("launch.json", "resume.json"):
            if code not in _AGENT_SPAWN_RESULT_EXITS:
                raise ScenarioError(
                    f"{where}: the result object is printed only for exits 0, 11-18, 22"
                )
        elif name == "launch-dry-run.json":
            if code not in (0, 20):
                raise ScenarioError(f"{where}: a dry-run plan is printed only for exits 0 and 20")
        elif code != 0:
            raise ScenarioError(f"{where}: this schema is printed only for exit 0")


def check_entry(entry: Mapping[str, Any]) -> None:
    """Validate one scenario entry; raises ``ScenarioError`` or ``ValidationError``."""
    known = {
        "match", "forbid", "times", "exit", "stdout", "stdout_json", "stderr", "delay", "schema",
        "signal",
    }  # fmt: skip
    extra = set(entry) - known
    if extra:
        raise ScenarioError(f"unknown scenario keys: {sorted(extra)}")
    for key in ("match", "forbid"):
        value = entry.get(key, [])
        if not isinstance(value, list) or not all(isinstance(t, str) for t in value):  # pyright: ignore[reportUnknownVariableType]
            raise ScenarioError(f"{key} must be a list of strings")
    if "signal" in entry and entry["signal"] not in SIGNALS:
        raise ScenarioError(f"signal must be one of {SIGNALS}")
    if "stdout_json" in entry:
        if "stdout" in entry:
            raise ScenarioError("give stdout or stdout_json, not both")
        schema = entry.get("schema")
        if not schema:
            raise ScenarioError("stdout_json needs the pinned schema it conforms to")
        _check_exit_matches_schema(schema, int(entry.get("exit", 0)))
        validate(schema, entry["stdout_json"])
    elif "schema" in entry:
        raise ScenarioError("schema is only meaningful with stdout_json")


def validate_scenario_file(path: Path) -> None:
    """Check every entry of a scenario file against the pinned schemas."""
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ScenarioError("scenario file must be an object")
    for tool, entries in data.items():  # pyright: ignore[reportUnknownVariableType]
        if tool not in TOOLS:
            raise ScenarioError(f"unknown tool {tool!r}")
        for entry in entries:
            check_entry(entry)


class Scenario:
    """Scripts the calls the fake ``ticketctl`` and ``agent-spawn`` will answer.

    ``match`` is an ordered prefix of the call's positional tokens (the subcommand
    words, which must come first; a flag that takes a value must come after them,
    or the call fails loudly with exit 99) plus flags by presence; ``forbid`` lists tokens
    that must be absent. A fake never inherits the caller's environment: use
    :meth:`env` and pass it to ``gateway.run``.

    >>> sc = Scenario(tmp_path)
    >>> sc.add("ticketctl", match=["create", "--dry-run"], forbid=["--yes"], stdout_json=plan,
    ...        schema="ticketctl/cli/plan.json")
    >>> result = gateway.run([sc.program("ticketctl"), "create", "--dry-run"], env=sc.env())
    >>> sc.calls("ticketctl")[0]["argv"]
    ['create', '--dry-run']
    """

    def __init__(self, directory: Path) -> None:
        self.path = directory / "scenario.json"
        self._entries: dict[str, list[dict[str, Any]]] = {t: [] for t in TOOLS}
        self.write()

    def add(
        self,
        tool: str,
        *,
        match: Sequence[str] = (),
        forbid: Sequence[str] = (),
        exit: int = 0,
        stdout: str | None = None,
        stdout_json: object = None,
        schema: str | None = None,
        stderr: str = "",
        delay: float = 0.0,
        signal: str | None = None,
        times: int | None = 1,
        first: bool = False,
    ) -> Scenario:
        """Script one call. ``times=None`` answers every matching call.

        ``first=True`` puts the entry ahead of those already scripted, so it is the first one a
        matching call finds (entries otherwise answer in the order they were added).

        ``signal`` (``SIGINT`` or ``SIGTERM``) makes the fake interrupt itself after
        the delay instead of printing: it models an interrupted run.
        """
        entry: dict[str, Any] = {
            "match": match if isinstance(match, str) else list(match),
            "forbid": forbid if isinstance(forbid, str) else list(forbid),
            "times": times,
            "exit": exit,
        }
        if signal is not None:
            entry["signal"] = signal
        if stdout is not None:
            entry["stdout"] = stdout
        if stdout_json is not None:
            entry["stdout_json"] = stdout_json
        if schema is not None:
            entry["schema"] = schema
        if stderr:
            entry["stderr"] = stderr
        if delay:
            entry["delay"] = delay
        if tool not in self._entries:
            raise ScenarioError(f"unknown tool {tool!r}")
        check_entry(entry)
        if first:
            self._entries[tool].insert(0, entry)
        else:
            self._entries[tool].append(entry)
        self.write()
        return self

    def write(self) -> None:
        self.path.write_text(json.dumps(self._entries, indent=2))

    def program(self, tool: str) -> str:
        """Absolute path of the fake binary for ``tool``."""
        return str(FAKEBIN / tool)

    def env(self) -> dict[str, str]:
        """An explicit, minimal environment for a call to a fake (no inheritance)."""
        return {
            "TC_FAKE_SCENARIO": str(self.path),
            "TC_FAKE_PYTHON": sys.executable,
            "PATH": "",
        }

    def calls(self, tool: str | None = None) -> list[dict[str, Any]]:
        """Every call the fakes received, in order (tool, argv, stdin, entry, pid).

        ``pid`` is the fake's own process id, so a test can end exactly that process."""
        log = Path(str(self.path) + ".calls.jsonl")
        if not log.exists():
            return []
        recs = [json.loads(line) for line in log.read_text().splitlines()]
        return [r for r in recs if tool is None or r["tool"] == tool]
