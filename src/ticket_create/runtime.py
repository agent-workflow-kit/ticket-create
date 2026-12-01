"""What a command handler receives and returns (see ``commands.py``)."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config, LoadedConfig

ACTOR_MAX = 64


@dataclass(frozen=True)
class Outcome:
    """A successful command: the result object for ``--json`` and the human text."""

    result: Mapping[str, Any]
    text: str = ""
    # JSON lines instead of one document (export): printed one per line, with and without --json.
    records: tuple[Mapping[str, Any], ...] | None = None
    # Warning text for stderr (hidden by --quiet).
    notice: str = ""
    # Work that comes after this result was printed (draft's review offer): ``main`` prints the
    # result, runs this, prints what it returns (``None``: nothing more) and exits with its code.
    # A handler's result file and exit code are those of ``result`` alone.
    follow_up: Callable[[], Outcome | None] | None = None


def normalize_actor_name(name: str) -> str:
    """``me.name`` as an actor name: disallowed characters become ``_``, cut to 64."""
    cleaned = re.sub(r"[^A-Za-z0-9._@-]", "_", name)[:ACTOR_MAX]
    return cleaned or "unknown"


@dataclass
class Context:
    """The parsed global flags, the environment and the loaded config of one call.

    ``config()`` resolves the effective config. The dispatcher resolves it without a
    repo; a command that has chosen its repo (the Prepare chain of ``draft``) calls
    ``config(repo)`` so ``repos.<id>`` overrides apply.
    """

    json: bool
    quiet: bool
    verbose: bool
    config_path: Path | None
    actor_arg: str | None
    decision_ids: tuple[str, ...]
    env: Mapping[str, str]
    human_present: Callable[[], bool]
    loaded: LoadedConfig | None = field(default=None, repr=False)
    # Run by ``main`` (last registered first) after the output and the result file are written, on
    # every exit. ``create`` registers the end of its signal deferral here.
    finalizers: list[Callable[[], None]] = field(default_factory=lambda: [], repr=False)

    def finalize(self) -> None:
        """Run and clear the finalizers; one that fails never stops the others."""
        while self.finalizers:
            fn = self.finalizers.pop()
            try:
                fn()
            except Exception:  # noqa: BLE001 - cleanup only
                pass

    def config(self, repo: str | None = None) -> Config:
        if self.loaded is None:
            raise RuntimeError("config is not loaded")
        return self.loaded.resolve(repo)

    @property
    def actor(self) -> str:
        """``--actor``, else ``human:<user>`` when a human is present, else ``auto:unknown``."""
        if self.actor_arg is not None:
            return self.actor_arg
        if self.human_present():
            return f"human:{normalize_actor_name(self.config().me_name)}"
        return "auto:unknown"
