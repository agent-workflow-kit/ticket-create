"""Only ``gateway.py`` may start a process (CLAUDE.md rule; design D-14).

An AST scan of every Python file under ``src/``, ``tests/`` and ``plugin/``, so a
violation cannot hide in a string or comment. The rule is deny by default: outside
the allow-list below, importing a module that can start a process, naming a
function that can start or signal one, or reaching for a dynamic-import or
dynamic-attribute escape hatch (``eval``, ``exec``, ``getattr``, ``__import__``,
``import_module``, ``resolve_name``) is a violation unless the call passes a
literal string that names nothing banned. Names that only start or signal a process
(``Popen``, ``execv``, ``subprocess_exec`` and so on) are banned wherever they appear.
Names that are also common in harmless code (``system``, ``kill``, ``fork``, ``popen``,
``modules``, ``compile``, ``__dict__``) are banned where they are reached through a module:
the scan follows imports, ``import ... as``, ``from ... import``, plain aliases
(``x = os; x.system(...)``) and ``import_module('literal')`` to the real module, so
``re.compile``, ``args.system`` and a variable named ``kill`` are fine while
``os.system`` and its aliases are not. A dangerous module
(``os``, ``sys``, ``builtins``, ``asyncio``, ``importlib``) passed around as a value is a
violation, because the scan cannot follow it. The builtins ``compile``, ``vars``,
``globals`` and ``locals`` are banned as bare names. Namespace reflection (``attrgetter``)
and source loading (``importlib.util`` and ``importlib.machinery``, ``find_spec``,
``module_from_spec``, ``exec_module``, ``load_module``, ``spec_from_file_location``)
are banned names too.

This is a deny-by-default scan, not a proof. A weak name on an object whose origin the
scan cannot tell (a parameter, the result of an arbitrary call) is let through, and it
cannot see a name built at run time by a route that is not listed, so it raises the cost
of an accidental or lazy bypass; code review covers the rest.

The allow-list is ``gateway.py``, this file (its snippets are strings, and it is
the detector) and ``tests/test_gateway.py`` (which must signal the exact process
ids its own children record).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SCAN_DIRS = [ROOT / "src", ROOT / "tests", ROOT / "plugin"]
GATEWAY = ROOT / "src" / "ticket_create" / "gateway.py"
ALLOWED = {
    GATEWAY,
    ROOT / "tests" / "test_no_subprocess_outside_gateway.py",
    ROOT / "tests" / "test_gateway.py",
}

# A module (or dotted module prefix) whose import is itself a violation.
BANNED_MODULES = {
    "subprocess", "_posixsubprocess", "posix", "ctypes", "_ctypes", "cffi", "pty",
    "multiprocessing", "concurrent.futures", "runpy", "webbrowser", "socketserver",
    "pexpect", "asyncio.subprocess", "importlib.util", "importlib.machinery", "operator",
}  # fmt: skip

# Names that start, replace or signal a process, or reach one by reflection. A STRONG
# name is specific enough to be banned wherever it appears: as an attribute of anything,
# a bare name or an imported name. A WEAK name also occurs in harmless code (``re.compile``,
# ``args.system``, ``x.modules``, a variable ``kill``), so it is banned only where it is
# provably a reference into a module (see ``_Scope``), plus the four builtins below.
STRONG_NAMES = {
    "forkpty", "posix_spawn", "posix_spawnp",
    "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
    "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
    "Popen", "ProcessPoolExecutor", "CDLL", "PyDLL", "cdll", "pydll",
    "create_subprocess_exec", "create_subprocess_shell", "subprocess_exec", "subprocess_shell",
    "subprocess", "attrgetter",
    "load_module", "exec_module", "module_from_spec", "find_spec", "spec_from_file_location",
}  # fmt: skip
WEAK_NAMES = {
    "system", "popen", "fork", "startfile", "kill", "killpg", "modules",
    "__dict__", "__getattribute__", "vars", "globals", "locals", "compile",
}  # fmt: skip
BANNED_NAMES = STRONG_NAMES | WEAK_NAMES
# Weak names that are builtins: banned as a bare name too (``compile(...)``, ``vars(x)``).
BUILTIN_WEAK = {"vars", "globals", "locals", "compile"}
# (module, name) pairs that are harmless although the name is weak.
HARMLESS_PAIRS = {("re", "compile"), ("regex", "compile")}
# Modules that own process-starting, signalling or code-loading names. A reference to one
# of these that is not the base of an attribute access (``use(os)``, ``[os]``, ``return os``)
# lets the module travel where this scan cannot follow, so it is a violation. A plain alias
# (``x = os``) is followed instead.
# Calls that replace one attribute of their first argument; allowed for a literal harmless name.
PATCHERS = {"setattr", "object"}  # monkeypatch.setattr, unittest.mock.patch.object
DANGEROUS_MODULES = {"os", "posix", "nt", "sys", "builtins", "asyncio", "importlib", "pkgutil"}

# Escape hatches: allowed only as a call with a literal string argument that names
# nothing banned. The value says which argument is the literal.
DYNAMIC = {
    "eval": 0,
    "exec": 0,
    "getattr": 1,
    "__import__": 0,
    "import_module": 0,
    "resolve_name": 0,
}
DYNAMIC_KEYWORD = {"eval": "source", "exec": "source", "getattr": "name", "__import__": "name",
                   "import_module": "name", "resolve_name": "name"}  # fmt: skip
ALWAYS_BANNED_REFERENCES = {"__builtins__"}


def _banned_word(text: str) -> bool:
    """True when a literal names a banned module, module prefix, name or escape hatch."""
    words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text))
    single = {m for m in BANNED_MODULES if "." not in m}
    if words & (BANNED_NAMES | set(DYNAMIC) | single | ALWAYS_BANNED_REFERENCES):
        return True
    squeezed = re.sub(r"\s+", "", text)
    return any(m in squeezed for m in BANNED_MODULES if "." in m)


def _module_banned(name: str) -> bool:
    return any(name == m or name.startswith(m + ".") for m in BANNED_MODULES)


def _literal_arg(call: ast.Call, func_name: str) -> str | None:
    """The literal string argument that names the target of a dynamic call, if there is one."""
    index = DYNAMIC[func_name]
    node: ast.expr | None = None
    if len(call.args) > index:
        node = call.args[index]
    else:
        for kw in call.keywords:
            if kw.arg == DYNAMIC_KEYWORD[func_name]:
                node = kw.value
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _ref_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


_ALIAS_ROUNDS = 8


class _Scope:
    """Which names in one file are bound to a module, found by following imports and aliases.

    The map is by name for the whole file, not per scope: a name bound to a module anywhere
    is treated as that module everywhere (more violations, never fewer). Bindings come from
    ``import a.b``, ``import a.b as x``, ``from a import b [as x]`` (``b`` may be a module),
    plain aliases (``x = os``, ``x: T = os``), and ``import_module('lit')`` / ``__import__('lit')``
    with a literal name. A name that is only ever a parameter, a loop variable or the result of
    some other call is opaque: a weak name on it (``args.system``) is not a violation.
    """

    def __init__(self, nodes: list[ast.AST]) -> None:
        self.modules: dict[str, set[str]] = {}
        self.from_imports: dict[str, tuple[str, str]] = {}
        assigns: list[tuple[list[ast.expr], ast.expr]] = []
        for node in nodes:
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.asname:
                        self.modules.setdefault(a.asname, set()).add(a.name)
                    else:
                        top = a.name.split(".")[0]
                        self.modules.setdefault(top, set()).add(top)
            elif isinstance(node, ast.ImportFrom):
                mod = ("." * node.level) + (node.module or "")
                for a in node.names:
                    if a.name != "*":
                        bound = a.asname or a.name
                        self.modules.setdefault(bound, set()).add(f"{mod}.{a.name}")
                        self.from_imports[bound] = (mod, a.name)
            elif isinstance(node, ast.Assign):
                assigns.append((node.targets, node.value))
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                assigns.append(([node.target], node.value))
        for _ in range(_ALIAS_ROUNDS):  # follow chains of aliases (bounded: ``x = x.y`` grows)
            changed = False
            for targets, value in assigns:
                resolved = self.resolve(value)
                for t in targets:
                    if isinstance(t, ast.Name) and not resolved <= self.modules.get(t.id, set()):
                        self.modules.setdefault(t.id, set()).update(resolved)
                        changed = True
            if not changed:
                break

    def resolve(self, node: ast.AST) -> set[str]:
        """The dotted modules (or module members) ``node`` may refer to; empty when opaque."""
        if isinstance(node, ast.Name):
            return self.modules.get(node.id, set())
        if isinstance(node, ast.Attribute):
            return {f"{base}.{node.attr}" for base in self.resolve(node.value)}
        if isinstance(node, ast.Call) and _ref_name(node.func) in {"import_module", "__import__"}:
            literal = _literal_arg(node, _ref_name(node.func) or "")
            if literal is not None and not _banned_word(literal):
                return {literal}
        return set()

    def harmless_import(self, name: str) -> bool:
        origin = self.from_imports.get(name)
        return origin is not None and origin in HARMLESS_PAIRS


def violations(source: str) -> list[str]:
    """Process-starting or process-hiding constructs in ``source``, as short descriptions."""
    found: list[str] = []
    tree = ast.parse(source)
    nodes: list[ast.AST] = []  # one walk gives the nodes and each node's parent
    parents: dict[int, ast.AST] = {}
    todo: list[ast.AST] = [tree]
    while todo:
        node = todo.pop()
        nodes.append(node)
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
            todo.append(child)
    scope = _Scope(nodes)
    harmless_calls: set[int] = set()  # id() of the func node of an allowed literal call
    for node in nodes:
        if isinstance(node, ast.Call):
            name = _ref_name(node.func)
            if name in DYNAMIC:
                literal = _literal_arg(node, name)
                if literal is not None and not _banned_word(literal):
                    harmless_calls.add(id(node.func))

    def escapes(node: ast.Name) -> bool:
        """A dangerous module used as a value rather than as the base of an attribute."""
        if not scope.modules.get(node.id, set()) & DANGEROUS_MODULES:
            return False
        parent = parents.get(id(node))
        if isinstance(parent, ast.Attribute) and parent.value is node:
            return False
        if (
            isinstance(parent, ast.Call)
            and _ref_name(parent.func) in PATCHERS
            and parent.args[:1] == [node]
            and len(parent.args) > 1
            and isinstance(parent.args[1], ast.Constant)
            and isinstance(parent.args[1].value, str)
            and not _banned_word(parent.args[1].value)
        ):
            return False  # ``monkeypatch.setattr(os, "read", spy)`` swaps one harmless name
        if isinstance(parent, ast.Assign | ast.AnnAssign) and parent.value is node:
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            return not all(isinstance(t, ast.Name) for t in targets)  # a plain alias is followed
        return True

    for node in nodes:
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Import):
            for a in node.names:
                if _module_banned(a.name):
                    found.append(f"import {a.name} (line {line})")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if _module_banned(mod):
                found.append(f"from {mod} import ... (line {line})")
            for a in node.names:
                if a.name == "*":
                    found.append(f"from {mod} import * (line {line})")
                    continue
                if _module_banned(f"{mod}.{a.name}" if mod else a.name):
                    found.append(f"from {mod or '.'} import {a.name} (line {line})")
                elif (mod, a.name) in HARMLESS_PAIRS:
                    continue
                elif a.name in BANNED_NAMES or a.name in DYNAMIC:
                    found.append(f"from {mod or '.'} import {a.name} (line {line})")
        elif isinstance(node, ast.Attribute):
            if node.attr in STRONG_NAMES or node.attr in ALWAYS_BANNED_REFERENCES:
                found.append(f".{node.attr} (line {line})")
            elif node.attr in WEAK_NAMES:
                for base in sorted(scope.resolve(node.value)):
                    if (base, node.attr) not in HARMLESS_PAIRS:
                        found.append(f"{base}.{node.attr} (line {line})")
            elif node.attr in DYNAMIC and id(node) not in harmless_calls:
                found.append(f".{node.attr} without a harmless literal (line {line})")
        elif isinstance(node, ast.Name):
            if node.id in STRONG_NAMES or node.id in ALWAYS_BANNED_REFERENCES:
                found.append(f"{node.id} (line {line})")
            elif node.id in BUILTIN_WEAK:
                if isinstance(node.ctx, ast.Load) and not scope.harmless_import(node.id):
                    found.append(f"{node.id} (line {line})")
            elif node.id in DYNAMIC and id(node) not in harmless_calls:
                found.append(f"{node.id} without a harmless literal (line {line})")
            if isinstance(node.ctx, ast.Load) and escapes(node):
                found.append(f"{node.id} used as a value (line {line})")
    return found


def scanned_files() -> list[Path]:
    return [
        p
        for d in SCAN_DIRS
        if d.is_dir()
        for p in sorted(d.rglob("*.py"))
        if "__pycache__" not in p.parts
    ]


def test_the_scan_covers_src_tests_and_plugin_python_files() -> None:
    files = scanned_files()
    names = {p.name for p in files}
    assert {"gateway.py", "cli.py", "support.py", "_fake.py", "test_fakes.py"} <= names
    for allowed in ALLOWED:
        assert allowed in files, allowed


def test_no_module_other_than_the_gateway_starts_a_process() -> None:
    bad = {
        str(p.relative_to(ROOT)): v
        for p in scanned_files()
        if p not in ALLOWED and (v := violations(p.read_text()))
    }
    assert bad == {}


def test_the_gateway_is_the_one_module_that_does() -> None:
    assert any("subprocess" in v for v in violations(GATEWAY.read_text()))


BYPASSES = [
    # direct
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
    "from . import subprocess",
    # importlib and friends
    "__import__('subprocess')",
    "import importlib\nimportlib.import_module('subprocess')",
    "import importlib\nimportlib.import_module(name)",
    "from importlib import import_module as im\nim('subprocess')",
    "import importlib\nm = importlib.import_module\nm('subprocess')",
    "import importlib\nimportlib.import_module(name='subprocess')",
    "import importlib\nimportlib.import_module(name=n)",
    "import importlib\nimportlib.import_module('concurrent.futures')",
    "import builtins\nbuiltins.__import__('subprocess')",
    "import pkgutil\npkgutil.resolve_name('subprocess.run')",
    "import pkgutil\npkgutil.resolve_name(x)",
    "from pkgutil import resolve_name",
    # attribute and alias tricks
    "import os\ngetattr(os, 'system')('id')",
    "import os\ngetattr(os, name)",
    "import os\nx = os\nx.system('id')",
    "from os import *\nsystem('id')",
    "from os import system as s\ns('id')",
    "import os\nos.kill(1, 0)",
    "import os\nos.killpg(1, 9)",
    "import os\nos.fork()",
    "import os\nos.spawnv(0, '/bin/sh', [])",
    "import sys\nsys.modules['os'].system('id')",
    "import sys\nx = sys.modules",
    # other process starters
    "import posix\nposix.fork()",
    "import ctypes\nctypes.CDLL(None).system(b'id')",
    "import _posixsubprocess",
    "from concurrent.futures import ProcessPoolExecutor",
    "import concurrent.futures",
    "from concurrent import futures",
    "import asyncio.subprocess",
    "from asyncio import subprocess",
    "import asyncio\nasyncio.subprocess.create_subprocess_exec('x')",
    "loop.subprocess_exec(f, 'x')",
    "loop.subprocess_shell(f, 'x')",
    "import runpy\nrunpy.run_path('x')",
    "import webbrowser\nwebbrowser.open('x')",
    "import socketserver",
    "from multiprocessing import Process",
    "import cffi",
    # code from strings
    "eval('1')\neval(code)",
    "exec(code)",
    "exec('import subprocess')",
    "eval('__import__(\"subprocess\")')",
    "import builtins\nbuiltins.eval(code)",
    "e = eval\ne('1')",
    "__builtins__['eval']('1')",
    # reflection on module namespaces and attribute access by computed name
    "import os\nos.__dict__['sys' + 'tem']('id')",
    "import os\nvars(os)['sys' + 'tem']('id')",
    "import os\nglobals()['os'].system('id')",
    "def f():\n    return locals()",
    "import operator\noperator.attrgetter('system')(os)",
    "from operator import attrgetter",
    "import os\nos.__getattribute__('sys' + 'tem')('id')",
    # loading a module from source, compiling code
    "import importlib.util\nspec = importlib.util.find_spec('subprocess')",
    "import importlib.util\nm = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(m)",
    "import importlib.util\nimportlib.util.spec_from_file_location('s', path)",
    "import importlib.machinery\nimportlib.machinery.SourceFileLoader('s', path).load_module()",
    "from importlib import machinery",
    "from importlib import util",
    "from importlib.util import find_spec",
    "import builtins\nbuiltins.__dict__['ev' + 'al']('1')",
    "compile('import subprocess', 'x', 'exec')",
    "import builtins\nbuiltins.compile('import subprocess', 'x', 'exec')",
    "import builtins as b\nb.compile(src, 'x', 'exec')",
    "from builtins import compile",
    "from re import compile\ncompile('import subprocess', 'x', 'exec')\nvars()",
    "vars(os)",
    "globals()",
    # process starters and signals through every import form, alias and value flow
    "import os\nos.execvp('x', [])",
    "import os\nos.execl('/bin/sh', 'sh')",
    "import os\nos.forkpty()",
    "import os\nos.popen('id')",
    "import os\nos.startfile('x')",
    "import os as o\np = o\np.kill(1, 9)",
    "import os as o\np = o\nq = p\nq.system('id')",
    "import os\nx: object = os\nx.system('id')",
    "from os import kill",
    "from os import killpg as k",
    "from os import fork",
    "from os import forkpty",
    "from os import execv",
    "from os import system, getcwd",
    "from os import path\nfrom os import system",
    "import importlib\nimportlib.import_module('os').system('id')",
    "__import__('os').kill(1, 9)",
    "from importlib import import_module\nm = import_module('os')\nm.system('id')",
    "import os\ndef get():\n    return os\nget().system('id')",
    "import os\nuse(os)",
    "import os\nuse(mod=os)",
    "import os\nboxes = [os]",
    "import os\nbox.os = os",
    "import os\na, b = os, 1",
    "import sys\nuse(sys)",
    "import sys\ns = sys\ns.modules['os'].system('id')",
    "import sys as s\ns.modules",
    "import foo\nfoo.kill(1, 9)",
    "import foo as f\ng = f\ng.system('id')",
    "import os.path as osp\nosp.system('id')",
    "import asyncio\nloop = asyncio.get_event_loop()\nloop.subprocess_exec(f, 'x')",
    "import os\nos.__dict__",
    "import builtins\nbuiltins.__dict__",
]


@pytest.mark.parametrize("source", BYPASSES)
def test_detector_flags_each_way_of_starting_or_hiding_a_process(source: str) -> None:
    assert violations(source), source


@pytest.mark.parametrize(
    "source",
    [
        "x = 'subprocess'\n# import subprocess",
        "import os\nos.getcwd()",
        "import json\njson.loads('{}')",
        "from ticket_create import gateway\ngateway.run(['x'], env={})",
        "getattr(obj, 'name')",
        "import importlib\nimportlib.import_module('json')",
        "import signal\nsignal.raise_signal(signal.SIGINT)",
        "import threading\nthreading.Thread(target=f).start()",
        "proc.wait()",
        # names that only look like process starters (issue #61)
        "import re\nP = re.compile('x')",
        "import re as r\nP = r.compile('x')",
        "from re import compile\nP = compile('x')",
        "import re\nq = re\nq.compile('x')",
        "x.modules",
        "def f(x):\n    return x.modules",
        "def f(args):\n    return args.system",
        "def f(args):\n    return args.fork",
        "def f(args):\n    return args.kill, args.popen, args.startfile, args.killpg",
        "kill = 3\nprint(kill)",
        "def f(kill, system, fork, popen, modules):\n    return kill + system + fork + popen + modules",
        "class C:\n    def f(self):\n        return self.__dict__, self.vars, self.locals, self.globals",
        "for kill in range(3):\n    print(kill)",
        "import os\nos.getpid()\nos.environ.get('x')\nos.path.join('a', 'b')",
        "import os\nfrom os import path\npath.join('a', 'b')",
        "import sys\nsys.argv\nsys.exit(0)",
        "import os\nmonkeypatch.setattr(os, 'read', spy)",
        "import os\nwith patch.object(os, 'write', full):\n    pass",
        "import asyncio\nasyncio.run(main())",
    ],
)
def test_detector_ignores_harmless_code(source: str) -> None:
    assert violations(source) == []
