"""What the link design (D-38, issue #50) adds and the code has not implemented yet.

The design change writes the interface, the schemas and these pins; it adds no runtime code. The
tests that compare the code with the interface or with a schema (the transition table, the gate
table, the enums that ``drafts`` mirrors) therefore allow exactly the words and rows below. The
code change that implements stage 7 deletes the matching entries from this module as it implements
them, and the pin tests in ``test_links_design.py`` then fail until it does, so the list can only
shrink. Nothing here is imported by ``src/``.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "links"

# Owner of every pending entry in this module: the #50 code PR (stage 7 of docs/plan.md). It deletes
# an entry in the commit that implements it; the tests that allow the entry assert that the code
# does not hold the word yet, so a set can only shrink.
#
# Words of the schemas' closed enums that the code's mirrors lack (``drafts.STATUSES`` etc.).
PENDING_STATUSES = frozenset({"links_failed"})
PENDING_OVERRIDES = frozenset({"links"})
PENDING_FAILURE_DETAILS = frozenset({"link"})
PENDING_AUDIT_ACTIONS = frozenset({"link_add"})
PENDING_STEPS = frozenset({"link_dry_run", "link_add"})
PENDING_WARNING_CODES = frozenset({"link_cross_project"})
# the same by the name of the def (``records.DEF_ENUMS`` mirrors these)
PENDING_WORDS: dict[str, frozenset[str]] = {
    "status": PENDING_STATUSES,
    "list_status": PENDING_STATUSES,
    "overrides": PENDING_OVERRIDES,
    "failure_detail": PENDING_FAILURE_DETAILS,
    "step": PENDING_STEPS,
}

# The rows T20 to T26 of the Transitions table: id -> (sources, targets). ``rest_status`` and
# ``unchanged`` are the words of the To column as the code's data table spells them. Owner: the
# #50 code PR, which adds the rows to ``transitions.TABLE`` and deletes them here.
_ALL_BUT_LINKS = frozenset({"ready", "unknown", "created", "sprint_failed"})
PENDING_TRANSITIONS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "T20": (frozenset({"unknown"}), frozenset({"rest_status"})),
    "T21": (_ALL_BUT_LINKS | {"links_failed"}, frozenset({"rest_status"})),
    "T22": (frozenset({"created", "sprint_failed", "links_failed"}), frozenset({"rest_status"})),
    "T23": (frozenset({"created", "sprint_failed", "links_failed"}), frozenset({"rest_status"})),
    "T24": (frozenset({"links_failed"}), frozenset({"unchanged"})),
    "T25": (frozenset({"links_failed"}), frozenset({"unknown"})),
    "T26": (frozenset({"links_failed"}), frozenset({"unchanged"})),
}

# The Gate table row of ``links_failed`` (owner: the #50 code PR): create, create --again,
# create --sprint S, draft --continue, discard (the cells as the interface writes them).
PENDING_GATE_ROW: dict[str, tuple[str, str, str, str, str]] = {
    "links_failed": (
        "link-only run (the stored links)",
        "new generation, full create",
        "sprint-only run",
        "exit 20 `already_created`",
        "allowed",
    ),
}

# The documented ``code`` set of a ``failed`` outcome record of a ``link_add`` (interface.md, Link
# step, Failures). ``not_sent`` is the only code of a call that was never started; every other code
# answers a ``link add --yes`` call that was sent. Owner: the #50 code PR (``audit.FAILED_CODES``).
LINK_ADD_FAILED_CODES = frozenset(
    {
        "vetoed",
        "lower_failed",
        "escalated",
        "ambiguous",
        "blocked",
        "internal",
        "tool_missing",
        "stale_ticket",
        "link_invalid",
        "not_found",
        "not_sent",
    }
)
LINK_ADD_NEVER_SENT_CODES = frozenset({"not_sent"})

# Ticketctl's published link interface (docs/interface.md `link add|remove KEY` and the plan
# object, ticketctl 0.42.2, the release PINS.json names). tests/test_sibling_contracts.py reads
# these as facts.
TICKETCTL_LINK_MINIMUM = (
    "0.37.0"  # the first release with `link add|remove` (design entry D-41 upstream)
)
TICKETCTL_LINK_OPTIONS = ("--type", "--direction", "--other")  # all three required, no default
TICKETCTL_LINK_DIRECTIONS = ("inward", "outward")
TICKETCTL_LINK_HOOKS = ("pre-link", "post-link")
TICKETCTL_LINK_ACTIONS = ("link_add", "link_remove")  # the plan's `action` values
TICKETCTL_LINK_STEP_KINDS = ("add_link", "remove_link")
# the exits a link command can end with, as ticketctl states them for the link commands
TICKETCTL_LINK_EXITS = {
    22: "invalid_value (an unknown or ambiguous type with details.candidates, a link to itself)",
    12: "provider_changed (an unreadable link list, nothing sent), rejected, forbidden",
    10: "not_found",
}

# Golden files for the code change to promote (fixtures here are hand-written; they need runtime
# output to become goldens): fixture path under tests/fixtures/links -> the golden it becomes.
GOLDENS_FOR_THE_CODE_CHANGE: dict[str, str] = {
    "cli/create/dry-run-links.json": "tests/golden/cli/create/dry-run-links.json",
    "cli/create/write-created-links.json": "tests/golden/cli/create/write-created-links.json",
    "cli/create/write-links-partial.json": "tests/golden/cli/create/write-links-partial.json",
    "cli/create/links-only-done.json": "tests/golden/cli/create/links-only-done.json",
    "cli/show/links-failed.json": "tests/golden/cli/show/links-failed.json",
    "cli/list/links-failed.json": "tests/golden/cli/list/links-failed.json",
    "hooks/post-create/links-done.json": "tests/golden/hooks/post-create/links-done.json",
    "hooks/post-create/links-partial.json": "tests/golden/hooks/post-create/links-partial.json",
    "records/audit/attempted-link-add.json": "tests/golden/records/audit/attempted-link-add.json",
    "records/audit/outcome-link-add-done.json": (
        "tests/golden/records/audit/outcome-link-add-done.json"
    ),
    "records/audit/outcome-link-add-failed.json": (
        "tests/golden/records/audit/outcome-link-add-failed.json"
    ),
    "records/audit/outcome-link-add-unknown.json": (
        "tests/golden/records/audit/outcome-link-add-unknown.json"
    ),
    # the artifact has no golden kind: the code change moves it into the artifact tests
    "artifact/links.json": "no golden",
}
