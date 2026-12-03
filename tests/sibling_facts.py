"""Pinned facts about the sibling tools that no pinned schema carries.

Each constant copies a fact from a sibling's published interface document at the version named in
its comment (the versions are in ``tests/schemas/PINS.json``). Nothing here is imported from a
sibling. When a sibling changes one of these facts, change the constant to the new text, say which
document and version it now comes from, and let the tests of ``test_sibling_contracts.py`` show
what ticket-create must change. See ``docs/contracts.md``.
"""

from __future__ import annotations

# --- ticketctl 0.42.2, docs/interface.md ------------------------------------------------------

# "Global flags": the ones ticket-create can send.
TICKETCTL_GLOBAL_FLAGS = frozenset(
    {
        "--json", "--config", "--site", "--dry-run", "--yes", "--expect-plan", "--actor",
        "--decision-id", "--override-escalation",
    }
)  # fmt: skip

# Each command's own flags ("create", "search", "get", "sprints", "sprint add", "validate").
TICKETCTL_COMMAND_FLAGS: dict[str, frozenset[str]] = {
    "create": frozenset(
        {
            "--project",
            "--type",
            "--title-file",
            "--body-file",
            "--parent",
            "--assign",
            "--label",
            "--set",
            "--dedupe-key",
        }
    ),  # fmt: skip
    "search": frozenset({"--project", "--status-category", "--text-file", "--limit", "--fields"}),
    "get": frozenset({"--fields"}),
    "sprints list": frozenset({"--project", "--state", "--board", "--limit"}),
    "sprints show": frozenset(),
    "sprint add": frozenset({"--sprint", "--board"}),
    "link add": frozenset({"--type", "--direction", "--other"}),
    "sites resolve": frozenset(),
    "validate": frozenset({"--probe"}),
}

# "Exit codes": the exits ticketctl documents (130 is an interrupt with no envelope).
TICKETCTL_EXITS = frozenset({0, 1, 2, 10, 11, 12, 13, 20, 21, 22, 130})

# "Identifiers": the decision id and dedupe key grammar, and the actor grammar.
TICKETCTL_DEDUPE_KEY = r"[A-Za-z0-9._:@/-]{1,128}"
TICKETCTL_ACTOR = r"(human|auto):[A-Za-z0-9._@-]{1,64}"

# "Human actions": --yes always needs --expect-plan (exit 2 yes_requires_expect_plan), and with
# create also --dedupe-key (exit 2 dedupe_key_required); --dry-run skips both checks.

# "Human actions": --decision-id values are caller-supplied and advisory; more than 16 of them
# exit 2 `invalid_argument`.
TICKETCTL_DECISION_IDS_MAX = 16

# "Human actions": `--override-escalation[=ticketctl]` is human-only (an `auto:` actor exits 2
# `human_only`).
TICKETCTL_OVERRIDE_ESCALATION_HUMAN_ONLY = True

# "Exit codes": the reasons (or codes) each exit carries that the Lower tool exits table names.
TICKETCTL_EXIT_REASONS: dict[int, frozenset[str]] = {
    1: frozenset({"audit_failed", "hooks_unavailable"}),
    2: frozenset({
        "human_only", "yes_requires_expect_plan", "dedupe_key_required", "stdin_conflict",
        "invalid_combination", "missing_option", "invalid_argument",
    }),
    12: frozenset({
        "auth_required", "bad_credentials", "forbidden", "rejected", "unavailable", "timeout",
        "outcome_unknown", "rate_limited", "provider_changed", "partial", "lookup_incomplete",
    }),
    13: frozenset({"confirmation_required", "escalated"}),
    20: frozenset({
        "stale_ticket", "precondition_failed", "no_such_transition", "sprint_closed",
        "already_exists", "declined", "read_only", "not_ticketctl_comment",
        "restricted_comment", "human_comment",
    }),
    21: frozenset({
        "ambiguous_site", "ambiguous_field", "ambiguous_transition", "ambiguous_board",
        "ambiguous_sprint",
    }),
}  # fmt: skip

# The exits the Lower tool exits table of docs/interface.md names for ticketctl (a subset of the
# exits above: 130 is only an interrupt and has no row of its own).
TICKETCTL_LOWER_TABLE_EXITS = frozenset({0, 1, 2, 10, 11, 12, 13, 20, 21, 22})

# "Config": the default whole-command timeout, in seconds ("timeout: 120s"); it excludes the
# confirmation prompt and pre hooks.
TICKETCTL_DEFAULT_DEADLINE_S = 120

# --- agent-spawn 0.38.3, docs/interface.md ----------------------------------------------------

# "Launch flags" and "Global flags": every flag `launch` accepts that ticket-create may pass.
AGENT_SPAWN_LAUNCH_FLAGS = frozenset(
    {
        "--kind", "--mode", "--skill", "--plugin-dir", "--model", "--timeout",
        "--permission-profile", "--sandbox", "--setting-sources", "--env-allowlist-only",
        "--implicit-done", "--no-implicit-done", "--prompt-file", "--input-file", "--repo",
        "--worktree", "--cwd", "--placement", "--term-placement", "--label", "--promote",
        "--no-promote", "--wait",
        "--wait-timeout", "--result-file", "--dry-run", "--json", "--actor", "--decision-id",
        "--ephemeral", "--override-escalation",
    }
)  # fmt: skip

# "resume" and "Resume order" step 1: what `resume` accepts of those, and what it refuses.
AGENT_SPAWN_RESUME_FLAGS = frozenset(
    {
        "--mode", "--placement", "--term-placement", "--prompt-file", "--input-file", "--model",
        "--timeout",
        "--permission-profile", "--sandbox", "--setting-sources", "--env-allowlist-only",
        "--plugin-dir", "--implicit-done", "--no-implicit-done", "--promote", "--no-promote",
        "--wait", "--wait-timeout", "--result-file", "--dry-run", "--json", "--actor",
        "--decision-id", "--label", "--kind", "--skill", "--override-escalation",
    }
)  # fmt: skip
AGENT_SPAWN_RESUME_REFUSED_FLAGS = frozenset(
    {
        "--repo", "--worktree", "--branch", "--base", "--ref", "--detach", "--worktree-name",
        "--no-bootstrap", "--copy-env", "--ephemeral",
    }
)  # fmt: skip

# "Global flags": --actor and --decision-id grammars; at most 32 decision ids.
AGENT_SPAWN_ACTOR = r"(human|auto):[A-Za-z0-9._@-]{1,64}"
AGENT_SPAWN_DECISION_ID = r"[A-Za-z0-9._:@/-]{1,128}"
AGENT_SPAWN_DECISION_IDS_MAX = 32

# "Names", "Labels": a label is key=value, split at the first "="; the key and value grammars,
# at most 64 pairs per agent; the keys `agent` and `kind` are reserved (exit 2).
AGENT_SPAWN_LABEL_KEY = r"[a-z0-9][a-z0-9_.-]{0,63}"
AGENT_SPAWN_LABEL_VALUE = r"[A-Za-z0-9._:/#@+=,-]{0,256}"
AGENT_SPAWN_LABEL_VALUE_MAX = 256  # "Names", "Labels": a value is 0 to 256 characters
AGENT_SPAWN_RESERVED_LABEL_KEYS = frozenset({"agent", "kind"})

# "Teardown": exit codes (0 removed; 10 no such or already torn down agent).
AGENT_SPAWN_TEARDOWN_EXITS = frozenset({0, 1, 2, 10, 11, 12, 13, 20, 21})

# "Result file": `--result-file` is written atomically with mode 0600.
AGENT_SPAWN_RESULT_FILE_MODE = 0o600

# "Launch order" (tool resolution): `wtctl` is needed whenever the records of a cwd are, which is
# every launch whose cwd is real, also with `--worktree none`; only `--cwd session-dir` avoids it.
AGENT_SPAWN_WTCTL_NOT_NEEDED_FOR_CWD = "session-dir"

# "Exit codes": the codes of a run's outcome for waiting commands.
AGENT_SPAWN_OUTCOME_EXITS = frozenset({0, 13, 14, 15, 16, 17, 18})

# --- claude-session 0.45.4 -------------------------------------------------------------------

# config.example.yaml, `kinds.draft-ticket` (a built-in kind).
CLAUDE_SESSION_DRAFT_TICKET_KIND = {
    "permission_profile": "default",
    "sandbox": "off",
    "reads_third_party": False,
    "implicit_done": True,
    "setting_sources": ["user", "project", "local"],
    "mcp": "inherit",
    "cwd": "caller",
    "auto_exit": True,
    "notes_context": True,
    "timeout": "60m",
}

# config.example.yaml and interface "Config": top-level defaults.
CLAUDE_SESSION_SECRET_ENV_DEFAULT: list[str] = []  # nothing is stripped until the user names it
CLAUDE_SESSION_NOTES_CONTEXT_CMD = ["memoctl", "context"]
CLAUDE_SESSION_NOTES_CONTEXT_SOURCES = ["startup"]
# "notes_context_cmd": `--repo=<id>` (omitted without a repo) and one `--label=<key>=<value>`
# per session label are appended to the command.

# "Launch flags": --env-allow cannot unlock secret_env; --env-allowlist-only replaces the kind's
# env.allow and turns env inheritance off. Per-call --implicit-done/--no-implicit-done need
# claude-session 0.43.0 (CHANGELOG v0.43.0).
CLAUDE_SESSION_ENV_NAME = r"[A-Za-z_][A-Za-z0-9_]*"  # "Launch flags": --env-allowlist-only names
CLAUDE_SESSION_IMPLICIT_DONE_FLAG_SINCE = (0, 43, 0)

# --- memoctl 0.29.2, docs/interface.md -------------------------------------------------------

# "Identifiers and grammars": the repo id grammar (claude-session's), at most 255 characters
# (add refuses longer; context answers exit 10 for one), and the label grammar (agent-spawn's).
MEMOCTL_REPO = r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?(/(?!\.\.?(/|$))[A-Za-z0-9._-]+)+"
MEMOCTL_REPO_MAX = 255
MEMOCTL_LABEL_KEY = AGENT_SPAWN_LABEL_KEY
MEMOCTL_LABEL_VALUE = AGENT_SPAWN_LABEL_VALUE

# "context": `memoctl context --repo=<repo-id> [--label=<k=v>]... [--fence] [--json]`, the command
# claude-session runs at session start; the space-separated forms are accepted too; exit 10 with
# empty text when there is nothing to show.

# --- first releases of what ticket-create uses (each sibling's CHANGELOG.md at the pinned version)

TICKETCTL_SINCE = {
    "create": (0, 30, 0),
    "sprint add": (0, 27, 0),
    "get": (0, 17, 0),
    "sprints": (0, 18, 0),
    "search": (0, 16, 0),
    "sites resolve": (0, 10, 0),
    "validate --probe": (0, 13, 0),
}
AGENT_SPAWN_SINCE = {
    "--no-implicit-done": (0, 34, 0),
    "--placement here": (0, 25, 0),
    "--placement window and --term-placement": (0, 22, 0),
    "list and show and labels": (0, 16, 0),
    "wait and result files": (0, 14, 0),
}

# memoctl 0.29.2, "Config": the default `context.author_kinds`, whose notes `context` may show.
MEMOCTL_DEFAULT_AUTHOR_KINDS = ["implement", "draft-ticket", "audit", "improve"]
