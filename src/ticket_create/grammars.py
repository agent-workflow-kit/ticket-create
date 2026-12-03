"""Flag grammars of the interface (Commands, Global flags), matched with a full match.

A value with a trailing newline never matches: every check is ``re.fullmatch``, never
``re.match`` or ``$``. Each function is an argparse ``type=``: it returns the parsed
value or raises ``argparse.ArgumentTypeError`` (the parser turns that into exit 2
``invalid_argument``). The patterns repeat the ones in ``schemas/defs.json``;
``tests/test_grammars.py`` checks that the two stay equal.
"""

from __future__ import annotations

import argparse
import re
import unicodedata
from collections.abc import Callable

from .slot import (
    ASSIGNEE_PATTERN,
    FIELD_NAME_PATTERN,
    LABEL_PATTERN,
    PARENT_PATTERN,
    check_field_name,
    valid_type_name,
)

PROJECT = r"^[A-Z][A-Z0-9_]*$"
REPO = (
    r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:[.][a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*"
    r"(?::[0-9]{1,5})?(?:/(?![.][.]?(?:/|$))[A-Za-z0-9._-]+)+$"
)
# The notes tool refuses a repo id over 255 characters and the launcher caps a label value at
# 256, so the flag, the config and the stored row all stop at 255 (schemas repo_id maxLength).
# tests/sibling_contracts.py (M-05) pins both limits.
REPO_MAX = 255
SITE = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
SPRINT = r"^(?:open|next|[0-9]{1,18})$"
TICKET_LABEL = LABEL_PATTERN  # owned by slot, the artifact validator
PARENT = PARENT_PATTERN
ACTOR = r"^(?:human|auto):[A-Za-z0-9._@-]{1,64}$"
DECISION_ID = r"^[A-Za-z0-9._:@/-]{1,128}$"
SKILL = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
# A termctl placement name for a window: a name, never a flag, a path or a list.
TERM_PLACEMENT = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
FIELD_NAME = FIELD_NAME_PATTERN
# The board grammar: 1 to 128 characters, none of the control, format or invisible
# characters listed in schemas/defs.json (tab and newline included).
BOARD = (
    r"^[^\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u034f\u061c\u115f-\u1160\u17b4-\u17b5"
    r"\u180b-\u180f\u200b-\u200f\u2028-\u202e\u2060-\u206f\u2800\u3164\ufe00-\ufe0f\ufeff"
    r"\uffa0\ufff9-\ufffc\u0009\u000a]+$"
)
BOARD_MAX = 128

DRAFT_ID_LEN = 32
DRAFT_PREFIX_MIN = 6
LIMIT_MAX = 500
MAX_DECISION_IDS = 16  # schemas/defs.json: decision_ids maxItems

Parser = Callable[[str], str]


def _pattern(name: str, pattern: str, *, max_len: int | None = None) -> Parser:
    def parse(value: str) -> str:
        if (max_len is not None and len(value) > max_len) or not re.fullmatch(pattern, value):
            raise argparse.ArgumentTypeError(f"not a valid {name}")
        return value

    parse.__name__ = name
    return parse


project = _pattern("project", PROJECT, max_len=128)


def is_repo_id(value: str) -> bool:
    """Whether ``value`` is a repo id of at most ``REPO_MAX`` characters."""
    return len(value) <= REPO_MAX and re.fullmatch(REPO, value) is not None


def repo(value: str) -> str:
    """A repo id of at most ``REPO_MAX`` characters; the message never echoes the value."""
    if len(value) > REPO_MAX:
        raise argparse.ArgumentTypeError(f"a repo id is at most {REPO_MAX} characters")
    if not re.fullmatch(REPO, value):
        raise argparse.ArgumentTypeError("not a valid repo id")
    return value


site = _pattern("site", SITE)
sprint = _pattern("sprint selector", SPRINT)
parent = _pattern("parent key", PARENT)
actor = _pattern("actor", ACTOR)
decision_id = _pattern("decision id", DECISION_ID)
skill = _pattern("skill name", SKILL)
term_placement = _pattern("term placement", TERM_PLACEMENT)


def type_name(value: str) -> str:
    """An issue type name (the Slot contract's type rule, shared with the config loader)."""
    if not valid_type_name(value) or "\n" in value:
        raise argparse.ArgumentTypeError("not a valid issue type name")
    return value


def assign(value: str) -> str:
    """``me``, ``none`` or an account id."""
    if re.fullmatch(ASSIGNEE_PATTERN, value):
        return value
    raise argparse.ArgumentTypeError("not a valid assignee")


# Beyond the schema pattern: surrogates, private use, unassigned, format and line/paragraph
# separators (the sanitizer's replaced categories), checked in code because the pattern is pinned.
_BOARD_REJECTED_CATEGORIES = frozenset({"Cs", "Co", "Cn", "Cf", "Zl", "Zp"})


def board(value: str) -> str:
    if (
        not 1 <= len(value) <= BOARD_MAX
        or not re.fullmatch(BOARD, value)
        or any(unicodedata.category(ch) in _BOARD_REJECTED_CATEGORIES for ch in value)
    ):
        raise argparse.ArgumentTypeError("not a valid board id or name")
    return value


def ticket_label(value: str) -> str:
    """An artifact label; the empty string is allowed and means "clear the list"."""
    if value == "" or re.fullmatch(TICKET_LABEL, value):
        return value
    raise argparse.ArgumentTypeError("not a valid ticket label")


def link_flag(value: str) -> tuple[str, str, str] | None:
    """``TYPE:DIRECTION:KEY`` as its three parts, or ``None`` for ``''`` (drop the links not done).

    The type rule holds no colon, so a value that does not split into exactly three parts at the
    colons never matches; the key is an upper-case ticket key (no URL).
    """
    if value == "":
        return None
    parts = value.split(":")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("a link is TYPE:DIRECTION:KEY")
    link_type, direction, other = parts
    if not valid_type_name(link_type) or "\n" in link_type:
        raise argparse.ArgumentTypeError("not a valid link type")
    if direction not in ("inward", "outward"):
        raise argparse.ArgumentTypeError("a link direction is inward or outward")
    if not re.fullmatch(PARENT, other):
        raise argparse.ArgumentTypeError("not a valid link ticket key")
    return link_type, direction, other


def draft_ref(value: str) -> str:
    """A draft id or a prefix of it: 6 to 32 lowercase hex characters.

    A shorter or non-hex value is exit 2 ``invalid_argument``; whether it names a draft
    (exit 10) or several (exit 21) is decided against the store by ``draft_ids``.
    """
    if not re.fullmatch(rf"[0-9a-f]{{{DRAFT_PREFIX_MIN},{DRAFT_ID_LEN}}}", value):
        raise argparse.ArgumentTypeError(
            f"a draft id is {DRAFT_ID_LEN} lowercase hex characters or a prefix of at least "
            f"{DRAFT_PREFIX_MIN}"
        )
    return value


def field_name(name: str) -> str:
    """A ``--set`` field name: the artifact ``fields`` grammar, minus the reserved names."""
    if check_field_name(name) is not None:
        raise argparse.ArgumentTypeError("not a valid field name")
    return name


def field_assignment(value: str) -> tuple[str, str]:
    """``NAME=VALUE`` or ``NAME=@FILE`` (the reader reads the file later); ``NAME=`` removes."""
    name, sep, rest = value.partition("=")
    if not sep:
        raise argparse.ArgumentTypeError("expected NAME=VALUE or NAME=@FILE")
    return field_name(name), rest


def limit(value: str) -> int:
    """``list --limit``: 1 to 500."""
    if not re.fullmatch(r"[0-9]{1,6}", value) or not 1 <= int(value) <= LIMIT_MAX:
        raise argparse.ArgumentTypeError(f"must be a number from 1 to {LIMIT_MAX}")
    return int(value)


def sequence_number(value: str) -> int:
    """``export --after-seq``: decimal digits only, at most 18."""
    if not re.fullmatch(r"[0-9]{1,18}", value):
        raise argparse.ArgumentTypeError("must be a non-negative number")
    return int(value)


PATH_MAX = 4096


def path_arg(value: str) -> str:
    """A path for ``--config``, ``--idea-file`` or ``--result-file``: 1 to 4096 chars, no NUL."""
    if not 1 <= len(value) <= PATH_MAX or "\x00" in value:
        raise argparse.ArgumentTypeError("not a valid path")
    return value
