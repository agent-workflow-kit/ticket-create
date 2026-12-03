"""The slot-contract validator (docs/interface.md, "Slot contract").

Public API (every function returns a result, none raises):

    validate_artifact(value, *, draft_id, run_token, title_chars=255)  -> Slots | Failure
    check_field_name(name)                                             -> Failure | None
    check_field(name, value)                                           -> Failure | None
    canonical_number(number)                                           -> str
    valid_type_name(name)                                              -> bool
    fullmatch(pattern, text)                                           -> bool

``value`` is ``JsonFile.value`` from the strict reader (``artifact.read_artifact``): a dict whose
numbers are ``int`` or ``Decimal``. The validator trusts nothing the reader did: it re-applies the
text rules, so a caller that skips the reader still gets the whole contract.

Every grammar is a string pattern matched with ``re.fullmatch``: a trailing newline never matches
(``$`` alone would accept it). No grammar admits a leading ``-``, so a model-derived value is
safe in the attached flag forms (``--type=T``, ``--parent=KEY``, ``--assign=V``, ``--label=L``,
``--set=NAME=@FILE``); ``_dash_free`` re-checks the accepted values as a second line of defence.

A ``Failure`` has ``code`` ``artifact_invalid``; ``detail`` is ``draft_id`` or ``run_token`` for an
echo mismatch, ``field`` for a ``fields`` name, uniqueness, reserved-name or value rule and
``schema`` for the rest (the count of more than 20 ``fields`` entries is ``schema``). The message
is fixed text and never echoes the content.

The patterns equal the ones in ``schemas/defs.json`` (a test compares them). ``[^\\W_]`` is
"a letter or digit of any script" in Python's engine, which is the one CI validates with; the
``\\p{L}\\p{N}`` classes would not compile there. Any ECMA 262 engine, with or without the ``u``
flag, reads ``[^\\W_]`` as ASCII only, so the code (``valid_type_name``), not the schema, is
authoritative for Unicode type names.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from .artifact import Failure
from .sanitize import mark_run_too_long, replaces

KEYS = frozenset(
    {
        "schema_version",
        "draft_id",
        "run_token",
        "type",
        "title",
        "body_md",
        "parent",
        "labels",
        "assignee",
        "fields",
        "notes",
        "links",
    }
)
REQUIRED = ("schema_version", "draft_id", "run_token", "type", "title", "body_md")

HEX32_PATTERN = r"^[0-9a-f]{32}$"
# Letter or digit of any script (``[^\W_]``), then letters, digits and ``space _ . ( ) & / + -``,
# no trailing space, 1 to 64 characters.
_ALNUM = r"[^\W_]"
TYPE_PATTERN = rf"^(?:{_ALNUM}|{_ALNUM}(?:{_ALNUM}|[ _.()&/+-]){{0,62}}(?:{_ALNUM}|[_.()&/+-]))$"
PARENT_PATTERN = r"^[A-Z][A-Z0-9_]{0,31}-[0-9]{1,12}$"
LABEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"
ASSIGNEE_PATTERN = r"^(?:me|none|[A-Za-z0-9][A-Za-z0-9:_.-]{0,127})$"
FIELD_NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9 _.-]{0,99}$"
NUMBER_PATTERN = r"^-?[0-9]+(?:\.[0-9]+)?$"

RESERVED_FIELD_NAMES = frozenset(
    {
        "title",
        "summary",
        "description",
        "labels",
        "assignee",
        "parent",
        "epic",
        "sprint",
        "resolution",
        "reporter",
    }
)

MAX_TITLE_CHARS = 255
MAX_BODY_CHARS = 29000
MAX_NOTES_CHARS = 4096
MAX_LABELS = 20
MAX_FIELDS = 20
MAX_FIELD_TEXT = 8192
MAX_FIELD_ITEMS = 50
MAX_TYPE_CHARS = 64
MAX_LINKS = 5
LINK_KEYS = frozenset({"type", "direction", "other"})
LINK_DIRECTIONS = ("inward", "outward")
MAX_NUMBER_DIGITS = 400

FieldValue = str | int | Decimal | tuple[str, ...]


@dataclass(frozen=True)
class Slots:
    """A validated artifact: the model-written slots, typed and checked."""

    type: str
    title: str
    body_md: str
    parent: str | None
    labels: tuple[str, ...]
    assignee: str | None
    fields: dict[str, FieldValue]
    notes: str
    links: tuple[LinkSlot, ...] = ()


@dataclass(frozen=True)
class LinkSlot:
    """One artifact link: ``direction`` is relative to the new ticket (no default)."""

    type: str
    direction: str
    other: str


def fullmatch(pattern: str, text: str) -> bool:
    """True when the whole of ``text`` matches ``pattern`` (a trailing newline never does)."""
    return re.fullmatch(pattern, text) is not None


def valid_type_name(name: str) -> bool:
    """The one issue-type grammar, shared by the artifact, ``--type`` and the config.

    A name holding a code point the sanitizer replaces is refused too, so the result does not
    depend on the Unicode tables of the running Python.
    """
    return (
        isinstance(name, str)
        and len(name) <= MAX_TYPE_CHARS
        and fullmatch(TYPE_PATTERN, name)
        and not any(replaces(ch) for ch in name)
    )


def _schema(message: str) -> Failure:
    return Failure("artifact_invalid", "schema", message)


def _field(message: str) -> Failure:
    return Failure("artifact_invalid", "field", message)


def _text_problem(text: str, keep: str) -> bool:
    """True when ``text`` holds a code point the sanitizer replaces or a too long mark run."""
    return any(ch not in keep and replaces(ch) for ch in text) or mark_run_too_long(text)


def canonical_number(number: int | Decimal) -> str:
    """The decimal form of a number as written to a field file: no exponent, ever.

    A zero of either sign has no sign (``-0`` reads as 0, Artifact reader); its scale is kept.
    """
    if isinstance(number, Decimal):
        text = format(number, "f")
        return text[1:] if number.is_zero() and text.startswith("-") else text
    return str(number)


def _number_problem(number: object) -> bool:
    if isinstance(number, bool):
        return True
    if isinstance(number, int):
        if number.bit_length() > 1400:
            return True
    elif isinstance(number, Decimal):
        if not number.is_finite():
            return True
        _, digits, exponent = number.as_tuple()
        if not isinstance(exponent, int) or len(digits) > MAX_NUMBER_DIGITS:
            return True
        if abs(exponent) > MAX_NUMBER_DIGITS:
            return True
    else:
        return True
    text = canonical_number(number)
    if sum(ch.isdigit() for ch in text) > MAX_NUMBER_DIGITS:
        return True
    return not fullmatch(NUMBER_PATTERN, text)


def _field_key(name: str) -> str:
    """The key under which field names compare: case-insensitive, surrounding spaces ignored."""
    return name.strip(" ").lower()


def check_field_name(name: object) -> Failure | None:
    """The field-name grammar and the reserved names, for the artifact and for ``--set``."""
    if not isinstance(name, str) or not fullmatch(FIELD_NAME_PATTERN, name):
        return _field("a field name is not valid")
    # The grammar is ASCII only, so ``lower`` suffices; widening it requires NFKC and casefold.
    if _field_key(name) in RESERVED_FIELD_NAMES:
        return _field("a field name is reserved")
    return None


def _string_problem(text: str) -> bool:
    return len(text) > MAX_FIELD_TEXT or _text_problem(text, "")


def check_field(name: object, value: object) -> Failure | None:
    """A field name and value: a string, a finite number or an array of strings."""
    if (failure := check_field_name(name)) is not None:
        return failure
    if isinstance(value, str):
        if _string_problem(value):
            return _field("a field value is not valid text")
    elif isinstance(value, list):
        if len(value) > MAX_FIELD_ITEMS:
            return _field("a field array has more than 50 items")
        for item in value:
            if not isinstance(item, str) or _string_problem(item):
                return _field("a field array item is not valid text")
    elif _number_problem(value):
        return _field("a field value is not a string, a decimal number or an array of strings")
    return None


def _link(message: str) -> Failure:
    return Failure("artifact_invalid", "link", message)


def project_of(key: str) -> str:
    """The project part of a ticket key: the text before the last ``-``."""
    return key.rsplit("-", 1)[0]


def check_links(raw: object, project: str | None) -> tuple[LinkSlot, ...] | Failure:
    """The artifact's ``links`` (Slot contract): at most 5, each exactly ``{type, direction,
    other}`` of the closed grammars, the other key in the draft's project, none twice (the type
    compared case-insensitively). A model proposes links inside the draft's project only: with no
    ``project`` to compare against, any link fails (closed)."""
    if not isinstance(raw, list):
        return _link("links is not an array")
    if len(raw) > MAX_LINKS:
        return _link("links has more than 5 entries")
    out: list[LinkSlot] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != LINK_KEYS:
            return _link("a link is not exactly type, direction and other")
        type_name, direction, other = item["type"], item["direction"], item["other"]
        if not isinstance(type_name, str) or not valid_type_name(type_name):
            return _link("a link type is not a valid link type name")
        if not isinstance(direction, str) or direction not in LINK_DIRECTIONS:
            return _link("a link direction is inward or outward")
        if not isinstance(other, str) or not fullmatch(PARENT_PATTERN, other):
            return _link("a link's other ticket is not a ticket key")
        if project is None or project_of(other) != project:
            return _link("a link's other ticket is not in the draft's project")
        link = LinkSlot(type_name, direction, other)
        if any(
            (x.direction, x.other, x.type.casefold()) == (direction, other, type_name.casefold())
            for x in out
        ):
            return _link("two links are the same")
        out.append(link)
    return tuple(out)


def _dash_free(*values: str | None) -> bool:
    return all(v is None or not v.startswith("-") for v in values)


def bad_text(value: object, keep: str, limit: int) -> bool:
    """True when ``value`` is not text the slot contract allows (the editor result uses it too)."""
    return not isinstance(value, str) or len(value) > limit or _text_problem(value, keep)


def _validate(
    value: object, draft_id: str, run_token: str, title_chars: int, project: str | None
) -> Slots | Failure:
    if not isinstance(value, dict):
        return _schema("the artifact is not a JSON object")
    if not all(isinstance(key, str) for key in value):
        return _schema("the artifact has a key that is not a string")
    if set(value) - KEYS:
        return _schema("the artifact has an unknown key")
    for key in REQUIRED:
        if key not in value:
            return _schema(f"the artifact has no {key}")
    version = value["schema_version"]
    if type(version) is not int or version != 1:
        return _schema("schema_version is not 1")
    for key, expected in (("draft_id", draft_id), ("run_token", run_token)):
        got = value[key]
        if not isinstance(got, str):
            return _schema(f"{key} is not a string")
        if not fullmatch(HEX32_PATTERN, expected) or got != expected:
            return Failure("artifact_invalid", key, f"{key} does not match the prompt")

    type_name = value["type"]
    if not isinstance(type_name, str) or not valid_type_name(type_name):
        return _schema("type is not a valid issue type name")

    title = value["title"]
    if bad_text(title, "", MAX_TITLE_CHARS):
        return _schema("title is not valid one-line text")
    assert isinstance(title, str)
    trimmed = len(title.strip())
    if not 1 <= trimmed <= min(title_chars, MAX_TITLE_CHARS):
        return _schema("title is empty or longer than the limit after trimming")

    body = value["body_md"]
    if bad_text(body, "\n\t", MAX_BODY_CHARS):
        return _schema("body_md is not valid text or is too long")
    notes = value.get("notes", "")
    if bad_text(notes, "\n\t", MAX_NOTES_CHARS):
        return _schema("notes is not valid text or is too long")
    assert isinstance(body, str) and isinstance(notes, str)

    parent = value.get("parent")
    if parent is not None and (
        not isinstance(parent, str) or not fullmatch(PARENT_PATTERN, parent)
    ):
        return _schema("parent is not a ticket key")

    assignee = value.get("assignee")
    if assignee is not None and (
        not isinstance(assignee, str) or not fullmatch(ASSIGNEE_PATTERN, assignee)
    ):
        return _schema("assignee is not me, none or an account id")

    raw_labels = value.get("labels", [])
    if not isinstance(raw_labels, list) or len(raw_labels) > MAX_LABELS:
        return _schema("labels is not an array of at most 20")
    for label in raw_labels:
        if not isinstance(label, str) or not fullmatch(LABEL_PATTERN, label):
            return _schema("a label is not valid")
    labels = tuple(str(label) for label in raw_labels)

    raw_fields = value.get("fields", {})
    if not isinstance(raw_fields, dict):
        return _schema("fields is not an object")
    if len(raw_fields) > MAX_FIELDS:  # the count is a shape rule of the artifact: ``schema``
        return _schema("fields has more than 20 entries")
    fields: dict[str, FieldValue] = {}
    seen: set[str] = set()
    for name, item in raw_fields.items():
        if (failure := check_field(name, item)) is not None:
            return failure
        if (key := _field_key(name)) in seen:
            return _field("two field names are the same")
        seen.add(key)
        fields[name] = tuple(item) if isinstance(item, list) else item

    links: tuple[LinkSlot, ...] = ()
    if "links" in value:
        got = check_links(value["links"], project)
        if isinstance(got, Failure):
            return got
        links = got

    if not _dash_free(type_name, parent, assignee, *labels, *fields):
        return _schema("a value begins with a dash")
    if not _dash_free(*(x.type for x in links), *(x.other for x in links)):
        return _link("a link value begins with a dash")
    return Slots(type_name, title, body, parent, labels, assignee, fields, notes, links)


def validate_artifact(
    value: object,
    *,
    draft_id: str,
    run_token: str,
    title_chars: int = MAX_TITLE_CHARS,
    project: str | None = None,
) -> Slots | Failure:
    """Validate a parsed artifact against the slot contract; report the first failure.

    ``project`` is the draft's project: a link's other ticket must be in it (a call without one
    refuses every link)."""
    try:
        return _validate(value, draft_id, run_token, title_chars, project)
    except Exception as exc:
        return _schema(f"the validator hit an internal error ({type(exc).__name__})")
