"""Only ``gateway.py`` may start a process (CLAUDE.md rule; design D-14).

An AST scan of ``src/`` so a violation cannot hide in a string or comment. It
flags importing the modules that start processes and calling the ``os`` and
builtin functions that do, however they are imported or aliased.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent / "src" / "ticket_create"
ALLOWED = {SRC / "gateway.py"}

# Modules whose import is itself a violation outside the gateway.
FORBIDDEN_MODULES = {"subprocess", "pty", "multiprocessing", "asyncio.subprocess", "pexpect"}
# (module, name) callables that start or replace a process; a bare ``name`` is also checked
# when imported with ``from module import name``.
FORBIDDEN_OS_CALLS = {
    "system", "popen", "fork", "forkpty", "posix_spawn", "posix_spawnp", "startfile",
    "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
    "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
}  # fmt: skip
FORBIDDEN_ASYNCIO_CALLS = {"create_subprocess_exec", "create_subprocess_shell"}


def violations(source: str) -> list[str]:
    """Process-starting constructs in ``source``, as short descriptions."""
    found: list[str] = []
    tree = ast.parse(source)
    os_aliases: set[str] = set()
    asyncio_aliases: set[str] = set()
    bare: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                if a.name in FORBIDDEN_MODULES or top in FORBIDDEN_MODULES:
                    found.append(f"import {a.name} (line {node.lineno})")
                if a.name == "os":
                    os_aliases.add(a.asname or "os")
                if a.name == "asyncio":
                    asyncio_aliases.add(a.asname or "asyncio")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod in FORBIDDEN_MODULES or mod.split(".")[0] in FORBIDDEN_MODULES:
                found.append(f"from {mod} import ... (line {node.lineno})")
            for a in node.names:
                if mod == "os" and a.name in FORBIDDEN_OS_CALLS:
                    bare.add(a.asname or a.name)
                    found.append(f"from os import {a.name} (line {node.lineno})")
                if mod == "asyncio" and a.name in (FORBIDDEN_ASYNCIO_CALLS | {"subprocess"}):
                    found.append(f"from asyncio import {a.name} (line {node.lineno})")
                if mod == "" and a.name in FORBIDDEN_MODULES:
                    found.append(f"from . import {a.name} (line {node.lineno})")
        elif isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                if f.value.id in os_aliases | {"os"} and f.attr in FORBIDDEN_OS_CALLS:
                    found.append(f"os.{f.attr}() (line {node.lineno})")
                if (
                    f.value.id in asyncio_aliases | {"asyncio"}
                    and f.attr in FORBIDDEN_ASYNCIO_CALLS
                ):
                    found.append(f"asyncio.{f.attr}() (line {node.lineno})")
            if isinstance(f, ast.Name) and f.id in bare:
                found.append(f"{f.id}() (line {node.lineno})")
            # __import__("subprocess") and importlib.import_module("subprocess")
            name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")
            if name in {"__import__", "import_module"} and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    if arg.value.split(".")[0] in FORBIDDEN_MODULES:
                        found.append(f"{name}({arg.value!r}) (line {node.lineno})")
                elif name == "__import__" or name == "import_module":
                    found.append(f"{name}() with a computed name (line {node.lineno})")
    return found


def test_no_module_other_than_the_gateway_starts_a_process() -> None:
    files = sorted(SRC.rglob("*.py"))
    assert files, "scan found no source files"
    bad = {
        str(p.relative_to(SRC)): v
        for p in files
        if p not in ALLOWED and (v := violations(p.read_text()))
    }
    assert bad == {}


def test_the_gateway_is_the_one_module_that_does() -> None:
    assert any("subprocess" in v for v in violations((SRC / "gateway.py").read_text()))


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess",
        "import subprocess as sp",
        "from subprocess import run",
        "import os\nos.system('x')",
        "import os as o\no.execv('/bin/sh', [])",
        "from os import popen",
        "import os\nos.posix_spawn('/bin/sh', [], {})",
        "import pty",
        "import multiprocessing",
        "import asyncio\nasyncio.create_subprocess_exec('x')",
        "__import__('subprocess')",
        "import importlib\nimportlib.import_module('subprocess')",
        "import importlib\nimportlib.import_module(name)",
        "from . import subprocess",
    ],
)
def test_detector_flags_each_way_of_starting_a_process(source: str) -> None:
    assert violations(source), source


@pytest.mark.parametrize(
    "source",
    [
        "x = 'subprocess'\n# import subprocess",
        "import os\nos.getcwd()",
        "import json\njson.loads('{}')",
        "from ticket_create import gateway\ngateway.run(['x'])",
    ],
)
def test_detector_ignores_harmless_code(source: str) -> None:
    assert violations(source) == []
