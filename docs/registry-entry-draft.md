# Draft: interface registry entry for ticket-create

Status: DRAFT FOR THE MAINTAINER. This file is not read by any tool and is not part of the interface. The real registry is `../awkit-docs/interface-registry.md`, a maintainer-local path in a sibling checkout outside this repository (it does not resolve in a clone), and it was not edited. `DATE` in the row text is a placeholder to fill at release. Copy the row below into the ticket-create row of that file when 0.1.0 is released, set the version to the released one, and delete this file afterwards (or keep it until the copy is made). Every code listed here was checked against `docs/interface.md`, `schemas/` and `src/ticket_create/` on the day of writing; the findings are at the end.

## Row text

Layer L2, status "implemented (release 0.1.0, DATE)", interface link `../ticket-create/docs/interface.md`, upstream callers none.

Commands: `draft` (`--idea`, `--idea-file`, `--project`, `--type`, `--parent`, `--repo`, `--site`, `--ticket-label`, `--mode interactive|headless`, `--skill`, `--model`, `--timeout`, `--continue` (adopts a finished unattended run, resumes the parked session when it can, else restarts from the stored artifact, else exit 20 `draft_not_resumable`; a live session is exit 20 `live`), `--no-review` (without it an interactive run on a terminal offers the review, never with `--json` or `--result-file`), `--dry-run`, `--result-file`), `create DRAFT_ID` (`--type`, `--project`, `--parent`, `--assign`, `--ticket-label`, `--set NAME=VALUE|@FILE`, `--sprint`, `--board`, `--site`, `--again`, `--dry-run`, `--result-file`; no `--yes`: it always asks a human and without `/dev/tty` exits 13; a sprint-only run on a created draft asks its own question; `accept` on an existing ticket is a read; while any model-written item is cut from the screen `y` is refused until the `v` viewer has shown it), `list` (`--status` including `orphan`, `--origin`, `--all`, `--limit`, `--no-agents`), `show` (`--body`, `--field`), `discard` (`--yes`), `prune` (`--dry-run`), `validate` (`--probe`), `export` (`--audit` or `--log`, `--after-seq`). Global flags: `--json`, `--config`, `--verbose`, `--quiet`, `--version`, `--actor`, `--decision-id`.

Hooks: `pre-draft`, `post-draft`, `post-create` (payload schemas in `schemas/hooks/`; payloads carry ids, enums, counts, sizes and hashes, never model text; `pre-draft` exit 11 vetoes and 13 escalates).

Drafts: status `drafting`, `ready`, `failed`, `abandoned`, `created`, `sprint_failed`, `unknown` (list adds the presented status `orphan`), a normative transition table T1 to T19, a gate that runs before the lease (a live draft is exit 20), a sticky `origin`, a generation counter for the dedupe key (`ticket-create:<draft_id>` for generation 0, `ticket-create:<draft_id>:<g>` after). `create` calls `ticketctl create --yes --expect-plan` itself (with `--override-escalation=ticketctl` only after a second human answer to a hook escalation) and `ticketctl sprint add --yes`, so the draft session never reaches ticketctl.

Schemas (`schemas/`): `artifact.json` (the `draft.json` the skill writes), `config.json`, `defs.json`, `log.json`, `audit.json`, `cli/{draft,create,list,show,discard,prune,validate,export,error}.json` and `hooks/{pre-draft,post-draft,post-create}.json`. `log.jsonl` and `audit.jsonl` are public append-only files with a per-file `seq`; neither holds a title, body, note or model text.

Exit codes: 0; 1 `internal` (reason `input_changed` or null); 2 `usage` (reasons `stdin_conflict`, `invalid_combination`, `missing_seed`, `human_only`, `invalid_argument`, `missing_option`, `no_terminal`) and `invalid_config`; 10 `draft_not_found`; 11 `vetoed`; 12 `tool_missing`, `tool_too_old`, `skill_not_found`, `unavailable` (reason `locked` or null), `lower_failed`, `outcome_unknown`, `partial`, `schema_newer`; 13 `needs_human` (no human present, or the session asked for one) and `escalated` (a hook asked for review); 14 to 18 `session_exited_unreported`, `session_killed`, `session_timeout`, `session_lost`, `session_failed`; 20 `refused` (reasons `declined`, `draft_not_ready`, `draft_not_resumable`, `already_created`, `live`, `sprint_closed`, `no_sprint`, `attempt_recorded`, `retained`); 21 `ambiguous_draft`, `ambiguous`; 22 `artifact_missing`, `artifact_invalid`, `invalid_ticket_input`, `missing_required_fields`; 129, 130, 143 signals.

Config: `~/.config/ticket-create/config.yaml` with `config.d/*.yaml`; env prefix `TICKET_CREATE_` read only for `mode`, `model`, `timeout`, `duplicates.*` and `retention.*`; key `credential_env` (names removed from the environment of hooks and the editor; `validate` warns while empty); per-repo overrides only for `skill`, `templates`, `sandbox`, `setting_sources`, `env_allowlist`, `plugin_dirs`, `permission_profile`, `cwd` and `model`. State under `~/.local/state/ticket-create/`.

Dependencies: ticketctl (binding A, the only writer, minimum 0.30.0) and agent-spawn (binding A, minimum 0.34.0); claude-session pinned at 0.45.0 through agent-spawn; wtctl needed by agent-spawn; memoctl only through claude-session's `notes_context`. The bundled Claude Code plugin `ticket-create` (`plugin/`) carries the skill `ticket-create:draft-ticket` and the permission profile.

## Closed codes added during implementation

These are the words that implementation added to the interface after the 0.1.0-design row. The first three groups are in `schemas/defs.json` or `schemas/cli/validate.json`; the log groups are fixed words that `schemas/log.json` only limits by pattern (`^[a-z][a-z0-9_]{0,63}$`).

- Result warning codes (enum in `defs.json`): `teardown_failed` (from `draft`; the message names `agent-spawn teardown AGENT_ID`) and `version_unreadable` (from `validate`, `draft` and `draft --continue`: a sibling printed `0.0.0` and was not compared). `skill_unchecked`, `profile_missing_deny`, `credential_env_empty` and `mcp_inherited` were already in the design.
- `validate` check code `template_invalid` (the `templates` check; never an error code) and the check codes `skill_not_found`, `probe_problems` and the lower codes listed in the interface.
- `draft_state` log reasons: `create_started` (T10), `created` (T11), `create_failed` (T12, T13), `accepted` (T15), `sprint_done` and `sprint_failed` (T17 and the sprint step), `draft_started` (T1), `draft_continued` (T3), `draft_continue_restored` (the undo of T3), and `done` or the closed error code of a run's outcome.
- `lower_call` log `call` values: `create`, `sprint_add`, `kind_check`, `launch`, `resume`, `teardown`.
- `warning` log codes (log only, never in a result's `warnings`): `attempt_not_resolved`, `audit_outcome_failed`, `lease_hold_failed`, `sprint_step_not_recorded` and `finish_<part>` with `<part>` one of `delete_workdir`, `close_records`, `post_create`, `release_lease`, `wait_hooks`, `close_terminal`, `close_store` (written as `finish_<part>_failed`).
- `audit.jsonl` `result.code` of a `failed` `create` record: `vetoed`, `lower_failed`, `escalated`, `already_exists`, `ambiguous`, `blocked`, `internal`, `tool_missing`, `not_sent`. Of a `failed` `sprint_add` record: `vetoed`, `lower_failed`, `escalated`, `ambiguous`, `blocked`, `internal`, `tool_missing`, `sprint_closed`, `stale_ticket`, `not_sent`. An `unknown` record has no code.

## Verification against the repository

Checked: every code above appears in `src/ticket_create/` and, where the schema lists one, in `schemas/`. Findings:

- Correct as proposed: `teardown_failed`, `version_unreadable` (result warnings, in the `defs.json` enum); `template_invalid` (a `validate` check code in `validate.py`, in no error list); the log reasons `create_started`, `created`, `create_failed`, `accepted`, `draft_continue_restored`; the log warnings `attempt_not_resolved`, `audit_outcome_failed`, `lease_hold_failed`, `sprint_step_not_recorded`, `finish_<part>_failed`; the lower_call values `resume` and `sprint_add`.
- `sprint_done` has no literal in the source: the sprint step logs the reason `sprint_<step>` and `<step>` is `done` or `failed`, so `sprint_done` and `sprint_failed` are both real.
- Missing from the first list and added here (and to `docs/interface.md` in the same change): the log reasons `draft_started`, `draft_continued` and `done` or the outcome's error code; the lower_call values `kind_check`, `launch` and `teardown`; the `sprint_add` failed codes `sprint_closed` and `stale_ticket`.
- `stale_ticket` is a sprint-step audit code only: for `create` it falls under `lower_failed` (T13), as the interface says. `sprint_closed` is likewise a sprint-step code (and the exit 20 reason of the same name).
- `schemas/log.json` and `schemas/audit.json` do not enumerate any of the log reasons or failed codes (pattern only); the interface and the tests are the authority for the word lists.

## Links release (designed in D-38, stage 7 of the plan)

Not implemented yet; the words below are in `docs/interface.md` and `schemas/` and become part of the registry row when the links release ships.

- Command: `create` gains `--link TYPE:DIRECTION:KEY` (repeatable, `--link ''` drops the links that are not done). The artifact gains the optional key `links` (at most 5 of `{type, direction, other}`).
- Status `links_failed` (list adds nothing else), transitions T20 to T26 and a Gate row; override name `links`; artifact failure detail `link`; warning code `link_cross_project`; error `details.step` values `link_dry_run` and `link_add`; the `blocked` reason `link_not_found`.
- Audit action `link_add` with the input `link` (`n`, `direction`, `other`, `type_sha256`); its `failed` codes are those of `sprint_add` without `sprint_closed`, plus `link_invalid` and `not_found`. Log `lower_call` value `link_add`, `draft_state` reasons `links_done` and `links_failed`, log warning `link_step_not_recorded`.
- Hook `post-create` payload gains `link_step` and `link_counts`.
- Dependency: ticketctl 0.37.0 for a draft that holds links (the table minimum stays 0.30.0). State database migration 4.

## Browse picker (1.x, D-41, stage 8)

Words in `docs/interface.md` and `schemas/`; they join the registry row when the picker ships.

- Command: `browse [--focus DRAFT_ID] [--result-file PATH]`, the optional TUI (Textual, the `tui` extra, `textual>=8,<9`; every action is an existing command run as a child; `create` keeps its own review screen and its own yes). Keys: `q`, `?`, `r`, `/`, `f`, `a`, `enter`, `b`, `c`, `o`, `x`, `p`, `P`.
- Schema `cli/browse.json`: `{"intent": "create" | "continue" | "back", "selected": [DRAFT_ID]}`, written only with `--result-file` and never for an error or a signal exit.
- Exit 2 reasons `tui_missing` (no Textual) and `no_terminal` (no terminal), both before anything is written.
