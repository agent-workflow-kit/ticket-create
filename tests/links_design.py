"""Facts of the link design (D-38, issue #50) that the tests read.

The design change wrote the interface, the schemas and the pins; the code change (stage 7) removed
the pending sets this module held (words, transition rows, the Gate row) because the code now
implements them. What stays is data about ticketctl's published link interface and the map of the
fixtures that became goldens. Nothing here is imported by ``src/``.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "links"

# Everything the design added is implemented: the words of the closed enums live in the code
# (``drafts``, ``audit``, ``records``), the transition rows T20 to T26 in ``transitions.TABLE``, the
# Gate row in ``gate._TABLE`` and the failed codes in ``audit.LINK_ADD_FAILED_CODES``, and the
# tests compare each with the interface and the schemas. Nothing is pending any more.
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
