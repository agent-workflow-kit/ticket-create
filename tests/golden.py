"""The golden-file harness (issue #7).

Layout, with ``<name>`` the schema's file stem and ``<case>`` a lower case name:

- ``tests/golden/cli/<name>/<case>.json`` is validated against ``schemas/cli/<name>.json``
- ``tests/golden/hooks/<name>/<case>.json`` against ``schemas/hooks/<name>.json``
- ``tests/golden/records/<name>/<case>.json`` against ``schemas/<name>.json``, where ``<name>``
  is ``audit`` or ``log``

A test produces a document and calls ``assert_golden("cli", "error", "usage", doc)``: the
document must satisfy the schema and the golden file must hold exactly the text ``render`` makes
of it (two-space indented JSON, keys in the document's order, a final newline), so a reordered or
reformatted golden fails and ``True`` is not ``1`` and ``1.0`` is not ``1``.

Which goldens are hand-built: the ``cli/error`` goldens are rendered by the real envelope code, but
the hook, audit and log goldens are specimens written out by hand in ``tests/test_golden_cases.py``,
not output of the real writers (those do not exist yet). They pin the shape the writers must
produce; the issue that owns each writer (hooks #28, audit and log #13) must replace its
specimens with output the writer renders.

To add a case: write the test, run ``make golden-update`` (it sets ``TICKET_CREATE_UPDATE_GOLDEN=1``
and runs the whole suite), read the new file and the ``MANIFEST.json`` change in the diff, commit
both. Update mode writes the file (after the schema check) instead of comparing. It refreshes the
``tests/golden/MANIFEST.json`` digest of a schema only once every golden file of that schema has
been rewritten in the same run, so a partial run (``-k``) or an orphan golden never blesses a
digest, and a stale digest of any other schema keeps failing. It refuses to run when ``CI``,
``GITHUB_ACTIONS`` or ``GITLAB_CI`` is set, even empty (the Makefile target has the same guard).

Guards that ``tests/test_golden_cases.py`` runs through ``check_tree``:

- every golden file validates against its schema;
- ``MANIFEST.json`` records a digest of each schema that has a golden (the schema and every file
  it references, parsed and re-serialized, so formatting does not matter); a schema change without
  a golden update fails until the goldens are reviewed and the manifest is refreshed;
- every schema under ``schemas/cli`` and ``schemas/hooks``, and ``audit.json`` and ``log.json``,
  has a golden or is listed in ``PENDING`` with the issue that owns it; a pending entry that gets a
  golden, or names no schema, fails, so the list can only shrink;
- ``case_drift`` (run by ``test_golden_cases.py`` against its case tables, so it holds under
  ``-k``): the golden files equal the files the cases render, with no orphan and no missing file;
- no stray file sits under ``tests/golden`` (every file is ``<name>.json`` of lower case letters,
  digits and hyphens, apart from the manifest).

Schemas resolve ``$ref`` through their ``$id`` (``ticket-create/<path under schemas>``). Golden
and schema files are parsed with duplicate keys rejected.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable

ROOT = Path(__file__).resolve().parent.parent
SCHEMAS = ROOT / "schemas"
GOLDEN = Path(__file__).resolve().parent / "golden"
MANIFEST = "MANIFEST.json"
UPDATE_ENV = "TICKET_CREATE_UPDATE_GOLDEN"
CI_VARS = ("CI", "GITHUB_ACTIONS", "GITLAB_CI")  # the Makefile guard names the same variables
KINDS = ("cli", "hooks", "records")
RECORDS = ("audit", "log")

# Schemas that have no golden yet because the command that prints them is not implemented, with
# the issue that owns it. Remove an entry in the change that adds the first golden for it.
PENDING: dict[str, int] = {
    "cli/draft.json": 27,
    "cli/create.json": 35,
    "cli/list.json": 19,
    "cli/show.json": 19,
    "cli/discard.json": 19,
    "cli/prune.json": 19,
    "cli/validate.json": 6,
    "cli/export.json": 13,
}


NAME = r"[a-z0-9-]+"


def _is_name(text: str) -> bool:
    return re.fullmatch(NAME, text) is not None


def updating() -> bool:
    """Whether this run rewrites goldens. Never allowed in CI, where a golden must not change."""
    if os.environ.get(UPDATE_ENV) != "1":
        return False
    for var in CI_VARS:
        if var in os.environ:
            raise RuntimeError(
                f"{UPDATE_ENV}=1 is refused when {var} is set: goldens are updated locally and "
                "reviewed"
            )
    return True


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    if dupes:
        raise ValueError(f"duplicate JSON key {dupes[0]!r}")
    return dict(pairs)


def loads(text: str) -> Any:
    """``json.loads`` that rejects a duplicate object key (the last one would silently win)."""
    return json.loads(text, object_pairs_hook=_no_duplicates)


def _load(path: Path) -> Any:
    return loads(path.read_text(encoding="utf-8"))


def registry(schemas: Path = SCHEMAS) -> Registry:
    resources = []
    for path in schemas.rglob("*.json"):
        doc = _load(path)
        uri = doc.get("$id", "ticket-create/" + path.relative_to(schemas).as_posix())
        resources.append((uri, Resource.from_contents(doc)))
        resources.append((path.resolve().as_uri(), Resource.from_contents(doc)))
    return Registry().with_resources(resources)


def format_checker() -> FormatChecker:
    """The schemas use no ``format`` today; a later one is enforced, not ignored."""
    return FormatChecker()


def validator(rel: str, schemas: Path = SCHEMAS) -> Draft202012Validator:
    return Draft202012Validator(
        _load(schemas / rel), registry=registry(schemas), format_checker=format_checker()
    )


def schema_files(schemas: Path = SCHEMAS) -> list[str]:
    found = [
        p.relative_to(schemas).as_posix()
        for kind in ("cli", "hooks")
        for p in (schemas / kind).glob("*.json")
    ]
    found += [f"{name}.json" for name in RECORDS if (schemas / f"{name}.json").is_file()]
    return sorted(found)


# Subtrees that hold data, not schema: a ``$ref`` key inside them is not a reference.
_DATA_KEYWORDS = frozenset({"const", "enum", "default", "examples"})


# Keywords whose value maps a user-chosen name to a schema: the names are not keywords.
_NAME_MAPS = frozenset({"properties", "$defs", "definitions", "patternProperties"})


def _ref_values(node: Any) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _DATA_KEYWORDS:
                continue
            if key == "$ref" and isinstance(value, str):
                found.append(value)
            elif key in _NAME_MAPS and isinstance(value, dict):
                for sub in value.values():
                    found.extend(_ref_values(sub))
            else:
                found.extend(_ref_values(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_ref_values(item))
    return found


def _refs(path: Path, schemas: Path) -> list[Path]:
    """The files ``path`` references (not itself); a reference to a missing file is an error."""
    names = {ref.partition("#")[0] for ref in _ref_values(_load(path))} - {""}
    found = []
    for name in sorted(names):
        target = (path.parent / name).resolve()
        if not target.is_file():
            where = os.path.relpath(path, schemas.resolve())
            raise ValueError(f"{where}: $ref to missing file {name}")
        found.append(target)
    return found


def digest(rel: str, schemas: Path = SCHEMAS) -> str:
    """Digest of a schema and, transitively, every schema file it references.

    Each file counts by its path under ``schemas/`` and its parsed content, so formatting does not
    matter and a moved file does. A reference to a missing file raises ``ValueError``.
    """
    root = schemas.resolve()
    seen: dict[Path, None] = {}
    stack = [(schemas / rel).resolve()]
    while stack:
        path = stack.pop()
        if path in seen:
            continue
        seen[path] = None
        stack.extend(_refs(path, schemas))
    h = hashlib.sha256()
    for path in sorted(seen, key=lambda p: p.as_posix()):
        text = json.dumps(_load(path), sort_keys=True, separators=(",", ":"))
        h.update(os.path.relpath(path, root).encode() + b"\0" + text.encode() + b"\0")
    return h.hexdigest()


def schema_for(golden: Path, golden_dir: Path = GOLDEN) -> str:
    """The schema file (relative to ``schemas/``) a golden file's path is validated against."""
    parts = golden.relative_to(golden_dir).parts
    if len(parts) != 3 or parts[0] not in KINDS or not parts[2].endswith(".json"):
        raise ValueError(f"golden file outside the layout <kind>/<name>/<case>.json: {golden}")
    return _schema_rel(parts[0], parts[1])


def _schema_rel(kind: str, name: str) -> str:
    """``cli/<name>.json``, ``hooks/<name>.json`` or, for records, ``<name>.json``."""
    if kind == "records":
        if name not in RECORDS:
            raise ValueError(f"golden file outside the layout: no record schema records/{name}")
        return f"{name}.json"
    return f"{kind}/{name}.json"


def golden_files(golden_dir: Path = GOLDEN) -> list[Path]:
    return sorted(p for p in golden_dir.rglob("*.json") if p.name != MANIFEST)


def render(doc: Any) -> str:
    """The exact text of a golden file: two-space indented, UTF-8 as is, one final newline."""
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def case_drift(expected: set[str], golden_dir: Path = GOLDEN) -> list[str]:
    """Golden files no case renders (orphans) and cases that have no file.

    ``expected`` holds the paths relative to ``golden_dir`` (``cli/error/usage.json``) that the
    case tables render; it does not depend on which tests a run selects.
    """
    actual = {p.relative_to(golden_dir).as_posix() for p in golden_files(golden_dir)}
    problems = [
        f"{rel}: orphan golden file, no case renders it; delete it"
        for rel in sorted(actual - expected)
    ]
    problems += [
        f"{rel}: no golden file for this case; run make golden-update"
        for rel in sorted(expected - actual)
    ]
    return problems


def stray_files(golden_dir: Path = GOLDEN) -> list[Path]:
    """Files under the golden tree that are not ``<name>.json`` (the manifest aside)."""
    return sorted(
        p
        for p in golden_dir.rglob("*")
        if p.is_file()
        and not (p.parent == golden_dir and p.name == MANIFEST)
        and not (_is_name(p.stem) and p.suffix == ".json")
    )


def check_tree(
    schemas: Path = SCHEMAS,
    golden_dir: Path = GOLDEN,
    pending: dict[str, int] | None = None,
) -> list[str]:
    """Every problem found in a schema and golden tree (empty when it is consistent)."""
    pending = PENDING if pending is None else pending
    problems: list[str] = []
    have: set[str] = set()
    for stray in stray_files(golden_dir):
        problems.append(f"{stray.relative_to(golden_dir)}: not a golden file name (<name>.json)")
    for path in golden_files(golden_dir):
        try:
            rel = schema_for(path, golden_dir)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if not (schemas / rel).is_file():
            problems.append(f"{path.relative_to(golden_dir)}: no schema {rel}")
            continue
        have.add(rel)
        try:
            doc = _load(path)
        except ValueError as exc:
            problems.append(f"{path.relative_to(golden_dir)}: not JSON ({exc})")
            continue
        try:
            errors = sorted(validator(rel, schemas).iter_errors(doc), key=lambda e: list(e.path))
        except Unresolvable as exc:
            where = path.relative_to(golden_dir)
            problems.append(f"{where}: {rel} has an unresolvable $ref ({exc})")
            continue
        for err in errors[:3]:
            where = "/".join(str(p) for p in err.path) or "(root)"
            problems.append(
                f"{path.relative_to(golden_dir)}: fails {rel} at {where}: {err.message[:200]}"
            )
    schemas_all = set(schema_files(schemas))
    for rel in sorted(schemas_all - have - set(pending)):
        problems.append(f"{rel}: no golden file and not listed in PENDING")
    for rel in sorted(have & set(pending)):
        problems.append(f"{rel}: has a golden file; remove it from PENDING")
    for rel in sorted(set(pending) - schemas_all):
        problems.append(f"{rel}: listed in PENDING but no such schema")
    manifest_path = golden_dir / MANIFEST
    recorded: dict[str, str] = _load(manifest_path) if manifest_path.is_file() else {}
    for rel in sorted(have):
        try:
            now = digest(rel, schemas)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if rel not in recorded:
            problems.append(f"{rel}: not in {MANIFEST}; run with {UPDATE_ENV}=1")
        elif recorded[rel] != now:
            problems.append(
                f"{rel}: the schema (or one it references) changed since its goldens were last "
                f"reviewed; update the golden files and run with {UPDATE_ENV}=1"
            )
    for rel in sorted(set(recorded) - have):
        problems.append(f"{rel}: in {MANIFEST} but has no golden file")
    return problems


def write_manifest(schemas: Path = SCHEMAS, golden_dir: Path = GOLDEN) -> None:
    """Record the digest of every schema that has a golden: a full refresh after a review.

    ``assert_golden`` never calls this; update mode refreshes one entry (``update_manifest``).
    """
    have = sorted({schema_for(p, golden_dir) for p in golden_files(golden_dir)})
    manifest = {rel: digest(rel, schemas) for rel in have}
    (golden_dir / MANIFEST).write_text(render(manifest), encoding="utf-8")


def update_manifest(rel: str, schemas: Path = SCHEMAS, golden_dir: Path = GOLDEN) -> None:
    """Refresh only the digest of ``rel``; every other entry keeps its recorded value."""
    path = golden_dir / MANIFEST
    manifest: dict[str, str] = _load(path) if path.is_file() else {}
    manifest[rel] = digest(rel, schemas)
    path.write_text(render(dict(sorted(manifest.items()))), encoding="utf-8")


# Golden files rewritten in this process, per (golden dir, schema): the digest of a schema is
# refreshed only when every golden file of the schema is among them.
_WRITTEN: dict[tuple[Path, str], set[Path]] = {}


def assert_golden(
    kind: str,
    name: str,
    case: str,
    actual: Any,
    *,
    schemas: Path = SCHEMAS,
    golden_dir: Path = GOLDEN,
) -> None:
    """The document satisfies the schema and equals ``golden/<kind>/<name>/<case>.json``."""
    if not (kind in KINDS and _is_name(name) and _is_name(case)):
        raise ValueError(f"bad golden name {kind}/{name}/{case}")
    rel = _schema_rel(kind, name)
    # Round-trip so a non-JSON value (a tuple, a set, NaN) cannot pass for its JSON form.
    doc = json.loads(json.dumps(actual, allow_nan=False))
    validator(rel, schemas).validate(doc)
    path = golden_dir / kind / name / f"{case}.json"
    text = render(doc)
    if updating():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written = _WRITTEN.setdefault((golden_dir.resolve(), rel), set())
        written.add(path.resolve())
        if {p.resolve() for p in (golden_dir / kind / name).glob("*.json")} <= written:
            update_manifest(rel, schemas, golden_dir)
        return
    if not path.is_file():
        raise AssertionError(f"missing golden file {path}; create it with {UPDATE_ENV}=1")
    assert path.read_text(encoding="utf-8") == text, (
        f"output differs from {path.relative_to(golden_dir.parent)}"
    )
