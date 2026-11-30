"""The golden-file harness (issue #7).

Layout, with ``<name>`` the schema's file stem and ``<case>`` a lower case name:

- ``tests/golden/cli/<name>/<case>.json`` is validated against ``schemas/cli/<name>.json``
- ``tests/golden/hooks/<name>/<case>.json`` against ``schemas/hooks/<name>.json``
- ``tests/golden/records/<name>/<case>.json`` against ``schemas/<name>.json``, where ``<name>``
  is ``audit`` or ``log``

A test produces a document and calls ``assert_golden("cli", "error", "usage", doc)``: the
document must satisfy the schema and equal the golden file, compared type-strictly (``True`` is
not ``1``, ``1.0`` is not ``1``; key order does not matter).

To add a case: write the test, run ``make golden-update`` (it sets ``TICKET_CREATE_UPDATE_GOLDEN=1``
and runs the whole suite), read the new file and the ``MANIFEST.json`` change in the diff, commit
both. Update mode writes the file (after the schema check) instead of comparing and refreshes only
the ``tests/golden/MANIFEST.json`` digest of the schema it just wrote a golden for, so a stale
digest of any other schema keeps failing. It refuses to run when ``CI`` is set.

Guards that ``tests/test_golden_cases.py`` runs through ``check_tree``:

- every golden file validates against its schema;
- ``MANIFEST.json`` records a digest of each schema that has a golden (the schema and every file
  it references, parsed and re-serialized, so formatting does not matter); a schema change without
  a golden update fails until the goldens are reviewed and the manifest is refreshed;
- every schema under ``schemas/cli`` and ``schemas/hooks``, and ``audit.json`` and ``log.json``,
  has a golden or is listed in ``PENDING`` with the issue that owns it; a pending entry that gets a
  golden, or names no schema, fails, so the list can only shrink;
- no stray file sits under ``tests/golden`` (every file is ``<name>.json`` of lower case letters,
  digits and hyphens, apart from the manifest).

Schemas resolve ``$ref`` through their ``$id`` (``ticket-create/<path under schemas>``).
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

ROOT = Path(__file__).resolve().parent.parent
SCHEMAS = ROOT / "schemas"
GOLDEN = Path(__file__).resolve().parent / "golden"
MANIFEST = "MANIFEST.json"
UPDATE_ENV = "TICKET_CREATE_UPDATE_GOLDEN"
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
    if "CI" in os.environ:
        raise RuntimeError(
            f"{UPDATE_ENV}=1 is refused when CI is set: goldens are updated locally and reviewed"
        )
    return True


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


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


def _refs(path: Path) -> list[Path]:
    text = path.read_text(encoding="utf-8")
    found = {m.group(1) for m in re.finditer(r'"\$ref"\s*:\s*"([^"#]+)(?:#[^"]*)?"', text)}
    return sorted((path.parent / name).resolve() for name in found)


def digest(rel: str, schemas: Path = SCHEMAS) -> str:
    """Digest of a schema and, transitively, every schema file it references."""
    seen: dict[Path, None] = {}
    stack = [(schemas / rel).resolve()]
    while stack:
        path = stack.pop()
        if path in seen:
            continue
        seen[path] = None
        stack.extend(_refs(path))
    h = hashlib.sha256()
    for path in sorted(seen, key=lambda p: p.as_posix()):
        text = json.dumps(_load(path), sort_keys=True, separators=(",", ":"))
        h.update(path.name.encode() + b"\0" + text.encode() + b"\0")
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


def _text(doc: Any) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def canonical(doc: Any) -> str:
    """A form in which ``True``, ``1`` and ``1.0`` differ, and key order does not matter."""
    return json.dumps(doc, sort_keys=True, ensure_ascii=False)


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
        errors = sorted(validator(rel, schemas).iter_errors(doc), key=lambda e: list(e.path))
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
        now = digest(rel, schemas)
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
    (golden_dir / MANIFEST).write_text(_text(manifest), encoding="utf-8")


def update_manifest(rel: str, schemas: Path = SCHEMAS, golden_dir: Path = GOLDEN) -> None:
    """Refresh only the digest of ``rel``; every other entry keeps its recorded value."""
    path = golden_dir / MANIFEST
    manifest: dict[str, str] = _load(path) if path.is_file() else {}
    manifest[rel] = digest(rel, schemas)
    path.write_text(_text(dict(sorted(manifest.items()))), encoding="utf-8")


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
    if updating():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_text(doc), encoding="utf-8")
        update_manifest(rel, schemas, golden_dir)
        return
    if not path.is_file():
        raise AssertionError(f"missing golden file {path}; create it with {UPDATE_ENV}=1")
    expected = _load(path)
    assert canonical(doc) == canonical(expected), (
        f"output differs from {path.relative_to(golden_dir.parent)}"
    )
