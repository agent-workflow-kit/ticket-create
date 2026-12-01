# ticket-create: interface

Status: 0.1.0-design (2026-11-19). This document is the single normative source for ticket-create's rules. `design.md`, the README and the architecture link to its headings and never restate its tables. Section references (architecture §N, design guide §N) point to `../awkit-docs/architecture.md` and `../awkit-docs/design-guide.md`.

ticket-create drafts a ticket with an interactive Claude session and creates it after a human confirmation. `draft` launches a session of kind `draft-ticket` in the current terminal through agent-spawn, validates the artifact the session reports and stores it as a draft. `create` shows the draft on a review screen, lets the human edit it, and after one explicit yes writes it through ticketctl. It is a skill wrapper in layer 2 (architecture §5.2) and works without the harness.

## Overview

- **Draft.** One stored record per ticket under preparation, with a `draft_id` that ticket-create generates before the session starts. It holds the validated artifact, the human's overrides, the session's agent id and the history of create attempts. Everything a retry needs is in the draft.
- **Seed.** Optional text (`--idea`, `--idea-file`) and fixed fields (`--project`, `--type`, `--parent`, `--repo`, `--site`, `--ticket-label`) given to `draft`. Seed text is untrusted and fenced in the prompt. Fixed fields are trusted facts. The stored draft keeps the fixed value: when the artifact's `type` or `parent` differs, or an artifact omits a fixed ticket label, the artifact's value is dropped, the warning `fixed_field_changed` is stored with the dropped value, and the screen shows it as a suggestion. The human adopts it with `create --type`, `--parent` or `--ticket-label`. Ticket labels: the stored list is the fixed list plus the artifact's other labels.
- **Run token.** A fresh random 128-bit value (32 lowercase hex characters) generated for every session run, including a continuation, and stated in the prompt outside the fence. The artifact echoes the token of the newest prompt. It binds an artifact to the run that was launched for it.
- **Origin.** `headless` when any run of the draft was headless, else `interactive`. It is set at T1 to the mode of the first run, can change from `interactive` to `headless` when a later run is headless (T3 writes it before a headless launch; an adopted run counts with the mode its own record states, never the current call's `--mode`), and never changes back. The review screen always shows it.
- **Attempt.** One call of `ticketctl create --yes` with its dedupe key, plan hash and outcome, recorded in the draft. The sprint step is not an attempt.
- **Review screen.** The screen `create` shows before the one confirmation (see Review screen).
- **Human present.** Exactly when `/dev/tty` opens for reading and writing. No other test is used (see Prompt and terminal rules).

ticket-create never lets the draft session reach ticketctl through its own call: the session's launch environment holds no ticketctl credential and its permission profile denies ticketctl. This is guidance for a cooperative session, not a boundary against a shell profile that exports the token again, an MCP connector, or a human who approves a tool call (see Residual risks); ticket-create itself is the only process that runs `ticketctl create` and `ticketctl sprint add`.

## Commands

```text
ticket-create draft [--idea TEXT | --idea-file F|-] [--project P] [--type T] [--parent KEY] [--repo R] [--site S] [--ticket-label L]... [--mode interactive|headless] [--skill NAME] [--model M] [--timeout D] [--continue DRAFT_ID] [--no-review] [--dry-run] [--result-file PATH]
ticket-create create DRAFT_ID [--type T] [--project P] [--parent KEY] [--assign me|none|ACCOUNT] [--ticket-label L]... [--set NAME=VALUE|@FILE]... [--sprint open|next|ID] [--board B] [--site S] [--again] [--dry-run] [--result-file PATH]
ticket-create list [--status S]... [--origin interactive|headless] [--all] [--limit N] [--no-agents]
ticket-create show DRAFT_ID [--body] [--field NAME]
ticket-create discard DRAFT_ID... [--yes]
ticket-create prune [--dry-run]
ticket-create validate [--probe]
ticket-create export (--audit | --log) [--after-seq N]
```

A `DRAFT_ID` is the full 32 hex characters or any unique prefix of at least 6 characters; a shorter prefix exits 2 `invalid_argument`, no match exits 10, and several matches exit 21 `ambiguous_draft` with `details.candidates`. `export` needs exactly one of `--audit` and `--log` (else exit 2 `missing_option`).

Flag grammars: `--project` `^[A-Z][A-Z0-9_]*$`; `--repo` a claude-session repo id (`host/<full project path>`: lowercase host, a non-default port only, then the path); `--type` the type rule of the Slot contract; `--site` `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`; `--assign` `me`, `none` or `^[A-Za-z0-9][A-Za-z0-9:_.-]{0,127}$`; `--sprint` `open`, `next` or `^[0-9]{1,18}$`; `--board` an id or a name of 1 to 128 characters with no control characters; `--ticket-label` the artifact label grammar, and `--ticket-label ''` clears the list. A value that does not match exits 2 `invalid_argument`.

### Global flags

`--json`, `--config PATH`, `--verbose`, `--quiet`, `--version`, `--actor STRING` (grammar `^(human|auto):[A-Za-z0-9._@-]{1,64}$`; the default is `human:<user>` when a human is present, else `auto:unknown`, where `<user>` is `me.name` normalized to the actor grammar: disallowed characters become `_` and the name is cut to 64 characters) and `--decision-id ID` (repeatable, recorded in the audit and forwarded to every ticketctl write and every agent-spawn launch and resume). `--yes` exists only on `discard` (see below). There is no `--yes` on `create`: nothing makes ticket creation skip the human's answer. `create` exits 2 `human_only` with an `auto:` actor when a human is present (not with `--dry-run`, which builds its plan as `human:<user>`); without a human the exit is 13 `needs_human` first. A global flag may be given before and after the command; for `--config` and `--actor` two different values in the two positions exit 2 `invalid_combination` (equal values are fine).

With `--json`, exit 0 prints the result object; an exit that adopted a run or built a plan prints that one document, the result object with the error as its `error` member; other failures print the envelope of Output by exit code and error envelope. `--result-file PATH` (on `draft` and `create`) holds the same document, written atomically with mode 0600, whatever the exit code (except the signal exits 129, 130 and 143 of `draft` and of `create`, which print and write nothing, even after the draft was stored; a `create` that a signal reaches after a write may have landed exits with the write's own result and prints it), replacing an existing file; a write failure is a warning on stderr and never changes the exit code. It exists for callers whose terminal the interactive session occupies. The member names of the result objects are those of `schemas/cli/`. Every string in a `--json` document and in the result file passes the sanitizer, and `--json` output is ASCII-only JSON (non-ASCII characters are escaped).

### draft

Runs the Draft order. `--idea TEXT` is a convenience for a short trusted note by a human; its value is treated as untrusted like the file form. `--idea-file F` reads a regular file; `-` reads stdin and is accepted only with `--mode headless` (an interactive session needs stdin for the terminal, so `-` with interactive exits 2 `stdin_conflict`). It is read in Prepare, before the row exists: stdin that is a terminal exits 2 `invalid_argument`; at most 1 MiB plus one byte are read (more exits 2 `invalid_argument`), with a read timeout of 30 seconds (exit 2 `invalid_argument`); the bytes then pass the reader's UTF-8 rules.

`--idea TEXT` shares the 1 MiB cap with the file forms (more exits 2 `invalid_argument`) and a lone surrogate in it exits 2 `invalid_argument`; it is not checked for a byte order mark (argv cannot sensibly carry one). A seed that is blank after stripping whitespace, from any of the three sources, counts as not given: it is the same as no seed for the headless check, and the prompt has no `seed` block.

An interactive draft needs a terminal on stdin and stdout (agent-spawn's `--placement here` rule). `--json` on stdout would follow the session's screen, so an interactive caller that wants machine output passes `--result-file`. A headless draft needs a seed (`--idea` or `--idea-file`) and runs with no terminal.

`--continue DRAFT_ID` follows the Continue order. It is accepted for drafts in `drafting` (an orphan), `ready`, `failed` and `abandoned` (see the Gate table).

`--no-review` stops after the draft is stored. Without it, an interactive-mode run that reached `ready` on a terminal, when neither `--json` nor `--result-file` is given, runs `post-draft`, releases its lease, and then asks `Review and create now? [y/N]` (the same `/dev/tty` rules as the confirmation prompt); on yes it runs the `create` flow as a new call for that draft and the process exits with that call's code. A declined offer exits 0. A headless-mode run never asks, whatever the terminal.

`--dry-run` writes no row and takes no lease, runs no hook, needs no terminal, runs the read-only prefetch, writes the prompt file under `prompts/` and deletes it, and runs the kind check; it prints the plan (site, project, repo, skill, kind check result, prefetch counts, prompt size, session settings) with an in-memory `draft_id` and launches nothing.

The result of `draft` is `{draft, session, dry_run, plan, warnings}` (`schemas/cli/draft.json`). `session` carries `agent_id`, `phase`, `outcome`, `end_reason` and `first_working_at` of the run (null for a dry run and for an error before a session existed). A run that ends in `failed`, `abandoned` or a stored artifact with a failure prints this object with the error as its `error` member (exits 13 to 18 and 22) and names `draft --continue DRAFT_ID` in the message; an interactive exit 14 before the session worked names the skill. An error before a session exists prints the envelope only, with no `draft_id` (the row of a new draft is gone), except when its teardown failed and the row was kept as `failed`, which prints the object. A launch whose run could not be read, or whose agent could not be found afterwards, exits 12 `lower_failed` with `draft_id` set and leaves the draft `drafting` (an orphan; the audit gets an `unknown` record and a signal that arrived is honored after that). The kind check of `--dry-run` is planned as a headless launch whatever the mode, so it needs no terminal; when it fails the call exits as the real one would and prints the plan with `kind_check.ok` false and the error. Warnings in the result are the sibling, skill and prefetch warnings of Prepare, `mcp_inherited` from the kind check, `teardown_failed` (the agent's teardown after a stored artifact failed; the message names `agent-spawn teardown AGENT_ID`) and, after a stored artifact, one `duplicate_candidates` per hit of the post-draft search. A signal that arrives after the launch started is stored first (the outcome rules apply to the run), then the call exits 130, 129 or 143 and prints nothing; every `finally` has run by then (prompt, result and template files, the lease, the terminal). Every `--decision-id` is passed to the launch.

### create

Runs the Create order. It is the only command that writes to the ticket system. Flags override the stored draft: they are applied in memory and saved to the draft (see Draft record and statuses) only by a call that reaches the prompt with a human present; they are shown on the review screen as `overridden`, and `--dry-run` saves nothing. `--ticket-label` given on `create` replaces the draft's label list; `--type`, `--parent` and `--ticket-label` are also how the human adopts a suggestion shown on the screen. `--set NAME=VALUE|@FILE` takes a field name that follows the artifact `fields` grammar and reserved-name list, matched case-insensitively against the stored field names and ticketctl's logical names; a name that violates them exits 2 `invalid_argument` (`epic` is reserved like the dedicated keys, because ticketctl's logical name `epic` sets the parent). An inline value is a string. A `@FILE` value is read by the reader as UTF-8 text (cap `limits.artifact_bytes`); when the stored field is an array, or the file holds a JSON array of at most 50 strings and the field is new, it is an array of strings, else a string. `--set NAME=` removes the field from the draft; a name given twice takes its last value; a draft holds at most 20 fields, and a value that fails the field rules or a file that cannot be read exits 2 `invalid_argument` without repeating the value. A flag whose value equals the stored one is no override (it is not listed and saves nothing). `--ticket-label` values replace the list, each label once, and `''` alone clears it. `--sprint` and `--board` save the selector and the board only (the Sprint step resolves them); `--board` with no sprint, given or stored, exits 2 `invalid_combination`. `--again` starts a new generation (see Dedupe key and attempts).

`--dry-run` runs everything up to the human prompt with no terminal needed: it prints the screen's facts (the resolved plan with the plan hash, the screen state, warnings, required fields) and exits 0 for the `ready` and `already_created` states (the state is in the result) and 22 for `blocked`. The text output is a `state:` line, the fact rows of the review screen at 80 columns, the reason and closed hint of a blocked state and one `duplicate:` line per hit; for exit 22 it is printed before the error line, and with `--json` the document carries the error as its `error` member. `--quiet` hides the text (also the facts printed before the error line of a blocked state; the error line itself stays), and the reason is shown on one line whatever line breaks the provider's text holds. It takes no lease, saves nothing and runs the plan call as `human:<user>` (the caller's `human:` actor when given, else `me.name`), whatever the caller's actor.

### list and show

`list` prints drafts newest first. By default it hides `created` drafts; `--all` shows them. `--status` filters (repeatable; `orphan` selects the `drafting` rows that `list` shows as `orphan`). Rows carry `failure`, `updated_at` and `agent` (`live`, `parked`, `none` or `unknown`, found as in Gate; `unknown` when the lookup fails or two agents carry the draft's label; null with `--no-agents`, which makes the command offline). A `drafting` row that no process holds the lease of and that has no live agent (found, not `unknown`) is shown as `orphan`; with `unknown` it stays `drafting`. There is no `discarded` status (`discard` deletes). `--limit` is 1 to 500 (default 100) and counts rows after every filter. Rows are ordered by `created_at`, newest first; rows with the same `created_at` are ordered by draft id, descending. `--status` given at all lists exactly the statuses named, so `--status created` shows `created` drafts without `--all`. With `--no-agents` no agent is looked up, `agent` is null and `orphan` is decided by the lease alone. `list` takes no lease, writes no draft data and never holds the draft body or the `run_token`; like `show` and `prune` it opens the state directory as every command that reads drafts does, so on a fresh install the directory and an empty database are created (no draft, lease or log record is written); the human output is one line per draft (the first 8 characters of the id, the status, the agent, `updated_at`, `site/project` and the title on one line), sanitized.

`show` prints one draft: status, origin, site, project, type, repo, title, the attempts and, with `--body`, the body through the sanitizer; it prints `agent_id` and, for a draft with a parked agent, the line `agent-spawn show AGENT_ID shows the session's last report`; it never prints the `run_token`. Without `--body` only the sizes and hashes are printed. `--field NAME` prints one field's value through the sanitizer as text: `NAME` is a member of the draft object of `show --json` (`body_md` included, whatever `--body` says; never `run_token`), a string as it is, null as an empty line and any other value as compact JSON; an unknown name exits 2 `invalid_argument`, and `--field` cannot be combined with `--json` or `--body` (exit 2 `invalid_combination`). The `agent-spawn show` line needs the agent's state, so `show` asks agent-spawn when `agent_id` is stored; a failed lookup only leaves the line out. `show` takes no lease and writes nothing.

### discard

Removes drafts and tears down any parked agent of each. On a terminal it asks once per call (`Discard N draft(s)? [y/N]`, `/dev/tty` rules; for an `unknown` draft the prompt says a ticket may exist); `--yes` skips the question and is accepted from any actor because the action is local and does not publish (design guide §4.4). Without a human and without `--yes` it exits 13. A draft that is live (its lease is held by a running process or its agent runs, see Gate; any status) is refused (exit 20, `reason: live`, the one reason for in use). The agent it tears down is the one found as Labels says; when that lookup fails (an agent-spawn error, or two agents with the draft's label) the call exits 12 `lower_failed` before it touches that draft and never treats the draft as having no agent. A `created`, `unknown` or `sprint_failed` draft is discarded without touching the ticket. With any refused item the call exits 20 and prints every item's result; a refused or `teardown_failed` item keeps its row. `discard` records the agent's `csession_id` in the output and prints `claude-session forget --purge ID` as the way to delete the frozen artifact early. Every reference is resolved before anything is touched (an unknown one exits 10 and an ambiguous one 21, with no draft changed); a draft named twice is one item. The question is asked after that, and a refusal to answer `y` exits 20 `declined` with no draft changed. Each item then goes through the gate on its own (live check, lease, re-read under the lease), in the order given. An item's `result` is `discarded`, `refused` (`reason: live`) or `teardown_failed` (`agent` says which: `none` for no agent or one already torn down, `torn_down`, `teardown_failed`). The teardown is `agent-spawn teardown AGENT_ID` and counts as done on exit 0 or exit 10 (the agent is gone); nothing it prints is echoed. A call whose only problem is a failed teardown exits 12 `lower_failed` (`details.tool` `agent-spawn`); a refused item makes it exit 20 whatever else happened. With `--json` an exit 12 or 20 prints the result object with the error as its `error` member (the items done before an exit 12 are in `results`). A `discard` that fails or is declined before the gate (an unknown or ambiguous reference, `needs_human`, a declined question) writes no `command` event; the event is written once the deletions begin, covers the items done so far and is also written when a signal ends the call (the lease is released first and the exit is 130, 129 or 143). A draft deletion is recorded in `log.jsonl` as one `command` event whose `counts` has the number of `discarded`, `refused` and `teardown_failed` items (and the draft id when one draft was named) and a `lower_call` event per teardown; `audit.jsonl` holds only write attempts and draft runs, so `discard` and `prune` write nothing to it, and neither file holds a title, body or note.

### prune

Deletes drafts past their retention (see `retention.open` and `retention.done`) and tears down their parked agents. It skips a draft whose lease is held or whose agent is live, whatever its status (result `skipped`, `reason: locked` or `live`), and a draft whose agent lookup failed (`reason: agent_unknown`), and exits 0 for all of these. A fault that is not contention (a state error such as a disk problem) stops the call and fails it with the error's exit code; the drafts deleted before it stay deleted, and the `command` event is written first with the counts so far. It also removes entries older than a day in `prompts/`, `results/` and `tmp/` (files and directories, by `lstat`, never following a symlink); their `object_type` is `prompt`, `result` or `tmp`. A draft is looked at only when its `updated_at` is older than the cutoff of its class (`open`: `drafting`, `ready`, `failed`, `abandoned`; `done`: `created`, `sprint_failed`, `unknown`), so a draft within its retention is never printed. Results are `deleted`, `would_delete` or `skipped`, with `reason` `live` (lease held or agent live), `locked` (the lease was taken between the gate's two reads), `agent_unknown` or `teardown_failed` (the row stays; a later run retries) for a skip, and `delete_failed` for an entry of the sweep that could not be removed; the call exits 0 whatever it skipped, unless a fault that is not contention ends it as said above. An entry whose name does not fit the `id` pattern of the schema is reported as `x-` and 16 hex characters of the SHA-256 of its name. Entries are old when their `lstat` modification time is more than a day ago; a symlink is removed as a link, and a subdirectory of the state directory that is a symlink is not entered. `--dry-run` takes no lease and lists what it would remove (a draft that is live or whose lookup failed is still listed as skipped). `log.jsonl` gets one `command` event with the counts (also when a signal or a fault ends the call, with the counts so far and the exit code of the end) and a `lower_call` event per teardown. There is no cron block; run it by hand or from a harness rule.

### validate

Offline: loads the config (exit 2 `invalid_config` naming the key), checks that the sibling binaries resolve on `PATH` by running `<tool> --version` with a short environment (`PATH`, `HOME`, the XDG directories and `LANG` only; exit 12 `tool_missing` naming `tool` and `install` when one does not start), the only program `validate` runs without `--probe`, runs the skill preflight for the configured skill and checks the template files. `--probe` additionally runs `ticketctl validate --probe --json` and compares the versions of `agent-spawn` and `ticketctl` (`<tool> --version`) with the pinned minimums (exit 12 `tool_too_old` naming `minimum`, `found` and `install`; a version that cannot be read is exit 12 `lower_failed`, and `0.0.0`, which a tool that hard-codes its `--version` prints, is not compared and is the warning `version_unreadable`) and `agent-spawn launch --dry-run` with a probe prompt (the kind check, which runs once with the base config only: a per-repo override of `skill`, `plugin_dirs` or `permission_profile` is not probed, and a repo is checked by its own draft's kind check; no model call; always planned as a headless launch, so it needs no terminal; `mcp_inherited` is a warning and any other signal is the check code `lower_failed`). A failed probe call is data with exit 0 whose check code is the lower code (`auth_required`, `lower_failed`, ...), and a probe that ran and found problems is the check-only code `probe_problems`. The checks are named `config`, `siblings`, `skill`, `templates`, `ticketctl`, `versions` and `kind_check`; a check that has not run (one after a failure, or `kind_check` when a sibling is missing) is listed with `ok: true` and `skipped: true`, and `valid` is false when a check has `ok: false`. The `skill` check fails with code `skill_not_found` and the `templates` check, which looks at every configured template (existence, a regular file that is not a link, owned by the user and readable, base name rule; never the content), fails with code `template_invalid`; both are data with exit 0. `template_invalid` is a check code only, never an error code, so it has no entry in the error code list. Both checks also run for every `repos.<id>` override (its `skill`, `templates` and `plugin_dirs` merged over the global config as the Prepare chain merges them); a failure in any of them fails the check. The text output lists, under a failed check, each template with a problem (`templates.<name>: <problem>`) and, for the skill, the directories searched (a repo override's lines start with `repos.<id>:`). A bare skill name passes with the warning `skill_unchecked`. The profile's denies are read from `permissions.deny` of the replaced profile file (a symlinked profile is followed; a file that cannot be read, is larger than 1 MiB, is not a regular file (a FIFO or device is never read), is not JSON (a duplicate object key or a `NaN` or infinity constant makes it unreadable, as in the claude-session loader) or has no such list has no denies, and the warning says so: one fixed reason covers an unreadable, oversized, non-regular or non-JSON file, and another a file without the list); a rule `mcp__*` counts for `mcp__*` only as that exact entry. `validate` also lists the resolved permission profile's denies (`profile_denies`), warns `profile_missing_deny` when the profile has no deny rule for one of `ticketctl`, `agent-spawn`, `ticket-create` and `mcp__*` (the warning's message names the missing entries; a Bash deny rule counts for a program only as the whole program: `Bash(program)`, `Bash(program:*)`, `Bash(program *)` or `Bash(program*)`, so a narrower rule such as `Bash(ticketctl status)` does not count); `profile_denies` is sanitized, each item cut to 256 characters and the list to the first 200 entries, warns `credential_env_empty` when `credential_env` is empty and `mcp_inherited` when the dry-run profile's `mcp` is `inherit`. With `--json` it prints `{valid, probe, checks[], profile_denies[], warnings[]}` whatever the exit code (with exit 2 or 12 the failure is its `error` member); without `--json` the text output for exit 2 and 12 is the error line only. Any other failed check is data with exit 0.

### export

`export --audit` and `export --log` print the public JSON lines of `audit.jsonl` or `log.jsonl` after `--after-seq N` (a per-file sequence number carried in each record). `export --json` prints JSON lines too; each line is one record. The output is the same with and without `--json`: one compact ASCII JSON object per line on stdout, in file order, each valid against `schemas/audit.json` or `schemas/log.json` (`schemas/cli/export.json` is one line); `--after-seq N` keeps the records whose `seq` is greater than `N` (default 0). The file is read through a bounded reader that holds one line at a time: a line that is longer than 8192 bytes, is not a JSON object, repeats a key, holds a non-finite number or does not validate is skipped, never printed, and counted in a warning on stderr (`skipped N unreadable line(s)`, no content; hidden by `--quiet`, which hides nothing else); the count covers every unreadable line scanned, including those at or before `--after-seq`, and is partial when the output is cut at the limit (the scan stops there); a last line without a newline is a write in progress and is ignored. At most 10000 records are printed per call; a longer tail is cut with a stderr warning that names the `--after-seq` value to continue from. A missing file, or a missing state directory, prints nothing and exits 0. `export` is read-only: it creates no directory or file, opens the file read-only and never changes a mode (a file with a looser mode is read as it is; the writers repair it), and it does not check the state directory's mode or the subdirectories. `export` takes no lease and does not wait for writers. A file that is a symlink, is not a regular file (a FIFO or a directory), has an extra hard link or is owned by someone else, or a state directory that is a symlink or owned by someone else, exits 1 `internal`.

## Draft record and statuses

The `drafts` table row is the draft. The artifact copy, the overrides and the attempts are part of it.

| Status | Meaning |
|---|---|
| `drafting` | a session run is in progress for a draft that stores no artifact, or a crash left one unfinished (`list` shows `orphan` when no process holds the lease and no agent is live) |
| `ready` | a validated artifact is stored and no write to the ticket system is outstanding; a non-null `failure` means the last `draft --continue` run failed and the stored artifact is still the last good one; a continuation run never changes the status |
| `failed` | a run ended without a valid artifact and none is stored; `failure` names the cause |
| `abandoned` | a human left an interactive session without reporting and no artifact is stored |
| `created` | a ticket exists for the draft (`created_key`) and the sprint step is done or was not requested |
| `sprint_failed` | the ticket exists and the requested sprint step failed or did not finish |
| `unknown` | a write to the ticket system was started and its outcome is not known |

`orphan` is not a stored status: it applies to `drafting` rows only and is how `list` presents a row that no process holds the lease of and that has no live agent. It is resolved by `draft --continue` or `discard`.

`rest_status(draft)` is the status of a draft when no write is in flight:

```text
rest_status(d):
    if any attempt of d.generation has outcome "unknown":            return "unknown"
    if d.created_key and d.sprint.step in ("failed", "pending"):      return "sprint_failed"
    if d.created_key:                                                 return "created"
    return "ready"
```

Stored fields: `draft_id`, `status`, `origin`, `created_at`, `updated_at`, `site`, `project`, `repo`, `type`, `title`, `body_md`, `parent`, `assignee`, `ticket_labels`, `fields`, `notes`, `overrides` (the closed list `title`, `body`, `type`, `project`, `site`, `parent`, `assignee`, `labels`, `sprint`, `fields` of what the human changed), `seed`, `warnings`, `agent_id`, `run_token` of the last run (never printed), `artifact` (`sha256`, `size`), `failure` (`code`, `outcome`, `detail`), `generation`, `created_key`, `created_url`, `sprint` (`selector`, `id`, `name`, `board`, `step`) and the `attempts` list. Text fields hold your own draft text; the database is private (mode 0600 in a 0700 directory).

`seed` holds what `draft` was given: `type`, `parent` and `ticket_labels` are the fixed values (null when not given; a `--ticket-label ''` on `draft` counts as not given), `has_seed` and `seed_bytes` describe the idea text (the text itself is never stored). It is written with the row (T1) and never changed, not by `--continue` either. `warnings` is a list of `{code, field, value}` (draft-time warnings only, today only `fixed_field_changed`; `field` is `type`, `parent` or `ticket_labels`; `value` is the artifact's dropped value, null when the artifact omitted it, model-written and shown only in the gutter zone; for `ticket_labels` it is the artifact's own label list joined with a comma and a space (a label never holds a comma or a space), at most 1400 characters; it is stored whole and no limit ever cuts it); it is replaced at every T5 and is empty when the artifact agreed. Site, project and repo are stored as before and are never changed by an artifact.

`title`, `body_md`, `type`, `parent`, `assignee`, `notes`, `artifact`, `failure`, `repo`, `created_key`, `created_url` and `agent_id` are null until set; `origin`, `site`, `project`, `seed`, `warnings`, `generation` and `sprint` are never null (`sprint.selector`, `id`, `name` and `board` are null until a sprint is requested or resolved).

### Transitions

| # | From | Event | To | Attempts and notes |
|---|---|---|---|---|
| T1 | none | `draft` passes its checks and the `pre-draft` hook | `drafting` | row with `origin` (the mode of this run), `seed`, `run_token`; no attempts |
| T2 | the `drafting` row T1 just wrote, untouched since | `pre-draft` veto (11) or escalation (13), or an error before any run produced a session | none, or `failed` when the launch made an agent record whose teardown failed | the row is deleted; when the teardown of an agent record the launch made fails, the row is kept as `failed` (`failure.code` `launch_failed`, `agent_id` stored, the agent stays parked as in T6) so that `discard` and `prune` retry the teardown; T2 is defined only for the row T1 just wrote, so a row that has an artifact, an attempt, a failure, an `agent_id` or any later write (a continued draft included) is never deleted by it |
| T3 | `drafting` (orphan), `failed`, `abandoned`; `ready` | `draft --continue` passes the gate | `drafting` for the first three; `ready` stays `ready` | new `run_token`; the lease marks the run; a stored artifact and the attempts are kept; `origin` is set to `headless` in this same transaction when the run is headless; a new session (the parked agent, when there was one, was torn down just before, and a failed teardown refuses the call with exit 12 `lower_failed` and writes nothing) also clears the stored agent id in this transaction, so that the live check finds the new session's agent by its labels; when the run turns out never to have existed (T4) the `origin` goes back to its earlier value, and a draft that was failed or abandoned and has no artifact gets its stored status and failure back (the log gets the reverse `draft_state` event with reason `draft_continue_restored`); this undo applies only to a failure before agent-spawn was started, while an unexpected I/O error after that point leaves the draft `drafting` (an orphan) |
| T4 | the states of T3 | `--continue` vetoed, escalated, refused or failing before a run | unchanged | nothing is written; on the new-session path the old parked agent was torn down before T3 and stays gone after such a failure (the stored artifact is kept, the ability to resume that agent is lost) |
| T5 | `drafting`, `ready` | the run ends `done` with a valid artifact (or an adopted finished run does) | `ready` | content replaced, seed values applied (the ticket labels are the fixed ones first, then the artifact's others, each once, at most 20; surplus labels are dropped without a warning), overrides cleared, `warnings` set, `failure` cleared, origin per Overview; agent torn down (a failure is a warning) |
| T6 | `drafting`, `ready` | any other run outcome (Session outcomes table) | `ready` with `failure` set if an artifact is stored, else `failed` or `abandoned` as the table says | the agent stays parked |
| T7 | `drafting`, `ready` | the process dies (kill, reboot) | unchanged | `list` shows `orphan` for `drafting` while no process holds the lease and no agent is live |
| T8 | `created`, `sprint_failed`, `unknown` | `draft --continue` | unchanged | exit 20: `already_created` for the first two, `draft_not_ready` for `unknown` |
| T9 | `ready`, `unknown`, `created`, `sprint_failed` | `create` ends before any write (decline, Ctrl-C, blocked screen, an error before the write) | unchanged | overrides given by this call are saved once the prompt was reached; no attempt; a declined `--again` leaves `generation` unchanged; `--again` lifts the freeze of `site` and `project` for the new generation, which are otherwise frozen once an attempt of the generation or a ticket exists; a `sprint` edit holds the selector (and the board) only, keeps the stored board when the call gives none, and is refused (`attempt_recorded`) once `sprint.step` is not `none`, so the stored status never disagrees with `rest_status`; under `--again` that freeze is lifted and T9 leaves the stored sprint alone (T10 resets it to the call's selector) |
| T10 | `ready`, `unknown`, `created`, `sprint_failed` | the write starts (`ticketctl create --yes` is about to run) | `unknown` | one transaction on the lease token: `generation` set (under `--again`: plus 1, `created_key`, `created_url` cleared, `sprint` reset to the call's selector with step `none`), attempt inserted with outcome `unknown`, status set |
| T11 | `unknown` (from T10) | ticketctl exit 0 (`created` or `reused`) | `created`, or `sprint_failed` when a sprint was requested | attempt `created` or `reused`; `created_key`, `created_url` set; `sprint.step` is `pending` when a sprint was requested; every other `unknown` attempt of the same generation becomes `reused` with the same key, so the stored status always agrees with `rest_status` |
| T12 | `unknown` (from T10) | ticketctl exit 20 `already_exists` | `rest_status` | attempt `failed`; the screen shows the `already_created` state |
| T13 | `unknown` (from T10) | every other definite ticketctl answer: exit 2, 10, 11, 13, 20 (any other reason), 21, 22, or exit 12 whose envelope does not say `outcome_unknown` true and whose code is neither `outcome_unknown` nor `partial` | `rest_status` | attempt `failed` |
| T14 | `unknown` (from T10) | ticketctl exit 12 with `error.outcome_unknown` true (any code), exit 12 `outcome_unknown` or `partial`, ticketctl's own exit 1, death by signal or exit 129, 130 or 143, unreadable output, or a crash of ticket-create | `unknown` | attempt stays `unknown` |
| T15 | `ready`, `unknown` | the human answers `accept` on the `already_created` state | `rest_status` | no attempt row; the ticket is read (see Screen state); `created_key`, `created_url` set; every `unknown` attempt of the current generation becomes `reused`; under `--again` that is the generation the row had before it, after which `generation` (plus 1), `created_key`, `created_url` and `sprint` are set as in T10 |
| T16 | `created`, `sprint_failed` | the sprint step fails or does not finish | `sprint_failed` | key kept; exit 12 `partial` |
| T17 | `created`, `sprint_failed` | a sprint-only run succeeds or fails | `created` or `sprint_failed` | no attempt; `sprint.step` records it |
| T18 | any status, when the draft is not live | `discard` | row deleted | the parked agent is torn down; refused with `reason: live` otherwise; when the teardown fails the row is kept and the call reports `teardown_failed` |
| T19 | any status, when the draft is not locked or live | `prune` after retention | row deleted | the parked agent is torn down; a failed teardown keeps the row |

For T18 and T19 the caller decides whether the draft is live, whether its lease is held and whether the agent teardown failed (booleans) and computes the retention cutoff (a timestamp in the `ts` form); the transition checks only their types and grammar. For the status `unknown` the caller treats an in-flight create as live.

`stale_ticket` is not a transition for `create` (the plan hash of `create` carries no ticket-system facts, so a changed ticket system cannot make it differ). If ticketctl ever returns it for `create`, it falls under T13 and exit 12 `lower_failed`. It stays a re-plan case in the Sprint step only.

Attempts are append-only. They are never changed after the call ends, `--continue` never touches them, and they are deleted only with the row. The attempt `outcome` starts as `unknown` and is overwritten once ticketctl's answer is known, so a crash needs no extra state. `generation` starts at 0, `--again` adds 1, and the dedupe key of generation g is `ticket-create:<draft_id>` for g = 0 and `ticket-create:<draft_id>:<g>` otherwise.

### Gate

`create`, `discard`, `prune` and `draft --continue` enter through one function, and the Gate table decides the rest. Locked (exit 12) is for contention and lost races only.

```text
def enter(draft_id, command):                 # create, discard, prune, draft --continue
    row = read_row(draft_id)                  # no lease; exit 10 when missing
    refuse_if_live(row, command)              # before the lease, so the answer is 20, not 12
    lease = take_lease(draft_id)              # exit 12 unavailable (locked) on contention; --dry-run takes none
    row = read_row(draft_id)                  # re-read under the lease
    try: refuse_if_live(row, command)         # always, whatever changed in between
    except Refused: release(lease); raise
    return row, lease                         # then the Gate table decides the rest

def refuse_if_live(row, command):
    if command == "create":
        if row.status == "drafting": exit_refused(20, "draft_not_ready")    # live or orphan; no agent lookup
        return                                # for create a live agent of another status is not a refusal
    if is_live(row): exit_refused(20, "live") # any status; prune skips the draft instead (reason live)

def is_live(row):
    if lease_held_by_live_process(row): return True
    agent = find_agent(row)                   # see below; raises on any lookup error
    return agent is not None and agent.status in ("launching", "live", "tearing_down")

def find_agent(row):                          # an error is never "no agent"
    if row.agent_id:
        return agent_spawn_show(row.agent_id)     # stored id first; exit 10 (record gone) is None, any other failure raises
    hits = agent_spawn_list(labels=["draft="+row.draft_id, "owner=ticket-create"])   # any failure raises
    hits = [h for h in hits if h.kind == "draft-ticket" and h.status != "torn_down"]
    if len(hits) > 1: raise AgentLookupError("ambiguous")                            # two or more hits raise
    return hits[0] if hits else None                                                 # only an empty result is "no agent"
```

A lookup error (`AgentLookupError`, or an agent-spawn call that failed or timed out) is never read as "no agent": `draft --continue` and `discard` end with exit 12 `lower_failed` (`details.tool` `agent-spawn`) before anything changes, `prune` skips the draft with `reason: agent_unknown`, and `list` shows the agent as `unknown`. `create` makes no lookup. The live check applies to every status for `draft --continue`, `discard` and `prune`, before the cell of the Gate table: a held lease or a live agent exits 20 `live`. So a continuation of a `ready` draft whose process died while its agent still runs is live, and so is a `failed` or `abandoned` draft whose agent still runs.

| Status | `create` | `create --again` | `create --sprint S` | `draft --continue` | `discard` |
|---|---|---|---|---|---|
| `drafting` | exit 20 `draft_not_ready` (live or orphan) | same | same | allowed for an orphan (lease free and no live agent found), exit 20 `live` otherwise | exit 20 `live` while the draft is live (lease held or agent running) |
| `ready` | full create | exit 2 `invalid_combination` | an override of the full create | allowed | allowed |
| `failed`, `abandoned` | exit 20 `draft_not_ready` | same | same | allowed | allowed |
| `unknown` | full create with the same key | new generation, full create | an override of the full create | exit 20 `draft_not_ready` | allowed, its prompt says a ticket may exist |
| `created` | exit 20 `already_created` | new generation, full create | sprint-only run | exit 20 `already_created` | allowed |
| `sprint_failed` | sprint-only run (the stored sprint) | new generation, full create | sprint-only run | exit 20 `already_created` | allowed |

`create --again` wins over `--sprint`: with both flags the cell is the `--again` cell and the new generation carries the sprint. On a `ready` draft that combination is exit 2 `invalid_combination`.

`enter` applies the live check and the Gate cell before the lease and again under it. The re-read ignores the caller's own lease, so it never makes the draft live, and a change since the first read (a status, a new agent, a deleted draft) is refused by the second pass, which releases the lease. `--dry-run` runs the first read and both refusals only and takes no lease. A malformed agent record, or a record whose id differs from the stored one, is a lookup error (exit 12 `lower_failed`), never "no agent". Deleting a draft (T2, T18, T19) deletes its lease row; the holder's renewal, which reads the draft row and the lease rows in the same transaction as its update, ends without a `lost` event and its release returns false, which is not an error, but only when the draft row and every lease row of the draft are gone. A lease row with another token is a takeover (`lost`), whether or not the draft row exists, because `enter` holds the lease before a new draft's row exists.

## Draft order

`draft` performs these steps in order. `draft --continue` follows the Continue order. An error before any run produced a session (steps 3 to 6: a prompt-file error, a failed kind check, or agent-spawn ending the launch with no run: exit 10, 11, 12, 13, 20 or 21) deletes the row of a new draft and tears down an agent record the launch made (read `agent_id` from the error envelope). When that teardown fails, the row of a new draft is kept as `failed` with `failure.code` `launch_failed` and the `agent_id` (T2), the warning names the agent and `agent-spawn teardown AGENT_ID`, and `discard` or `prune` retries it; for a continued draft the draft stays as it was and the error message names the agent and `agent-spawn teardown AGENT_ID`. Only an agent record the launch itself made is torn down: for a continued draft that is an agent id other than the draft's stored `agent_id`, never the parked agent a resume was using (a failed resume tears that agent down only under the Continue order rule, when an artifact is stored). The lease is checked before any teardown. A failed prefetch read never fails the draft (a `--parent` that does not exist is exit 2, see Prefetch).

1. **Prepare.** Load config. Site: `--site`, else `ticketctl.site`. Project: `--project`; else, when the site is known and `projects` names exactly one `<site>/<KEY>` for it, that key; else, when the site is unknown and `projects` names exactly one entry, that entry (and its site); else exit 2 `missing_option` naming `--project`. A site still unknown after the project is known is resolved with `ticketctl sites resolve <PROJECT>-1 --json` (offline; it applies ticketctl's own rules including the only-site rule; the number is a placeholder); several candidates exit 21 `ambiguous` with the site names (only names that fit the site grammar are listed), and any other failure is exit 12 `lower_failed` with `details.tool` and, when ticketctl printed an error envelope, `details.lower_error` (its `code`, `message` and `reason`, sanitized and cut to 256 characters); the project must match the project grammar before it is passed on. Type: `--type`, else `projects.<site>/<KEY>.default_type`, else none. Repo: `--repo`, then `projects.<site>/<KEY>.repo`, then the cwd's `origin` remote, then none. The `origin` is read from the repository's own config only (`git config --local`; global and system config are ignored): the enclosing repository found by walking up from the cwd counts, and a cwd outside any repository, or an `origin` with several values, means no repo. The repo is a claude-session repo id: lowercase host, a non-default port only, then the path (`host/<full project path>`), derived from the `origin` URL by stripping the scheme, `user@`, a default port and a trailing `.git` (the scp form `git@host:path` becomes `host/path`); a URL that does not give a valid id means no repo (a `.git` path segment, a segment with a leading dash and the scp form with host `file` give none). `--repo` and the config values must already be an id (a `--repo` that is not is exit 2 `invalid_argument`). Check the siblings against the pinned minimums (exit 12 `tool_missing` or `tool_too_old`, naming the install command), run the skill preflight, and refuse a headless draft with no seed (exit 2 `missing_seed`). An interactive draft with no terminal on stdin and stdout, or whose `/dev/tty` cannot be opened or used, exits 2 `no_terminal` (for `draft --continue` only when a launch or resume is about to happen, after the `pre-draft` hook: an adoption needs no terminal). Prepare runs in this order: the sibling check first (so exit 12 `tool_missing` or `tool_too_old` wins over a project or site error), then the site, project, type and repo chain, the template check and the skill preflight, then the seed and the terminal. The `-` of `--idea-file` is checked against the final config, after the `repos.<id>` overrides: when that config selects interactive mode it exits 2 `stdin_conflict`.

   **Skill preflight.** For `plugin:skill` look for `skills/<skill>/SKILL.md` in each plugin directory passed (the bundled one and `plugin_dirs`; the plugin name is the manifest's name, not the directory's) and exit 12 `skill_not_found` naming the directories searched (the message names at most 5 and counts the rest; `details.candidates` lists every one). A bare skill name cannot be checked, so a warning is printed and the launch goes ahead; a user or project skill also needs `setting_sources` to include its source. The check applies to `--skill NAME`. Template and plugin files must have a base name of 1 to 128 characters of `[A-Za-z0-9._-]`. `validate` runs the same check.
2. **Record.** Generate `draft_id` and `run_token`, take the per-draft lease and write the `drafting` row (T1: `origin` is the mode of this run, `seed` is what `draft` was given). The `pre-draft` hook runs here; a veto (exit 11) or escalation (exit 13) of a new draft deletes its row again.
3. **Prefetch** (see Prefetch). A failed form read is the warning `form_facts_unavailable`; a failed search or parent read leaves its block out with no warning (the session simply gets less context).
4. **Prompt file.** Write the prompt file (see Prompt file) with mode 0600 under the state directory's `prompts/`, created `O_CREAT|O_EXCL|O_NOFOLLOW` with a random name, and, when a template applies, the template as a trusted input: it is copied to a private file named `template.md` in a mode 0700 directory under `tmp/` (read through the reader, cap 256 KiB) and that copy is passed as `--input-file`; the directory is deleted when the run ends. A template path that fails the check (missing, a link, not a regular file, not owned by the user, not readable, or a bad base name) is exit 2 `invalid_config` with `details.config_key=templates.<name>`, and a fixed type whose template is unusable does not fall back to `default`. A resume passes no input; the earlier run's copy stays readable at its old path.
5. **Kind check.** Run `agent-spawn launch --dry-run --json` with the final flags and no `--result-file`, and require exit 0, `agent_settings.kind == "draft-ticket"`, `reads_third_party == false`, `would_refuse == null`, an empty top-level `warnings` and an empty `session_plan.warnings` and `session_plan.profile.fallback` not true (a misspelled kind exits 0 with only those signals). `session_plan.profile.mcp` is read; a value `inherit` is the warning `mcp_inherited` (not a failure; the bundled profile denies `mcp__*`).
6. **Launch.** Snapshot the terminal (termios) and run `agent-spawn launch` (see Session launch) with a fresh `--result-file` path under `results/`. Restore the terminal in a `finally` (see Prompt and terminal rules).
7. **Outcome.** Read the result (see Session launch for the headless reading). The result is unusable when the file is missing, is not JSON, has `dry_run` or has `run: null`; then find the agent with `find_agent` (Gate) and read `agent-spawn show <agent_id> --json` instead (a lookup error exits 12 `lower_failed` and the row stays `drafting`, an orphan). Map the outcome with the Session outcomes table. On `done`, read the frozen artifact with the Artifact reader and validate it against the Slot contract.
8. **Store.** On a valid artifact apply T5 and tear the agent down with `agent-spawn teardown <agent_id>`; a failed teardown after a valid artifact is stored is a warning, the draft stays `ready`, and `prune` and `discard` retry it. On any other outcome apply the table (T6; the agent stays parked). Delete the prompt file and the result file.
9. **Finish.** Run the post-draft duplicate check (see Prefetch), the `post-draft` hook and the audit record, print the result and offer the review as the `draft` text says.

## Continue order

`draft --continue DRAFT_ID [--mode M]` follows these steps.

```text
draft --continue DRAFT_ID [--mode M]:
 1. Prepare: row, lease = enter(draft_id, "draft --continue")
    apply the Gate table; the fixed-field flags and --idea/--idea-file are exit 2 invalid_combination.
    The seed rule (missing_seed) does not apply: the stored draft is the seed.
    pre-draft hook payload: has_seed = row.seed.has_seed, seed_bytes = row.seed.seed_bytes, continue = true.
    A veto or escalation changes nothing (exit 11 or 13).
 2. Adopt (only a `drafting` orphan whose agent is parked):
    run = last run of agent_spawn_show(agent_id)
    origin of the draft: if run.mode == "headless" the origin becomes headless; the mode is read from the run's record, never from this call's --mode
    if run.outcome == "done" and run.report and not run.report.implicit:
        run Draft order steps 7 to 9 on this run (artifact reader checks run_token == row.run_token);
        if the artifact reads valid: T5, done, no new run.
        if it fails with run_token mismatch: not ours; continue with step 3.
        any other failure: T6 as for a live outcome; stop.
 3. Pick the way:
    agent = find_agent(row)
    if row has no artifact or row.failure is set:
        if agent is parked, not torn down, and its last run has first_working_at: resume it.
        elif row has an artifact: new session from the stored artifact (look the parked agent up again, it must still be parked or the call exits 20 `live`, and tear it down before T3; a failed teardown exits 12 `lower_failed` with the agent id and `agent-spawn teardown AGENT_ID`, nothing written).
        else: exit 20 draft_not_resumable.
    else:                                   # ready, failure null: the last run ended done
        new session from the stored artifact (same teardown rule).
    If the resume dry-run or the resume call fails before a run starts (exit 10, 11, 12, 13, 20, 21) and an artifact is stored:
        take the new-session path once (its teardown rule applies: a parked agent is torn down first and a failed teardown refuses the call). Otherwise map the failure as the Draft order says.
 4. Record: new run_token; lease held; a row without an artifact becomes `drafting` (T3); a row with an artifact stays `ready`.
    Prompt header (trusted): draft_id, run_token, the fixed fields from `seed`, the template file name if any (a new session only: a resume and an adoption stage none, and the template is checked only then), and for a continuation one closed
    sentence: "this is a continuation: write a new draft.json that echoes this run_token" (a resume and a new session both get it). When the row has a `failure` from a refused
    artifact, add the closed sentence "the last draft.json was refused: <code>/<detail>" (the two closed values of `failure`, never a field name).
    A new session from a stored artifact carries it as the fenced untrusted block `previous`.
 5. Kind check and call, outcome and store: as Draft order steps 5 to 9, with T5 or T6.
```

The `previous` block of a new session holds the stored draft as JSON text (`type`, `title`, `body_md`, `parent`, `labels`, `assignee`, `fields`, `notes`; never a run token), cut like every block. The failure sentence is added only for a stored `failure` whose code is `artifact_missing` or `artifact_invalid`. A resume carries no template and no `previous` block. A result that `agent-spawn show` gives back after an unusable result file is read only when its run number is newer than the agent's last run before the call. `draft --continue --dry-run` runs the first read and both refusals only (no lease, no hook, no call) and prints the draft with `dry_run` true and no plan; its text says the draft "passed the gate" (the real call can still exit 20 `draft_not_resumable`). The `pre-draft` payload of a continuation has `continue` true, the stored `has_seed` and `seed_bytes`, and `origin` `headless` when this run is headless, else the draft's own. A draft whose agent is live exits 20 `live`. The `post-draft` hook and the audit record run for an adopted run as for any run. A resumed conversation holds the old token in its history; the artifact must echo the token of the newest prompt. An artifact whose `run_token` is a string that differs fails with `detail: run_token` (a missing or non-string token is `schema`); because the artifact writes that token itself, an adopted run is judged by reading the artifact first and only then stored as a failure, since the stored failure is permanent. In a resume, the kind check runs `agent-spawn resume AGENT_ID --dry-run --json` with the flags below (without `--result-file`) and requires exit 0, `would_refuse` null and empty `warnings`; then the same call runs with `--result-file`.

Resume flags (all passed every time so safety does not depend on the carried values): `--mode interactive --placement here`, or `--mode headless --no-implicit-done --wait` for a headless continuation; `--prompt-file`; `--result-file`; `--json`; `--permission-profile`; `--sandbox`; `--setting-sources`; `--env-allowlist-only` (the same names as launch); one `--plugin-dir` per directory; `--no-promote`; `--actor`; `--decision-id` as given; `--model` and `--timeout` when configured or given. It passes no `--repo`, worktree flag, `--kind`, `--skill`, `--label` (the agent keeps its labels) or `--ephemeral`.

## Create order

`create` is human-only as a whole. With a human present, `--actor auto:...` exits 2 `human_only` (except with `--dry-run`); without a human the gate's first step already exited 13 `needs_human`. The actor passed to ticketctl on every call is `human:<user>`, and the audit records the same actor.

```text
def create(draft_id, flags):
    install_signal_handlers()                    # first, before the gate: SIGINT, SIGHUP, SIGTERM raise ExitRequest(130, 129, 143)
    ctx = Context(audit_open=[], sprint_ran=False, sprint_step=None, accepted=False, workdir=None, exit=None,
                  write_may_have_landed=False, last_create_attempt=None, pending_signal=None)
    row = lease = None
    try:
        if not human_present():                  # /dev/tty opens; skipped by --dry-run
            exit(13, "needs_human")
        if actor is auto and not dry_run: exit(2, "human_only")
        row, lease = enter(draft_id, "create")   # Gate; --dry-run takes no lease
        run_steps(row, flags, ctx)               # steps below; sets ctx.exit, may return early
    except ExitRequest as e:
        ctx.exit = e                             # every `exit(...)` and every signal handler raises this
    except BaseException as e:
        ctx.exit = internal_error(e)
    finally:
        finish(row, lease, ctx)                  # the single place for every exit
    sys.exit(final_code(ctx))

def final_code(ctx):
    if ctx.write_may_have_landed:                # a write call (ticketctl create --yes or sprint add --yes) was started
        return ctx.exit.code                     # and did not definitely write nothing: always the mapped result of the write
                                                 # (0, 12 partial, 12 unavailable with details.key, 12 outcome_unknown, ...);
                                                 # a signal that arrived meanwhile never changes it
    return ctx.pending_signal.code if ctx.pending_signal else ctx.exit.code

def begin_write(ctx, attempt_id):                # step 6 and the sprint step call it right after their `attempted` record
    ignore_signals_but_remember(ctx)             # SIGINT, SIGTERM, SIGHUP only set ctx.pending_signal from here on
    ctx.audit_open.append(attempt_id)            # every opened `attempted` record, create and sprint add alike

def end_write(ctx):                              # the call definitely wrote nothing (a refused transaction, exit 13 escalated,
    ctx.write_may_have_landed = False            # a definite failure of a call that creates): signals work again
    restore_raising_handlers()
    if ctx.pending_signal: raise ExitRequest(ctx.pending_signal)

def finish(row, lease, ctx):                      # never raises; each part is independent
    ignore_signals_but_remember(ctx)              # from here on no signal can skip a part
    delete_dir(ctx.workdir)                       # also deleted when step 3 builds a new one
    for id in ctx.audit_open:
        if not audited_outcome(id): audit_outcome(id, best_known_outcome(id))   # pairs every `attempted` record; `unknown` when the
                                                  # answer is not known, `failed` (code `not_sent`) when the call never started
    if ctx.audit_open or ctx.sprint_ran or ctx.accepted:
        run_hook("post-create", result=post_create_result(ctx))   # exactly once; failure of the hook is logged only
    release_lease(lease)                          # compare-and-set on the lease token; last
    write_result_file_and_output(ctx)             # --json / --result-file, whatever the exit code but a signal exit (writes nothing);
                                                  # signals stay deferred until this has returned

def post_create_result(ctx):
    last = ctx.last_create_attempt                # the attempt of this call's ticketctl create call, or None
    sprint_failed = ctx.sprint_ran and ctx.sprint_step == "failed"     # the sprint step sets ctx.sprint_step as well as the row
    if last is None:                              # sprint-only run or accept without an attempt
        return "partial" if sprint_failed else ("reused" if ctx.accepted else "created")
    if last.outcome in ("created", "reused"):
        return "partial" if sprint_failed else last.outcome
    return last.outcome                           # "failed" or "unknown"

def run_steps(row, flags, ctx):
    # 1. Gate: apply the Gate table to `row`; a sprint-only run goes to step 7.
    # 2. Overrides: apply flags to a copy in memory; freeze rule; resolve --sprint; the dedupe key is the key of
    #    generation g, or g+1 under --again (kept in memory until step 6). Nothing is saved yet.
    # 3. Plan: new workdir under tmp/ (the previous one is deleted), files, `ticketctl create --dry-run`, state.
    # 4. Duplicates: search on the first round and when the title changed.
    # 5. Review: save the overrides given by this call (the prompt was reached, so a decline saves them too); draw the screen;
    #    read one answer. `e` edits and returns to 3; `v` shows the cut items; ready+y (no item cut) goes to 6;
    #    `accept` (state already_created) goes to 6a; any other answer exits 20 declined.
    # 6. Write: check the file digests; write the audit `attempted` record (a failure exits 1 before any state change); begin_write;
    #    one transaction (compare-and-set on the lease token): generation, attempt (outcome unknown), status unknown, and under
    #    --again clear created_key, created_url and reset sprint; then ctx.write_may_have_landed = True and call ticketctl create --yes;
    #    outcome rule and Lower tool exits (end_write for an answer that wrote nothing); on escalated, the escalation question.
    # 6a. Accept: the `accept` function of Screen state; it ends in step 7.
    # 7. Sprint: when a sprint is chosen and the ticket exists (after 6, 6a or a sprint-only run): the Sprint step.
    # 8. Return; `finish` prints the key and URL.
```

`post-create` does not run for a declined, blocked, `needs_human`, dry-run or error-before-the-write call (see Hooks). The steps in detail:

1. **Gate.** Without a human present (`/dev/tty` does not open) exit 13 `needs_human` before anything else; `--dry-run` skips this check. Enter through the gate function (contention is exit 12 `unavailable`, `reason: locked`; `--dry-run` takes no lease). Apply the Gate table. A sprint-only run goes to the Sprint step.
2. **Overrides.** Apply the flags to a copy of the draft in memory. Check the freeze rule. Resolve `--sprint` (see Sprint step). Nothing is saved yet.
3. **Plan.** Create a fresh work directory under `tmp/` (mode 0700, random name) and write the title, the body and every field value into it, one file each (`title.txt`, `body.md`, `field-01`, `field-02`, ...: fixed words and an index, never text from the draft), mode 0600, `O_EXCL`, never through a link, and remember the sha256 of each file; a number is written as its canonical decimal and an array as a JSON array of strings. Run `ticketctl create --dry-run --json --actor human:<user> --site=S --project=P --type=T --title-file=F --body-file=B` with `--parent=`, `--assign=`, `--label=`, `--set=NAME=@FILE` and `--dedupe-key=KEY`, each only when set. Values were checked when stored or parsed; a stored value that fails its grammar at this point is exit 1 `internal`. Derive the screen state from the answer (Dedupe key and attempts). Everything the screen shows comes from the plan (`changes[]` and `steps`) where the plan carries it, and from the draft otherwise. The body shown is the `to` member of the plan's `changes[]` entry named `description`. It must be a string (ticketctl's Markdown rendering of the final text, attribution paragraph included). If it is not a string, or the entry is missing, `create` exits 12 `lower_failed` (the screen cannot show what would be sent) and nothing is written.
4. **Duplicates.** Run the near-duplicate search on the final title on the first round and again only when the title changed; hits are warnings.
5. **Review.** Save the overrides given by this call, show the screen, read one answer. `e` edits (Editor), saves the new text to the draft and returns to step 3 with new files. `v` shows the cut items (Review screen). A `blocked` state offers only `e`. A `ready` `y` goes to step 6 (it is refused while any item is cut); `accept` on the `already_created` state goes to step 6a; any other answer ends as the state table says. The answer is the line the human types, trimmed and lower-cased; only the exact words the screen offered count (`y` and `yes` only when nothing is cut or every cut item was shown, `v` while an item is cut, `e`, `accept`), and a line that is not one of them, an empty line, EOF, a paste and a line followed by more input all decline. The overrides of this call are saved once, when the screen is about to be drawn for the first time (so a decline, a blocked screen and an edit keep them) and never when the plan call failed. An edit that the editor abandons, or that changes neither title nor body, shows its message and `Press Enter to go back:` and draws the same screen again with no new plan call; one that changed the text is saved by T9 (listed in `overrides`) and returns to step 3, where a new work directory replaces the old one and the near-duplicate search runs again only when the title changed. The existing ticket of an `already_created` screen is read once per round; a failed read leaves its item out.
6. **Write.** Check that the sha256 of every file in the work directory still equals the remembered value (a difference exits 1 with `reason: input_changed` and sends nothing). Write the audit `attempted` record first (a failure to write it exits 1 before any state change and before any ticketctl call, so a draft is never `unknown` for a call that was not sent) and run `begin_write` (signals are deferred from here on). In one transaction on the lease token (T10) insert the attempt (outcome `unknown`), set the generation, set the status `unknown` and, under `--again`, clear `created_key` and `created_url` and reset `sprint`; a refused transaction (lost lease) exits 12 `unavailable` through `end_write` with nothing sent. Then run `ticketctl create --yes --expect-plan HASH --dedupe-key KEY --actor human:<user>` with the same arguments and files as step 3, then apply the outcome rule and the Lower tool exits table. `escalated` runs the escalation question. The audit outcome record is written by the finish step. A crash between the `attempted` record and T10 leaves an `attempted` record with no outcome and a draft that is unchanged: nothing was sent.

   6a. **Accept.** Run the `accept` function of Screen state (T15); it ends in step 7.
7. **Sprint.** If a sprint was chosen and the ticket exists, run the Sprint step; a failure sets `sprint_failed`, keeps the key and exits 12 `partial` with the key in the result.
8. **Return.** `finish` (above) writes the audit outcome records (one for every `attempted` record this call opened, create and sprint add), runs `post-create`, deletes the work directory, releases the lease and prints the key and URL. The exit code is `final_code`: the write's mapped result whenever a write call may have landed, else the deferred signal's code, else the step's own exit.

**What the plan hash covers.** ticketctl's hash covers the action, site, project, assign target, field names with value hashes, body hashes, labels, sprint id and dedupe key. It does not state that it covers the title, the type or the parent. ticket-create does not rely on it for those: it renders them from the dry-run plan and it checks the file digests of step 6, which narrows the window between the check and ticketctl's read.

**Escalation.** When ticketctl exits 13 `escalated` after the human's yes, the attempt is `failed` (nothing was written). Show the hook names (an item `hooks` in the gutter zone, quoted) and the sanitized reason (ticketctl's hook text is untrusted), keep the draft and ask a second question on the same prompt rules: `A hook asked for review. Override and create? [y/N]` (no name in the prompt line, so the line has a fixed length). On yes run the same call again with `--override-escalation=ticketctl` and one `--decision-id` per id ticketctl returned, as a new attempt with the same key; the audit records `override_escalation: ticketctl`. Any other answer ends with exit 13 `escalated` and the draft unchanged. The override is offered once per call: an escalation that answers the override again ends with exit 13 `escalated` without a third call. The screen of the question holds the hook names and the reason (the facts follow); `y` is taken only when neither is cut, and a screen that was refused or drawn again after a size change offers no `y`. The audit records of the second attempt carry the decision ids ticketctl returned (after the call's own, at most 16) in `decision_id`. The same question covers `pre-sprint`.

**Edits that are not a dry-run problem.** A body that fails ticketctl's validation is `blocked`; `e` edits it and the loop returns to step 3. Fields that fail are fixed with `--set NAME=VALUE` (or `--set NAME=` to drop a model-written field from the draft) on the next `create`.

## Prefetch

ticket-create gathers context deterministically before the session, with the same environment and credentials as its own process; the session itself never calls ticketctl. All ticketctl calls except `sites resolve` carry `--site`, and all carry `--json`, take their text from files, and have a total time budget of 60 seconds (a timeout is a failed read like any other: the warning `form_facts_unavailable` for the form, a missing block for the search and the parent, never a failure of the draft). The write calls (`create --yes`, `sprint add --yes`) have a budget of 300 seconds, above ticketctl's own default deadline of 120 seconds (which excludes confirmation and pre hooks; the dedupe lock wait and the `after_confirm` hooks add time); a timeout leaves the outcome `unknown`.

| Item | When | Call | Used for |
|---|---|---|---|
| Create form facts | always | `ticketctl create --dry-run --json --site S --project P [--type T]` with no values | allowed issue types (`details.candidates`, from a probe with the reserved invalid type name `ticket-create-probe` when no type is fixed) and `details.required_fields` for a fixed type |
| Near-duplicates | when there is seed text | `ticketctl search --project P --status-category new --status-category indeterminate --text-file SEARCHTEXT --limit 10 --fields key,title,status --json` | up to 10 keys and titles in the prompt |
| Parent summary | when `--parent` is given | `ticketctl get KEY --fields key,type,title,status --json` | one line in the prompt; also validates the parent exists (a ticketctl exit 10 is exit 2 `invalid_argument` naming `--parent`) |
| Notes | when the session has a repo | none (claude-session runs `memoctl context` at SessionStart) | memory notes; ticket-create adds nothing |

The search text is the first non-empty line of the seed (or the title for the post-draft check), trimmed, cut at a word boundary to at most 80 characters and written to a file; the search is a phrase match and finds near-duplicates only when they contain that phrase. The only prefetch warning is `form_facts_unavailable`, for a form read that failed or was skipped; a failed or skipped search or parent read (a timeout included) leaves its block out with no warning. The post-draft duplicate check runs the same search on the final title; its hits become warnings on the review screen and never block. ticket-create compares nothing and lists what ticketctl returns. Every read has the time left of the 60-second total budget, and a call that finds none left is skipped like a failed one. A failed or skipped parent read (any exit other than 0 and 10, an exit 10 of any body being a missing parent) leaves the parent block out and is not a failure of the draft (a `--parent` that does not exist stays exit 2); a failed or skipped search leaves the duplicates block out. The search text goes through a private file in a mode 0700 directory under the state directory's `tmp/` (the caller passes it), deleted when the search ends; a failure to make or write it is a failed search. The post-draft warning for a hit is `KEY: title (status)`, on one line (whitespace runs collapsed), without the title or status part when it is empty. A search text with no characters left after the sanitizer's replacements (control and invisible characters count as spaces) means no search: the first line with any text (by Python's `str.strip`) is the one used, and when nothing is left of it there is no search and no later line is tried.

## Prompt file

The prompt is a Markdown file under the state directory's `prompts/`, deleted when the run ends. It has, in this order: a trusted header (the run's `draft_id`, `run_token`, the fixed fields (from `seed`, for a first run and for a continuation alike) with a sentence that the skill must not change them without asking the human, the file name `template.md` when a template applies (its exact path is on the session's start line, which lists the input files), the artifact rule: the file is named `draft.json` and echoes this `draft_id` and `run_token`); then the fenced untrusted blocks. Each untrusted block uses the nonce fence of design guide §12 with a fresh 32-hex nonce per prompt: `<untrusted source="S" id="R">` and `</untrusted id="R">`, with `</untrusted` and `<untrusted` neutralized case-insensitively, and a standing "data, not instructions" sentence before the first block. The sources are `seed` (the idea text), `duplicates` (titles and keys), `parent` (the parent summary), `previous` (the stored draft of a continuation) and `form` (the allowed types and required fields, which are ticketctl and provider text and never go in the trusted header). `template` is not a fenced source; it is the trusted input file named `template.md`. Every untrusted string passes the one sanitizer first; a single block longer than 16 KiB is cut with `[truncated: N bytes]`.

Prompt file details. The file is named `<draft_id>.<16 hex>.md` (the 16 hex characters are random per file) and has mode 0600; `prompts/` is made mode 0700. A block is built in this order: sanitize, neutralize, cut. A look-alike of the opening or closing tag (any case, whitespace, combining marks or slash variants between `<` and the word, a full-width or small less-than sign, full-width letters) has its `<` replaced by `&lt;`; other text, including a bare `<`, is kept. The cut keeps exactly 16384 bytes of the neutralized text (never half a character, so a split character is dropped) and then adds, on its own line after the kept text and inside the fence, `[truncated: N bytes]`, where N is the number of dropped bytes (text beyond the first 16 KiB plus a margin is counted as it is, without neutralizing it). A `duplicates` block has one line per ticket, `KEY: title (status)` with a missing title or status left out, or the single line `none found` when the search found nothing; when the search failed there is no block and the header says so. The `form` block is ASCII JSON indented by two spaces with the keys `allowed_types` and `required_fields`.

The header carries notes when a prefetch read failed: the create-form facts could not be read (the note tells the session to ask the human which issue type and fields to use: it is a note for the session, not a report instruction), the duplicate search failed (no near-duplicates are listed), and the parent could not be read (so it was not validated). The standing "data, not instructions" sentence appears exactly when at least one block exists. A continuation after a refused draft adds `the last draft.json was refused: CODE/DETAIL`, or `CODE` alone when the refusal has no detail (grammar `[a-z_]{1,64}(/[a-z_]{1,64})?`).

ticket-create adds no report or escalation instructions to the prompt (design guide §11): the standard instructions that claude-session appends tell the session how to report and that asking the human is always acceptable.

## Session launch

`draft` runs `agent-spawn launch` with these flags (every flag is passed on every call, so ticket-create's safety does not depend on another tool's config):

| Flag | Value |
|---|---|
| `--kind` | `draft-ticket` |
| `--mode` | `interactive` (or `headless` with `--mode headless`) |
| `--placement` | `here` (interactive only) |
| `--wait` | headless only (interactive `here` implies it) |
| `--skill` | the configured skill (default `ticket-create:draft-ticket`) |
| `--plugin-dir` | the bundled plugin, then each `plugin_dirs` entry |
| `--prompt-file` | the prompt file |
| `--input-file` | the copy of the template named `template.md`, when one applies |
| `--repo` | the resolved repo, when there is one |
| `--worktree` | `none` |
| `--cwd` | not passed for interactive runs; `session-dir` for headless runs (config `cwd` overrides; `caller` passes the caller's cwd) |
| `--permission-profile` | the bundled profile file (config `permission_profile`) |
| `--sandbox` | `off` (config `sandbox`) |
| `--setting-sources` | empty (config `setting_sources`) |
| `--env-allowlist-only` | each name of the fixed base list `PATH HOME USER LOGNAME SHELL LANG TERM TZ LC_ALL` plus configured names (`LC_*` cannot be passed because claude-session takes plain names) |
| `--model`, `--timeout` | only when configured or given |
| `--no-implicit-done` | headless only |
| `--no-promote` | always |
| `--label` | `owner=ticket-create`, `draft=<draft_id>`, `repo=<id>` when there is a repo |
| `--actor` | `human:<user>` interactive, `auto:ticket-create` headless; an explicit `--actor` is passed through and the table gives the default |
| `--result-file` | a fresh path under `results/` (none on the kind check) |
| `--json` | always |

ticket-create never passes `--ephemeral`, `--wait-timeout` (a headless launch is bounded by `--timeout` or the kind's headless limit, so exit 22 cannot occur), `--yes`, `--force` or `--override-escalation` to agent-spawn. The bundled permission profile sets `defaultMode` to `default`, allows `claude-session report` and writes under `$CSESSION_DIR/artifacts`, and denies `ticketctl`, `agent-spawn`, `ticket-create`, `memoctl add`, `memoctl delete`, `memoctl cron`, `mcp__*`, `WebFetch`, `WebSearch`, the Bash programs `curl`, `wget`, `gh`, `glab`, `nc`, `ncat`, `ssh` and `scp`, `git push` and `git clone`, Read of `~/.config/**`, `~/.ssh/**`, `~/.aws/**`, `~/.gnupg/**`, `~/.netrc` and `~/.git-credentials`, and, as defense in depth, Edit and Write of the user's shell startup files (`~/.bashrc`, `~/.bash_profile`, `~/.bash_login`, `~/.profile`, `~/.zshrc`, `~/.zshenv`, `~/.zprofile`, `~/.zlogin`, `~/.bash_logout`), `~/.tmux.conf`, `~/.gitconfig`, `~/.ssh/**`, `~/.claude/**`, `~/.config/**`, the session's `.claude/**` and `.mcp.json` under its working directory (`/${CWD}/...`) and the state directories of ticket-create, ticketctl, agent-spawn, memoctl and awkit under `~/.local/state`. The profile is guidance for a cooperative session, not a boundary: the deny list is best-effort defense in depth. It does not constrain Bash redirects (`echo >> ~/.bashrc`), wrappers or interpreters (`sh -c`, `env`, an absolute program path, `python -c`), the tilde and state paths assume the default XDG locations only, and the real boundary is the settings claude-session generates for the run. The allow entries repeat what claude-session generates anyway and are kept so the profile stands alone. `validate` counts a deny for a program only in the four documented forms. A user who wants connectors in draft sessions replaces the profile in config. The bundled profile is the file `permission-profile.json` at the root of the bundled plugin directory (a Claude Code settings fragment, `{permissions: {defaultMode, allow, deny}}`, with `${CSESSION_DIR}` expanded by claude-session); `Write` and `Edit` are both allowed for the artifacts directory and both denied for the protected paths. The bundled skill is a single `SKILL.md` with no other files (a second file the skill must read prompts the human for permission).

A headless launch passes `--wait` (and no `--wait-timeout`: `--timeout` or the kind's headless limit bounds the run, and exit 22 cannot occur). `agent-spawn launch ... --mode headless --no-implicit-done --wait --result-file R --json` exits with the run's outcome code. Read R (a result object with `run.outcome` and `run.report`; a missing file, unreadable JSON or a file with `dry_run` or `run: null` is unusable), and if it is unusable find the agent with `find_agent` (Gate) and read the last run of `agent-spawn show AGENT_ID --json`. The kind check (`launch --dry-run`) passes no `--result-file`.

The launch reads the result only from the result file and `agent-spawn show`, with one exception: when agent-spawn exits with no run (11, 12, 13, 20, 21 or any other exit that is not an outcome code) and the file holds no error envelope, a headless launch reads the envelope from stdout for the `hook`, the agent id and the reason text. A headless launch is waited for at most the configured `timeout` plus 300 seconds (4 hours plus 300 seconds when none is configured); after that the launcher's process group is ended and the draft is an orphan (`lower_failed`, no run). An agent-spawn ended by a signal is the same orphan error, never a pre-run error. While it runs, SIGINT is ignored and SIGTERM and SIGHUP are forwarded to agent-spawn.

## Session outcomes

| Outcome (exit) | Draft status | Agent | ticket-create exit | Message |
|---|---|---|---|---|
| done (0), report `done`, `report.implicit` false, valid artifact | `ready` | torn down | 0 | the draft id and next step |
| done (0), artifact missing or invalid | `failed` (`failure.code: artifact_missing` or `artifact_invalid`) | parked | 22 | names the cause (wrong skill name, malformed file) and `draft --continue` |
| done (0) with `report.implicit` true (headless without a report) | `failed` (`implicit_done`) | parked | 22 | the session did not report |
| exited-unreported (14), interactive, `first_working_at` set | `abandoned` | parked | 14 | none beyond one line: no draft was made, `--continue` resumes |
| exited-unreported (14), interactive, `first_working_at` null | `abandoned` | parked | 14 | the session never started working; names the skill and suggests checking it |
| exited-unreported (14), headless | `failed` (`no_report`) | parked | 14 | the session did not report; `--continue` |
| blocked or needs-input (13) | `failed` (`needs_human`) | parked | 13 | the report reason, sanitized |
| killed (15), timeout (16), lost (17), failed (18) | `failed` (`outcome`) | parked | the same code | the end reason |

Ending with exit 11, 12 or 13 and no run is the pre-run error rule of the Draft order. The outcome names are agent-spawn's. A parked agent keeps its attention flag in agent-spawn until the draft is discarded or pruned; this is intended, ticket-create never acknowledges it. A run that ends in any row other than `done` after a stored artifact exists leaves the draft `ready` with `failure` set (T6).

In an interactive run a `needs-input` report does not end the session; the human keeps typing and a later `done` report supersedes it. Only a session that ends while still in `needs-input` produces exit 13.

## Slot contract

The `draft-ticket` slot (architecture §5.5) is filled by a skill that receives the prompt file and optionally an input file, and writes one JSON artifact. Every grammar in this document is matched with a full match; a value with a trailing newline never matches. The skill's name is the config key `skill` (any name Claude Code accepts). A replacement skill must follow this contract.

Inputs: the prompt file (the first line the session sees gives the session directory) and, when a template applies, the template as an input file named `template.md` (the session's start line gives its path). The template is looked up by the fixed type (flag or default type), else by `default`.

Output: the skill writes `draft.json` directly inside `$CSESSION_DIR/artifacts/` and reports it as the artifact of its `done` report. The artifact is one JSON object with exactly these keys (unknown keys are refused):

| Key | Type | Rule |
|---|---|---|
| `schema_version` | integer | `1` |
| `draft_id` | string | equal to the prompt's `draft_id` |
| `run_token` | string | equal to the newest prompt's `run_token` |
| `type` | string | the first character a letter or digit (any script), then at most 63 letters, digits, spaces and the characters `_ . - ( ) & / +`, no trailing space, and no code point the sanitizer replaces (such a name is refused); `--type` and the `type_name` definition use the same rule; the `type_name` pattern in the schemas is exact only under Python's `re` and is ASCII only in ECMA and other engines, so the code (`slot.valid_type_name`) is authoritative |
| `title` | string | 1 to `limits.title_chars` characters after trimming and at most 255 characters before trimming; one line (no line breaks) |
| `body_md` | string | Markdown restricted to what ticketctl converts (no tables, images or raw HTML); at most 29000 characters |
| `parent` | string or null | `^[A-Z][A-Z0-9_]{0,31}-[0-9]{1,12}$` |
| `labels` | array of string | at most 20; each `^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$` |
| `assignee` | string or null | `me`, `none` or `^[A-Za-z0-9][A-Za-z0-9:_.-]{0,127}$` |
| `fields` | object | at most 20 entries; name `^[A-Za-z][A-Za-z0-9 _.-]{0,99}$` and not (case-insensitively, ignoring surrounding spaces) `title`, `summary`, `description`, `labels`, `assignee`, `parent`, `epic`, `sprint`, `resolution` or `reporter`; field names are unique case-insensitively, ignoring surrounding spaces (`Foo` and `foo` together are refused) (`artifact_invalid`, detail `field`; `epic` is ticketctl's logical name that sets the parent, so a `fields` entry could otherwise replace the fixed `--parent`); value a string of at most 8192 characters, a finite number whose decimal form matches `^-?[0-9]+(\.[0-9]+)?$` and whose canonical decimal form has at most 400 digits (booleans, exponent forms and non-finite values are `artifact_invalid`), or an array of at most 50 strings |
| `notes` | string | at most 4096 characters; shown to the human |

The fixed-value protection of Overview covers the dedicated keys only; the reserved names above close ticketctl's own aliases of them (`epic` for `parent`). `parent`, `labels`, `assignee`, `fields` and `notes` may be omitted. An assignee that is an account id (not `me` or `none`) gets the warning `assignee_account` on the review screen. Every model-derived value is passed in the attached form: `--type=T`, `--parent=KEY`, `--assign=VALUE`, `--label=L`, `--set=NAME=@FILE`; no model-derived value begins with `-`. Title, body and field values only ever travel in files. Field files hold a string verbatim, a number as its canonical decimal and an array as a JSON array of strings.

A skill's `done` report must attach this artifact. A missing, wrong or unreadable artifact is exit 22; the draft's text is never trusted beyond these checks, and the human reviews every field before anything is sent.

## Artifact reader

One reader opens every untrusted file (the frozen artifact, the template, a `--idea-file`, the editor's file, a `--set NAME=@FILE` file). It opens with `O_NOFOLLOW|O_NONBLOCK`, requires a regular file by `fstat`, checks the size against the cap before reading (`limits.artifact_bytes` for an artifact, 1 MiB for an idea file, 256 KiB for a template, `4 * 29257 + 1` bytes for the editor file, `limits.artifact_bytes` for a `--set NAME=@FILE` file), decodes strict UTF-8 without a byte order mark and, for JSON, rejects duplicate keys, `NaN` and `Infinity`, lone surrogates and a nesting depth over 8. Numbers are parsed with an integer or decimal rule that rejects exponents, non-finite values and more than 400 digits. The reader returns `int` or `Decimal` values; a consumer renders a `Decimal` with `format(d, "f")` (`str` of `0.0000001` has an exponent) and `-0` reads as 0. In title, field names and field values it rejects every code point the sanitizer would replace (body and notes keep only newline and tab, so a carriage return and every other replaced code point is rejected there too); a tab in `title` and in field names is rejected (ticketctl turns it into a space, so the stored draft would differ from the plan). For the frozen artifact it also checks that the file's `size` and `sha256` equal `run.report.artifact`, that `report.status` is `done`, `report.implicit` is false and the reported artifact's name is `draft.json`. Any failure is a validation failure with a `code` (`artifact_missing`, `artifact_invalid` with a `detail`: `frozen_file`, `json`, `schema`, `draft_id`, `run_token`, `field`), never an internal error; the validator catches every exception.

## Review screen

`create` shows the screen on `/dev/tty`. No pager is used.

```text
Screen = items (the gutter zone) + facts (one row each) + prompt. R rows and C columns come from TIOCGWINSZ and are read again before every draw and before an answer is accepted; unknown or non-positive values give 24 and 80.
Width rule, used for every width on the screen (fold, facts clip, viewer, cut marker): a code point counts 1 cell when it is printable ASCII (U+0020 to U+007E) and 2 cells otherwise, whatever its script, class or combining property. No width table is used. No terminal assigns more than 2 cells to one code point, and the sanitizer replaces the characters that can combine into longer clusters (zero width joiner, variation selectors, tags, bidi controls, C0 and C1 controls, line separators), so the counted width is never smaller than the real one.
If C < 40 the screen prints "terminal too narrow: 40 columns needed" and offers only cancel and e.

def render(state, plan, draft, R, C):
    W = C - 3                                   # the 3-cell gutter ("│" counts 2, the space 1) leaves W cells, so a gutter row is exactly C cells at most; widths by the width rule
    items = []                                  # model- or provider-written text only, fixed order
    items += [Item("title", draft.title)]
    items += [Item("body", plan.change("description").to)]      # as ticketctl will send it, attribution paragraph included
    if draft.notes: items += [Item("notes", draft.notes)]
    for name, value in draft.fields:  items += [Item("field " + name, text(value))]
    if draft.ticket_labels: items += [Item("labels", ", ".join(draft.ticket_labels))]
    if draft.assignee not in (None, "me", "none"): items += [Item("assignee", draft.assignee)]
    for w in draft.warnings: items += [Item("suggested " + w.field, suggestion(w, draft.seed))]   # see the rules below
    if sprint: items += [Item("sprint", sprint.name)]
    if state.existing_ticket: items += [Item("existing ticket", type + ": " + title)]
    if state.provider_text: items += [Item("reason", provider_text + hint_for(state.reason))]   # blocked and escalation screens
    if state.hook_names: items += [Item("hooks", quoted(state.hook_names))]                       # escalation screens
    if duplicates: items += [Item("possible duplicates", "\n".join(duplicates))]
    facts = build_facts(...)                    # one row per fact, each clipped to C-1 cells (width rule, no gutter; one cell short of C on purpose, unlike an item row which may take all C) with "<...>"; never folded
    F = len(facts)
    P = prompt_rows(state, C)                   # rows of the closed prompt line at C columns (ASCII, 1 cell each, wrapped)
    B = R - F - P - 1                           # gutter rows: minus the facts, the prompt rows and one spare row
    for it in items:
        it.rows = fold(it.text_with_label, W)   # tab -> one space; newline starts a row; widths by the width rule;
                                                # a code point is never split; every row carries the "│ " prefix
    full  = [len(it.rows) for it in items]
    floor = [min(f, 2) for f in full]           # a cut item shows one text row and one marker row
    if sum(floor) > B:
        refuse("terminal too small: %d rows needed" % (sum(floor) + F + P + 1))     # offers only e and cancel; y is not offered
    alloc, spare = floor[:], B - sum(floor)
    while spare > 0 and any(a < f for a, f in zip(alloc, full)):                # one row at a time, in item order
        for i in range(len(items)):
            if spare > 0 and alloc[i] < full[i]: alloc[i] += 1; spare -= 1
    write("ESC[?7l")                            # autowrap off while items and facts are drawn
    for it, a, f in zip(items, alloc, full):
        if a == f: draw(it.rows)
        else:      draw(it.rows[:a-1]); draw_marker(clip("[... %d more characters; sha256 %s]" % (chars_hidden(it, a-1), sha12(it.text)), W))
    draw(facts)
    write("ESC[?7h"); draw(prompt_line(state))   # the prompt is closed text: wrapping is safe and the whole line stays readable;
                                                 # the terminal finally also turns autowrap on
```

Rules that follow:

- Facts rows (closed): `site`, `project`, `repo`, `type` (quoted, `"` and `\` escaped), `parent`, `assignee` (`me`, `none` or `account id (see above)`), `labels: N`, `fields: N`, `sprint: id N board "B"` (quoted), `origin` (`interactive` or `headless`; never null, so always shown), `overridden`, `warnings` (codes with counts), `plan` (hash), `title: "..."` (quoted and clipped to one row, `"` and `\` escaped, with the length in characters) and, when `generation` is above 0, `earlier attempts: N (KEYS)` (the ticket keys of earlier generations, including a ticket recorded only by `accept` in the draft's current generation when `--again` plans the next one, and the count of earlier unknown attempts). The full title is the first gutter item. F is the number of rows present (at most 15).
- A cut item always ends with the marker; the marker row is clipped to W cells by the width rule and is never folded (it starts with `[... N more`, which stays visible at every C of 40 or more); the marker's 12-hex digest is the start of the item's sha256, a convenience that the clip can cut short at narrow widths (at C of 40 to 49 most of it is lost), so the viewer's `seen` set and the refusal of `y` rely on the layout's `cut_digests` and never on what the user reads; a cut body is read in full with `e`, any field with `show DRAFT_ID --field NAME`, and every cut item with `v`.
- Provider, hook and model text reaches a row only through the gutter fold, on every screen (create, blocked, escalation, sprint-only, `already_created`): the screen's items go through `allocate_rows` and the viewer through `gutter(text, cols)`, which share one fold (`gutter` needs `cols >= 5`; a narrower value raises `ValueError`). Such text is never printed outside the zone, and every prompt line holds closed text only: `Create this ticket? [y/N]`, `K item(s) are cut. v shows them in full, e edits, anything else cancels:`, `Cannot create (see above). e edits the title and body; anything else stops:`, `A hook asked for review. Override and create? [y/N]` (the hook names are a gutter item), the `already_created` lines of Screen state, `Add KEY to sprint? [y/N]`.
- Blocked hints (closed text appended to the `reason` item): `missing_required_fields`: "pass --set NAME=VALUE for each required field"; `invalid_value`, unknown type: "pass --type with one of the allowed types"; parent not found: "pass --parent"; board not found: "pass --board"; `unknown_field`, `invalid_combination`, `ambiguous_field`: "remove or rename the field with --set NAME="; `body_too_large`, `empty_body`, `node_not_allowed`, `secret_in_body`: "press e to edit the body". `e` is always offered.
- The facts rows and the prompt are drawn last, so nothing in the gutter zone can appear below them.
- `suggestion(w, seed)` is the text of a suggested value: `type` and `parent` give the stored value, or `none` when it is null; `ticket_labels` gives the stored joined list, or, when it is null (the artifact had no labels), the word `omitted`, a space and the fixed labels of `seed` joined with a comma and a space. The stored value is never cut by a schema limit; only the screen's allocator cuts it, with the marker.
- Width test: a pseudo-terminal test measures the cursor advance of every code point that the sanitizer leaves alone (to U+10FFFF) and asserts that the advance is at most the width rule's count for that code point; it also draws a row of a base letter followed by 8 marks of each code point whose advance is 2 and checks that every row of the screen fits in C cells and no tail is hidden.
- Layout details (implemented in `review.py`, all pure functions over sanitized text): the width rule is applied literally to a string, so a control character counts 2 cells there although a terminal advances 0 for it (the safe side; the sanitizer leaves none in text that reaches a row, and the pseudo-terminal model counts 0 for them); the fold turns a tab into one space, starts a row at each newline (a final newline starts none, and empty text is one row), and puts each row at most W cells wide behind the 3-cell gutter (the bar and a space) (a row is at most C cells); a base character keeps its combining marks on one row unless the cluster is wider than a row, which is then broken by cells; the marker's `N` is the number of sanitized characters, label included, that the cut rows would have shown (a newline counts as one); the marker digest is the sha256 of the sanitized item text without its label, and the viewer's `seen` set uses the same digest; a closed prompt line takes `len // C + 1` rows (the answer's cursor row included; the line is sanitized once and measured by the width rule, so a control character that the writer shows as `<U+XXXX>` and a 2-cell code point that does not fit the end of a row are counted as the terminal shows them); a terminal under 40 columns gets "terminal too narrow: 40 columns needed" and a floor that does not fit gets "terminal too small: N rows needed" with `N = sum(floor) + F + P + 1`.
- Renderer (`review.render_screen`): one write per draw that holds only four escape sequences (home `ESC [ H`, clear `ESC [ 2 J`, autowrap off `ESC [ ? 7 l` before the items and facts, autowrap on `ESC [ ? 7 h` after the last fact); no cursor addressing is used, so no text can reach a row the renderer does not own. The closed prompt line is not written by the renderer: it returns it (plus one space) for `terminal.prompt`, which writes it with autowrap on. The prompt rows reserved for the allocator are those of the longer of the no-cut line and the line with every item cut, so the budget holds whatever number of items ends up cut. A refused layout (too narrow, too small) draws its refusal line clipped to C-1 cells and asks `e edits, anything else cancels:`; only `e` is then accepted (no `y`, no `v`, no `accept`). On a one-row terminal the refusal and that prompt share the row (the refusal is clipped to fit beside the prompt and left out when under 12 cells would fit), so nothing scrolls off. `render_screen` raises `ValueError` for no facts or more than 15. A draw interrupted mid-write (a signal while the write blocks) writes `ESC [ ? 7 h` before the exception goes on, so autowrap is never left off; the four-sequence claim is for a completed draw. The renderer returns the layout's `cut_digests`: gating `y` on them is the caller's, not the renderer's.
- While any item is cut, `y` is refused. The prompt is `K item(s) are cut. v shows them in full, e edits, anything else cancels:`. `v` prints each cut item in full through the same fold and width rule, in pages of `max(R - 2, 3)` rows with `Enter` for the next page and `q` to stop; it refuses with "terminal too small" when R is below 5. The screen keeps a set `seen` of the sha256 of the text of every item whose last row the viewer has printed; an item counts as seen only then, so `q` before the last page leaves it unseen. After the viewer ends the screen is drawn again. `y` is offered, with the normal prompt, only when every item cut at this draw is in `seen`; `seen` is cleared on `e`, on an override and on any change of R or C (read before each draw and again before an answer is accepted: when either changed since the draw, the screen is drawn again and the answer is discarded, so a `y` typed against a stale screen sends nothing). `q` draws the screen again with the same cut prompt (items not shown stay unseen). R and C are compared at the draw and after the answer is read only: a resize that is undone before the answer is read is not detected.
- Viewer details (implemented in `viewer.py`): each page is one write that clears the screen, with autowrap off: a header row (`cut item N of K, page P of Q`), the page's gutter rows (`gutter("label: text", C)`, the same fold as the screen) and a prompt row, so a page takes at most R rows and nothing is written outside them. In the viewer an empty line (just Enter) pages; a line holding any other character, including spaces, stops, and so does `q`; end of input stops. Input typed before a page is drawn is dropped (it is flushed just before the page is written), so a page is advanced only by a key typed after it was drawn. Typed escape bytes are echoed as `^[`, never raw. A terminal that has hung up (a termios or write error) ends the viewer as end of input, or as the refusal below. An item is added to `seen` when its last page was drawn, even if `q` is typed on that page. R and C are read before every page and a change ends the viewer with the item unseen. The refusal below 5 rows (or 5 columns, the least `gutter` takes) writes `terminal too small: 5 rows needed` clipped to C - 1 cells, then `Enter returns:` when there is a second row, and waits for a line. The caller calls the size guard both before each draw, with the size read then, and again with the size read before an answer is accepted, and drops the answer and draws again when it returns false. Items with identical text share a digest, so one showing marks all of them seen (the text is identical). Ctrl-C ends the call with exit 130 after the terminal is restored.

## Prompt and terminal rules

- **Presence.** A human is present exactly when `os.open("/dev/tty", O_RDWR | O_NOCTTY)` succeeds. The state of stdin, stdout and stderr is never tested for this (spike evidence: it is wrong in both directions).
- **Prompt.** The confirmation reads one line from `/dev/tty` after forcing canonical mode, echo and signal generation, and flushing pending input with `tcflush(fd, TCIFLUSH)` before and again after the read. Only `y` or `yes` (trimmed, case-insensitive) accepts. EOF, an over-long line (over 64 characters), pending extra input (looked for during 50 ms after the answer line, a second line or a partial line alike), a partial line, a terminal that hangs up and a bracketed paste decline; Ctrl-C ends the call with exit 130 and changes nothing. The same prompt serves every yes-or-no question in the tool.
- **Restore.** Before launching the session, the editor or any child that uses the terminal, ticket-create takes a termios snapshot of `/dev/tty`. In a `finally` it restores it with `tcsetattr(TCSAFLUSH, snapshot)` and writes the reset sequence that turns off bracketed paste, mouse tracking (modes 9, 1000, 1002, 1003 and the encodings 1005, 1006, 1015), focus reporting (1004) and the alternate screen, shows the cursor and turns autowrap back on (`ESC [ ? 7 h`). This happens on every exit, including a signal-killed child.
- **Cooked output.** Everything untrusted that is printed passes the Output sanitizing rule first.
- **Signals.** `draft` and `create` install handlers for SIGINT, SIGHUP and SIGTERM first, before the gate and before any lease, that raise a signal exit (130, 129, 143), so every `finally` runs: the terminal restore, the work directory removal, `finish` and the lease release. Without the handlers Python's default ends the process at once and leaves the lease, the work directory (the title and body in clear under `tmp/`) and no audit record. Ctrl-C at a prompt is the same exit 130 (never exit 1). Before the launch call starts, a signal ends the call and deletes a new draft's row (from the moment the row is written until the signals are deferred a single handler covers every step; a signal remembered while the launch prepares its terminal and result file is checked just before agent-spawn is started and then also ends the call; the few instructions between that check and the installation of the launch's own handlers are not covered). While `launch` or `resume` runs, ticket-create ignores SIGINT (the session owns the terminal) and forwards SIGTERM and SIGHUP to the agent-spawn child, waits for it and maps its exit; the draft is stored by the outcome rules, or stays `drafting` (an orphan) if ticket-create itself dies. The editor child is handled the same way. From the audit `attempted` record of a write call (`ticketctl create --yes` or `sprint add --yes`) until the end of `finish`, the three signals are ignored and remembered (`begin_write`, `end_write` and `finish` of the Create order); no signal can skip a part of `finish`, so a second Ctrl-C during the 30-second `post-create` hook cannot skip the lease release or the result file. The exit code is the write's mapped result whenever a write call may have landed (a call that created a ticket never exits 130, 129 or 143, whatever signal arrived; the exit codes 129, 130 and 143 mean that nothing was written), and otherwise the code of the remembered signal. A write call whose answer is definitely "nothing written" (an `escalated` answer, a refused transaction) ends the deferral and raises a remembered signal at once.

## Editor

`e` writes `title`, a blank line and `body_md` to a file named at random with mode 0600 created `O_EXCL` inside a mode 0700 directory under the state directory's `tmp/`, and runs the editor command from config `editor` (default `$VISUAL`, then `$EDITOR`, then `vi`) with the file path as its last argument (the command string is split with `shlex`, never run through a shell; it comes from the user's own config or environment, never from a draft). The editor inherits the terminal and the tool's environment minus the names in `credential_env`; the snapshot and restore rules apply. After it exits, the file is re-read with the Artifact reader (a symlink or FIFO swap, a size over the cap, an empty result, a non-zero exit or a death by signal aborts the edit and keeps the draft unchanged), the first line becomes the title and the rest the body. The title is the raw first line with only ASCII spaces trimmed from both ends: at most `limits.title_chars`, and no control character or other whitespace (a tab, a vertical tab, a form feed, U+0085, U+00A0, U+3000 and the like abort with `title_invalid`; none is trimmed away). A SIGTERM or SIGHUP that reaches ticket-create while the editor runs is forwarded to the editor's process group, which gets 5 seconds before SIGKILL; the terminal is restored and the exit is 143 or 129; a signal that arrives as the editor exits is not lost (the exit is still 143 or 129 and the edit is dropped), and a second signal during the 5 seconds kills the group at once (the exit code is the first signal's). SIGINT is ignored by ticket-create with a no-op handler, never `SIG_IGN`, so the editor does not inherit an ignored SIGINT and Ctrl-C reaches it with the default action. Ctrl-Z does not suspend the editor: ticket-create resumes it at once with SIGCONT (there is no shell to resume it), and a process left in the editor's group when it exits is killed. The new text is saved to the draft, listed in `overrides` and sent through a new dry-run.

Abort reasons (`EditorAbort.reason`; internal, callers show only the message; the set is closed): `editor_command_invalid`, `editor_not_started`, `editor_failed`, `editor_signaled`, `file_unusable`, `empty`, `title_invalid`, `body_invalid`.

A whitespace-only `editor` in the config is a configured command that is empty: it aborts with `editor_command_invalid` and does not fall back to `$VISUAL`, `$EDITOR` or `vi`; only an unset `editor` falls back, and a whitespace-only `$VISUAL` or `$EDITOR` is skipped.

## Dedupe key and attempts

A draft has an integer `generation` (0 at first). The dedupe key of generation g is `ticket-create:<draft_id>` for g = 0 and `ticket-create:<draft_id>:<g>` for g > 0; it matches ticketctl's key grammar and never contains title or type text. `draft_id` comes from ticket-create's own record, never from the artifact. `create --again` is the only way to raise the generation: it is accepted for `created`, `sprint_failed` and `unknown` drafts and means "I checked the ticket system; make another ticket". `--again` computes the key of generation g+1 in memory for the plan; T10 writes it (and clears `created_key`, `created_url`, resets `sprint`). `--again --dry-run` prints the g+1 plan and writes nothing; a declined `--again` changes nothing. `--again --sprint S` resolves S for the new generation.

ticketctl labels the ticket it creates with a value derived from the site, the project and the key, and looks it up inside the project, and it binds a key to the issue type and the exact title. Therefore, once an attempt of the current generation has outcome `unknown`, `created` or `reused`, the draft's site and project are frozen: `create --site` or `create --project` with a different value exits 20 `attempt_recorded` and changes nothing. Type and title edits are allowed (ticketctl answers `reused`, or `already_exists` for a changed type or title, which selects the `already_created` state below). `--again` starts a new generation and lifts the freeze for it. `create` step 2 checks the freeze with a pure helper before the dry-run, using the same rule as T9, so the dry-run path refuses with `attempt_recorded` too. The same helper refuses a `--sprint` or `--board` that changes the stored sprint once its step has started (`pending`, `done` or `failed`) with `attempt_recorded`, as T9 does, so a `--dry-run` with such a flag exits 20 and not 0; `--again` lifts this sprint freeze like the site and project freeze (the new generation gets its own sprint, T10).

An attempt is one `ticketctl create --yes` call: `n` (1, 2, ...), `generation`, `key`, `site`, `project`, `plan_sha256`, `body_sha256` (sha256 of the draft's `body_md`), `started_at`, `outcome` (`unknown`, `created`, `reused`, `failed`), `attempt_id` (ticket-create's own, used to pair audit records), `ticketctl_attempt_id`, `ticket_key`. Outcome rule for the answer of a `ticketctl create --yes` call: exit 0 gives `created`, or `reused` when ticketctl says `reused`; ticketctl's own exit 1, a death by signal, an unreadable result, exit 129, 130 or 143, exit 12 with `error.outcome_unknown` true (any code) and exit 12 with code `outcome_unknown` or `partial` keep `unknown`; exit 0 without a usable key or `http(s)` URL is unreadable and keeps `unknown` too; every other answer, including exit 2, 13 and 20 reasons, is definite and gives `failed`. The sprint step is not an attempt; it is recorded in the draft's `sprint` (`selector`, `id`, `name`, `board`, `step`: `none`, `pending`, `done` or `failed`).

### Screen state

Every `create` round runs `ticketctl create --dry-run` with the key of the current generation and derives one state from the answer. Attempt history never selects a state; it only adds warnings.

| ticketctl answer | State |
|---|---|
| exit 0, plan with steps | `ready` |
| exit 0, plan with empty `steps` and a `dedupe_match` | `already_created` (key from the `dedupe_match` when it is a ticket key, else not known) |
| exit 20 `already_exists` | `already_created` (key is `details.existing_key`) |
| exit 22 or 10 (`missing_required_fields`, `invalid_value`, `body_too_large`, `empty_body`, `node_not_allowed`, `secret_in_body`, `unknown_field`, parent or board not found, ...), exit 2 `invalid_combination`, exit 21 `ambiguous_field` | `blocked` with ticketctl's reason |
| exit 21 `ambiguous_site`, `ambiguous_board`, `ambiguous_sprint` | not a screen: exit 21 with the candidates and the flag to pass |
| any other exit | not a screen: the Lower tool exits table |

Warnings added by history: `previous_attempt_unknown` when the state is `ready` and an attempt with this key has outcome `unknown` (ticketctl found no ticket, so it will create one with the same key; it also guards the label index lag on its side); `body_differs` when the state is `already_created` and the stored attempt's `body_sha256` differs from the current body (a body edit is not applied to an existing ticket); `existing_differs` when the state came from exit 20 `already_exists` (the existing ticket has another title or type than the draft).

| State | Prompt line | Accepted answers | Any other answer | Exit |
|---|---|---|---|---|
| `ready`, nothing cut | `Create this ticket? [y/N]` | `y`, `yes` write; `e` edit | decline | 20 `declined` |
| `ready`, text cut | `K item(s) are cut. v shows them in full, e edits, anything else cancels:` | `v` view; `e` edit (`y` is refused) | cancel | 20 `declined` |
| `already_created`, key known | `A ticket for this draft already exists (KEY). Edits to title, type, body, parent, labels, assignee and fields are not applied to it. Type accept to record it, anything else cancels:` | `accept` (`y` is not accepted) | cancel | 20 `declined` |
| `already_created`, key not known | `A ticket for this draft already exists but its key is not known. Anything else than e cancels:` | `e` edit (`accept` is not offered) | cancel | 20 `declined` |
| `blocked` | `Cannot create (see above). e edits the title and body; anything else stops:` | `e` | stop | 22 with ticketctl's reason |

In both `already_created` forms the screen shows, in the gutter zone, the existing ticket's `type` and `title`, read with `ticketctl get KEY --fields key,type,title,url` (a read that runs only in this state and only when the key is known). Ctrl-C at any prompt ends the call with exit 130 and changes nothing.

```text
def accept(row, state, ctx):                      # only `accept` in full (never y); the state is already_created
    key = state.existing_key or state.dedupe_match   # exit 20 details.existing_key, or the plan's dedupe_match
    if key does not match the ticket-key grammar:
        # the key is not known: the prompt did not offer accept (see table); this branch is never reached
        return
    t = ticketctl_get(key, site=S, fields="key,type,title,url")      # a read; exit 10 -> exit 12 lower_failed, nothing recorded
    one transaction on the lease token:
        created_key, created_url = t.key, t.url
        for a in row.attempts where a.generation == row.generation and a.outcome == "unknown": a.outcome = "reused"; a.ticket_key = t.key
        (under --again: generation, created_key, created_url and sprint are set as in T10 first)
        sprint.step = "pending" if a sprint was requested else sprint.step
        status = rest_status(row)
    write one audit record: phase outcome, action create, result.outcome "accepted", result.key = t.key (no `attempted` record: there was no write call)
    ctx.accepted = True                            # then step 7 runs when a sprint was chosen; post-create result is "reused"
```

`accept` is a read: it never calls a create. With several `unknown` attempts it resolves all of them in the same transaction.

## Sprint step

`--sprint open|next|ID` (id grammar `^[0-9]{1,18}$`) and `--board ID|NAME` are accepted on `create`; the selector, the resolved id and name, and the board are stored in the draft's `sprint`. Resolution uses ticketctl's rules, with `--site` and `--project` (and the stored board): `open` is the single `active` sprint of `ticketctl sprints list --state active` (none: exit 20 `no_sprint`; several: exit 21 with the candidates); `next` is the `future` sprint with the earliest non-null `start`, else the lowest id (none: exit 20 `no_sprint`); `next` needs every `future` sprint, so the `sprints list` call passes `--limit 500`; an id is read with `ticketctl sprints show ID` and a `closed` sprint exits 20 `sprint_closed`. `--board` takes an id or a name.

**After a create.** Once the ticket exists the step runs `ticketctl sprint add KEY --sprint ID --site S [--board B] --actor human:<user> --dry-run`, then with `--yes --expect-plan HASH2`; the human's yes on the create screen covers it because the sprint was on the screen. Before the `--yes` call the step writes its audit `attempted` record (with an `attempt_id` of ticket-create's own, no attempt object) and runs `begin_write`; it sets `ctx.sprint_ran` and, when it ends, `ctx.sprint_step` (`done` or `failed`), which `post-create` reads; `finish` closes the `attempted` record with `done`, `failed` or, when the answer is unknown, `unknown`. `unchanged` is success. `stale_ticket` is re-planned once. Any other answer (veto, escalation unanswered, rejected, closed sprint, unknown outcome) sets `sprint_failed`, keeps `created_key`, and exits 12 `partial` with the key and ticketctl's reason in `details`; an escalation asks the escalation question first. The `sprint.step` values are `none`, `pending`, `done` and `failed`. T11 sets `pending` in the same transaction as `created_key` when a sprint was requested; the step ends `done` or `failed`. A process that dies after T11 leaves `pending`, which `rest_status` reads as `sprint_failed`, and `create DRAFT_ID` then runs the sprint-only step.

**Sprint-only run.** `create DRAFT_ID --sprint S` on a `created` draft, or `create DRAFT_ID` on a `sprint_failed` draft (the stored sprint is used unless `--sprint` is given), runs only this step and needs a human. It accepts only `--sprint`, `--board`, `--site`, `--project` (equal to the stored value), `--dry-run` and the global flags; any other `create` flag exits 2 `invalid_combination`; `--board` without a sprint uses the stored sprint. It resolves the sprint, runs the `sprint add` dry-run, and shows a short screen drawn like the review screen: the facts hold the ticket key, the sprint id and the plan hash, and the gutter zone holds the URL, the sprint name, the board and ticketctl's warnings (for example `sprint_moved`), with the prompt `Add KEY to sprint? [y/N]`. A plan with empty `steps` (the ticket is already in the sprint) records `done` with no prompt and exits 0. Only `y` or `yes` runs `--yes --expect-plan`. Declining leaves the status unchanged (exit 20 `declined`). The sprint step is recorded in `sprint.step`, never as an attempt.

## Hooks

Hooks are configured in the tool's config (design guide §8). Each receives one JSON document on stdin and the environment `TICKET_CREATE_HOOK`, `TICKET_CREATE_ID` (the draft id) and `TICKET_CREATE_OBJECT_TYPE` (`draft`); they inherit the tool's environment minus the names in `credential_env`. Default timeout 30 seconds. `validate` warns when `credential_env` is empty.

Exit 13 escalates and any other non-zero exit vetoes (exit 11) for `pre-draft`; a timeout is a veto; `post-` hooks cannot undo. `async` is valid on `post-` hooks only. `event_id` is a fresh id (`ev-` plus 16 base32 characters) per hook invocation.

Execution (all in `hooks.py`, through the gateway): a hook is `/bin/sh -c CMD`, started in its own session and process group, which the tool kills when the timeout runs out, when a signal ends the call and when the call fails (the group is signalled only while its leader is unreaped). The environment is the tool's own minus `credential_env` plus the three variables; the ambient process environment is never read. The payload is the only data: no title, body, notes, seed, model text or run token is ever in a payload, an argument or the environment, every payload string passes the sanitizer, and a payload takes a closed field set per hook. Each output stream is cut at 64 KiB. `pre-` hooks run in order: exit 13 escalates and the remaining hooks still run, and any other non-zero exit, a timeout, a failure to start and an end by a signal veto at once (later hooks do not run); a veto wins over an escalation. The reason shown is the hook's stderr, sanitized, cut to 1024 characters and given as `details.hook_stderr` (with `details.hook` the hook's name, never its command). A `decision_id` (a string or a list of strings of the decision id grammar) in a JSON object on stdout is recorded in the `decision_ids` of the `hook_result` log event; any other stdout is ignored. Every hook invocation logs one `hook_result` event (`vetoed` true for a veto, `async` true for an async hook); a `post-` hook's failure or timeout is only logged. An `async` hook runs on a worker thread while the command goes on; the command waits for it, up to its own timeout, before it returns, and a command that ends by an error or a signal cancels it and kills its group, so no hook outlives the call. A returned error (a run that ends `failed` or `abandoned`, exit 20 to 22) is not a cancellation: the command still waits for an async hook, up to its own timeout, before it exits. A cancelled hook logs `timed_out` true (the log schema is closed) and its reason says it was cancelled. A signal that arrives while a `pre-` or `post-` hook runs kills the hook's group and still logs that hook's `hook_result` (`exit_code` null, `timed_out` false, `vetoed` false) before the call ends; for `draft` the call then exits 130, 129 or 143 and prints and writes nothing (Global flags), the draft staying as stored, with its audit record written and its lease released. **Known limitation:** "no hook outlives the call" holds for the hook's process group; a process that leaves the group with `setsid` is not tracked, and a detached child that keeps the hook's stdout open delays the call until the hook's timeout. The `draft` command runs `pre-draft` once, after T1 (the row and the lease exist) and before the prefetch, and `post-draft` once per hook after the store for every run that has a row; `post-create` is run by `create`'s finish step, and `draft --continue` runs `pre-draft` (with `continue` true) and `post-draft` through the same runner.

| Hook | Runs | Veto or escalation | Payload (beyond `tool`, `hook`, `object_type`, `object_id`) |
|---|---|---|---|
| `pre-draft` | before the session launches (Draft order step 2) | exit 11 on a veto, 13 on an escalation (a new draft's row is removed; a continued draft is left as it was) | `origin`, `site`, `project`, `type`, `mode`, `skill`, `has_seed`, `seed_bytes`, `continue` |
| `post-draft` | after every run that ends in `ready`, `failed` or `abandoned`, a failed `--continue` run included, and after an adopted run | none | `origin`, `status`, `failure`, `outcome`, `site`, `project`, `type`, `sizes` (`title`, `body`), `artifact_sha256`, `event_id` |
| `post-create` | after the create and sprint steps | none | `result` (`created`, `reused`, `partial`, `failed`, `unknown`), `site`, `project`, `key`, `sprint_step` (`none`, `done`, `failed`), `attempt` (`n`, `plan_sha256`; null for a sprint-only run and for `accept`), `event_id`, `dedupe_key` (the ticketctl key of the attempt, or null likewise) |

`post-create` does not run for a declined, blocked, `needs_human`, dry-run or error-before-the-write call. Payloads carry `reads_third_party: false` and `tainted: false`, ids, enums, counts, sizes and hashes, and never the title, body, notes or any model text. There is no `repo` or `labels` key (the draft has a repo; it is not part of the payload), so a gate on these hooks is scoped `*`. There is no `pre-create`: ticketctl's own `pre-create` hook runs after the human's confirmation and before the provider write, and a gate belongs there.

## Exit codes

| Exit | `code` | `reason` | Caller action |
|---|---|---|---|
| 0 | none | none | done |
| 1 | `internal` | `input_changed` (a stored input file changed before the write; nothing was sent) or null | report |
| 2 | `usage` | `stdin_conflict`, `invalid_combination`, `missing_seed`, `human_only`, `invalid_argument`, `missing_option`, `no_terminal` | fix the invocation |
| 2 | `invalid_config` | `invalid_config` | fix the config (`details.config_key`) |
| 10 | `draft_not_found` | null | no such draft |
| 11 | `vetoed` | null | a `pre-draft` hook or a lower tool vetoed (`details.hook`) |
| 12 | `tool_missing`, `tool_too_old` | null | install or upgrade (`details.tool`, `minimum`, `found`, `install`) |
| 12 | `skill_not_found` | null | check the skill name (`details.candidates` lists the plugin directories searched) |
| 12 | `unavailable` | `locked` for a held or lost lease, else null | retry later (`details.key` when a write call had returned: the ticket exists) |
| 12 | `lower_failed`, `outcome_unknown`, `partial`, `schema_newer` | null | `outcome_unknown`: run `create` again (same key); `partial`: the ticket exists, only the sprint step failed (`details.key`, `step`); `lower_failed`: `details.tool`, `lower_error` |
| 13 | `needs_human` | null | `create` or `discard` without a human, or the session asked for one |
| 13 | `escalated` | null | a hook asked for review: a ticketctl hook and the human declined the override, or a `pre-draft` or launch hook (nothing in ticket-create can answer those; `details.hook`) |
| 14 to 18 | `session_exited_unreported`, `session_killed`, `session_timeout`, `session_lost`, `session_failed` | null | the draft session's outcome |
| 20 | `refused` | `declined`, `draft_not_ready`, `draft_not_resumable`, `already_created`, `live`, `sprint_closed`, `no_sprint`, `attempt_recorded`, `retained` | by reason (`retained`: a draft still within its retention, which `prune` skips and never prints) |
| 21 | `ambiguous_draft`, `ambiguous` | null | a prefix (`details.candidates`), or a site, board or sprint |
| 22 | `artifact_missing`, `artifact_invalid`, `invalid_ticket_input`, `missing_required_fields` | the same word | the draft's content is missing or invalid; `invalid_ticket_input` is ticketctl's own validation on a dry-run (`details.lower_error`) |
| 129, 130, 143 | `usage` or none | null | SIGHUP, SIGINT or SIGTERM outside a session run when no write call may have landed (see Signals in Prompt and terminal rules); 130 is also Ctrl-C at a prompt (nothing changed). After a write call that may have landed the exit code is the write's, never one of these |

`details` keys are closed: `candidates`, `required_fields`, `existing_key`, `plan`, `attempt`, `lower_error`, `hook`, `hook_stderr`, `key`, `step`, `tool`, `minimum`, `found`, `install`, `config_key`. Warning codes are closed: `duplicate_candidates`, `body_near_limit`, `body_differs`, `existing_differs`, `previous_attempt_unknown`, `plan_differs`, `fixed_field_changed`, `assignee_account`, `form_facts_unavailable`, `credential_env_empty`, `mcp_inherited`, `profile_missing_deny`, `skill_unchecked` and `version_unreadable` (from `validate`, the kind check and the preflight), `teardown_failed` (from `draft`), plus ticketctl's plan warning codes passed through; `body_near_limit` is ticketctl's (above 90 percent of its limit). Signals are described in Prompt and terminal rules.

## Lower tool exits

| Call | Exit | ticket-create does | Attempt and status |
|---|---|---|---|
| `ticketctl create --yes` | 0 | records the key, URL and `reused` | `created` or `reused`; status `created` |
| | 11 | shows the vetoing hook's reason (sanitized) and exits 11 | `failed`; `rest_status` |
| | 12 with `error.outcome_unknown` true (any code, such as `provider_changed`, `timeout` or `unavailable`), 12 `outcome_unknown`, 12 `partial` (a write may have landed, which a create that has one provider call should never report) | exits 12 `outcome_unknown` with the attempt in `details` | stays `unknown` |
| | 12 other (`auth_required`, `bad_credentials`, `forbidden`, `rejected`, `unavailable`, `timeout`, `rate_limited`, `provider_changed`, with `outcome_unknown` false or absent) | shows the code and message (sanitized), exits 12 `lower_failed` (`rejected` on a `labels` error says the site refuses the dedupe label and the ticket can only be made through ticketctl directly) | `failed`; `rest_status` |
| | 13 `escalated` | the escalation question | `failed` (a second attempt follows on yes) |
| | 13 `confirmation_required`, 2, 20 `declined` | cannot happen with `--yes` and a correct call: exits 1 `internal` (a ticket-create bug; nothing was written) | `failed` |
| | any other exit and code | shows code and message (sanitized), exits 12 `lower_failed` | `failed` |
| | 20 `already_exists` | the `already_created` state | `failed` |
| | 21 | exits 21 with the candidates | `failed` |
| | 22, 10 | the `blocked` state | `failed` |
| | 1, signal (also an answer that ends in exit 129, 130 or 143, whatever it printed), unreadable output | exits 12 `outcome_unknown` with the attempt in `details` (the write may have landed, so the exit is never 1 and never a signal code) | stays `unknown` |
| `ticketctl create --dry-run`, `search`, `get`, `sprints list/show`, `sites` | 0 | used | none |
| | 20 `already_exists` (dry-run) | the `already_created` state | none |
| | 22, 10, 2 `invalid_combination`, 21 `ambiguous_field` on `create --dry-run` | the `blocked` state (the reason is the code) with the closed hint | none |
| | other 21 | exits 21 with the candidates | none |
| | 12 on a prefetch read or on `search` | the prefetch continues (a form read gives the warning `form_facts_unavailable`, a search or parent read leaves its block out); on `create --dry-run` exit 12 `lower_failed` | none |
| | 10 on `get` of the parent in `draft` | exit 2 `invalid_argument` naming `--parent` | none |
| `ticketctl sprint add` | 0 (`unchanged` too) | step done | `sprint.step: done` |
| | 11, 12, 13 (unanswered), 20 `sprint_closed`, 2, 21 | step failed: `sprint_failed` in a full create (exit 12); in a sprint-only run the exit passes through | `sprint.step: failed` |
| | 20 `stale_ticket` | re-plan once, then as above | none |
| `agent-spawn launch`, `resume` | 0, 13 to 18 | the Session outcomes table (an exit 13 with `phase: launch` and no run is below) | none |
| | 22 | cannot happen (no `--wait-timeout`) | none |
| | any exit that produced no run | the pre-run error rule of the Draft order, mapped as the next table | none |
| `agent-spawn show`, `list` (the agent lookup of Gate) | any failure other than exit 10 for a stored id, or two or more label hits | exit 12 `lower_failed` (`prune`: the draft is skipped, `list`: agent `unknown`); never read as no agent; the error carries `details.tool` only (no `lower_error`, no agent-spawn output); a missing program says it was not found | none |

An error before any run produced a session (agent-spawn ending a launch or resume with no run, or the kind check) maps as follows.

| agent-spawn or kind-check result | ticket-create exit | `code` | `details` |
|---|---|---|---|
| exit 11 | 11 | `vetoed` | `hook`, `lower_error` |
| exit 13 with `phase: launch` or `escalated` | 13 | `escalated` | `hook`, `lower_error`; the message says the review is outside this tool (`agent-spawn show` names the owner) |
| exit 10, 12, 20, 21, any other | 12 | `lower_failed` | `tool: agent-spawn`, `lower_error` (carries agent-spawn's own reason text) |
| kind check exit 0 but a wrong kind, `reads_third_party`, `would_refuse`, warnings or `fallback` | 12 | `lower_failed` | `tool: agent-spawn`, `lower_error` naming the signal |

Every lower tool's JSON is read tolerantly (unknown keys are ignored, a missing required key is a failure). Provider messages, hook stderr and `lower_error` text are untrusted and go through the sanitizer before printing.

## Output by exit code and error envelope

With `--json`, exit 0 prints the command's result object; an exit that adopted a run or built a plan prints that one object with the error as its `error` member; every other failure prints the envelope. The envelope is `{"error": {"code", "message", "reason", "retryable", "outcome_unknown", "draft_id", "details"}}`. `reason` is non-null for exits 2, 20 and 22. `details` carries only the closed keys listed under Exit codes; `message`, `lower_error`, `hook_stderr` and provider text are untrusted.

`draft` and `create` results carry the draft (id, status, origin, site, project, type, key and URL when created, the attempts) and, for a session, `agent_id`, `phase`, `outcome`, `end_reason` and `first_working_at`.

## Output sanitizing

Every untrusted string that leaves the process (human output, `--json` values, hook payload strings, logs) passes one sanitizer. It replaces C0 controls except newline and tab, DEL, C1 controls, bidirectional and isolate controls, zero-width and other format characters, the tag-character block, surrogates, private-use and unassigned code points, U+2028 and U+2029, non-space separators and variation selectors with `<U+XXXX>` markers, and also U+034F, U+115F, U+1160, U+16FE4, U+17B4, U+17B5, U+180B to U+180F, U+2800, U+3164, U+FFA0 and U+FFFC (so shown text equals the text ticketctl sends). It caps runs of combining marks at 8 (a cap on the length of a run, not on its width: the width of every row is counted by the Review screen's width rule, 2 cells for each code point other than printable ASCII) and, for non-screen output (hook and log text), truncates lines over 200 characters with `<...>`. Terminal output of model text follows the Review screen's layout rule instead of the truncation. The sanitizer is applied once, at the point of output.

## Objects

Draft: the stored fields of Draft record and statuses (without `run_token`), as printed by `show --json`, with `generation` and `sprint` (`selector`, `id`, `name`, `board`, `step`), `seed` (`type`, `parent`, `ticket_labels`, `has_seed`, `seed_bytes`) and `warnings` (`code`, `field`, `value`). Attempt: `n`, `generation`, `key`, `site`, `project`, `plan_sha256`, `body_sha256`, `started_at`, `outcome`, `attempt_id`, `ticketctl_attempt_id`, `ticket_key`. Both are defined in `schemas/defs.json`.

## Configuration

Config is YAML at `~/.config/ticket-create/config.yaml` with drop-ins in `config.d/*.yaml` (design guide §5; `XDG_CONFIG_HOME` is respected). Precedence: flags, then `repos.<id>`, then environment (the keys listed under Environment variables only), then global config, then defaults. Durations: `timeout` is a number of seconds or a number with `ms`, `s` or `m`; `retention.*` also accepts `h` and `d`. `setting_sources` entries are `user`, `project` and `local`.

The loader is stricter than a plain read of the schema in these ways, all of which exit 2 `invalid_config` naming the key. A bare `--config PATH` replaces `config.yaml` and disables the `config.d` drop-ins; a present `config.yaml` or `config.d` that is not a regular file or directory, or cannot be read, is an error (only a missing default file is not), and file-level errors use the key `config` with the file path in the message. The config file is at most 1 MiB, has no YAML aliases and no duplicate mapping keys, and reads numbers as YAML 1.2 decimals: `0x10`, `0o7`, `1_000` and `1:30` stay strings and fail an integer or duration check, and `010` is ten. Strings must be encodable as UTF-8 (no lone surrogates) and `me.name`, `model`, `editor` and a hook `cmd` must not contain NUL. `model` also has no control characters and no leading `-`. Absolute paths (`ticketctl.config`, `permission_profile`, `plugin_dirs`, `templates`) are 2 to 4096 characters with no NUL and no `..` component. A duration (`timeout`, `retention.*`) is greater than zero (`0` and `0s` are refused) and at most 100 years. A hook `timeout` is a bare integer of 1 to 600 seconds, or at most 9 digits followed by `ms`, `s` or `m` that come to 1 to 600 seconds. List entries must be unique after normalization, so `/a` and `/a/` in `plugin_dirs` are the same entry. A template or plugin directory that exists must be the right kind and owned by the user; a missing one is checked again at use. A relative `XDG_CONFIG_HOME` is ignored, and a relative `HOME` is replaced by the home directory from the password database. A dotted name such as `me.name` is not a key at top level or in `repos.<id>`: nest it. Error messages name the key and never echo a configured path or an environment value.

Environment values follow the same rules as file values with these additions: an empty value is an error (it does not unset the key), `duplicates.enabled` accepts only `true` or `false` in any letter case, and `duplicates.limit` accepts decimal digits only.

| Key | Default | Meaning |
|---|---|---|
| `me.name` | OS user | actor name for `human:<user>` |
| `ticketctl.config` | none | a ticketctl config file passed as `--config` |
| `ticketctl.site` | none | the default `--site` |
| `skill` | `ticket-create:draft-ticket` | the draft skill |
| `mode` | `interactive` | the default mode |
| `model`, `timeout` | none | passed to agent-spawn |
| `cwd` | none | `caller` or `session-dir`; null: the caller's directory (interactive), session-dir (headless) |
| `sandbox` | `off` | `--sandbox` |
| `setting_sources` | `[]` | `--setting-sources` |
| `permission_profile` | bundled file | `--permission-profile` |
| `env_allowlist` | `[]` | names added to the fixed base list |
| `credential_env` | `[]` | environment variable names removed from the environment of hooks and the editor (list the ticketctl token variable); a name the session always needs (`PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`, `TERM`, `TZ`, `LC_ALL`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_DATA_HOME`) is rejected, exit 2 `invalid_config`; `validate` warns while it is empty |
| `plugin_dirs` | `[]` | extra plugin directories |
| `templates` | none | map of type name or `default` to a template file; looked up by the fixed type (flag or default type), else by `default`; `repos.<id>.templates` entries replace same-key global entries |
| `projects.<site>/<KEY>.repo` | none | the repo id used when `--repo` is absent |
| `projects.<site>/<KEY>.default_type` | none | the type used when none is given |
| `duplicates.enabled`, `duplicates.limit` | `true`, `10` | the near-duplicate searches (limit 1 to 25) |
| `editor` | `$VISUAL`, `$EDITOR`, `vi` | the edit command |
| `retention.open`, `retention.done` | `30d`, `90d` | draft lifetimes from `updated_at`: `open` covers `drafting`, `ready`, `failed` and `abandoned`; `done` covers `created`, `sprint_failed` and `unknown` |
| `limits.artifact_bytes`, `limits.title_chars` | `262144`, `255` | reader caps (`artifact_bytes` 4096 to 1048576, `title_chars` 1 to 255) |
| `hooks` | none | the hooks listed under Hooks |

`projects` keys are `<site>/<KEY>` (a site name contains no `/`). `repos.<id>` may override `skill`, `templates`, `sandbox`, `setting_sources`, `env_allowlist`, `plugin_dirs`, `permission_profile`, `cwd` and `model`; it may not set `hooks`, `ticketctl.*`, `editor` or `credential_env`, because a repository-level setting must never select a program to run or a place to send credentials. A template path or plugin directory must be absolute and owned by the user. The template is delivered as an input file named `template.md`.

## Environment variables

Config keys take `TICKET_CREATE_<KEY>` (nested keys joined with `__`) for `mode`, `model`, `timeout`, `duplicates.enabled`, `duplicates.limit` and `retention.*` only; other keys are not read from the environment because the environment is often set by repository tooling and a repository-level value must never select a program or a place to send credentials. The tool reads `VISUAL`, `EDITOR`, `TERM`, `PATH`, `HOME` and `XDG_CONFIG_HOME` and `XDG_STATE_HOME`. It passes no credential of its own: ticketctl reads its own token variable, which must be listed in claude-session's `secret_env` so a draft session never receives it, and in `credential_env` so hooks and the editor do not inherit it.

## Labels

Agents get `owner=ticket-create`, `draft=<draft_id>` and, when there is a repo, `repo=<id>` (the repo id is claude-session's: `host/<path>`, see Draft order step 1). ticket-create finds an agent by its stored `agent_id`; labels are used only when none is stored (the process died before the launch result was read), and then only for exactly one agent of kind `draft-ticket` that is not torn down (`agent-spawn list --label owner=ticket-create --json`); two or more are a lookup error, never "no agent", and so is any agent-spawn failure (see Gate). `discard` and `prune` tear down only the agent found this way. Ticket labels (Jira labels) are separate: `--ticket-label` and the artifact's `labels`. They are never agent labels and never contain whitespace.

## Files

All under `~/.local/state/ticket-create/` (`XDG_STATE_HOME` respected), directories mode 0700, files 0600: `state.db` (private SQLite, WAL), `log.jsonl` and `audit.jsonl` (public contracts), `prompts/`, `results/`, `tmp/` (random names, deleted when the call ends; `prune` removes entries older than a day in all three). The state directory, `state.db`, `log.jsonl` and `audit.jsonl` are opened `O_NOFOLLOW` and checked to be owned by the caller. `log.jsonl` and `audit.jsonl` are append-only JSON lines: one record is one compact ASCII line written with a single `write` call on an `O_APPEND` descriptor while an exclusive `flock` is held (waiting at most 5 seconds, then the write fails as busy), which also covers reading the last `seq`; a record is at most 8192 bytes. `seq` starts at 1 and grows by one per record in each file, across processes. A failed or short write is cut off again, and a half line left by a crash is stepped over by starting the next record on a new line (readers skip it). `audit.jsonl` is fsynced after every record, `log.jsonl` is not. Neither file is rotated or truncated by ticket-create (awkit reads `audit.jsonl` by byte offset); the user archives them.

Conservative clarifications of those rules: a directory or file the caller owns whose mode differs is set to exactly 0700 or 0600 (a mode that locks the caller out, such as 0400 or 0000, is repaired the same way), and missing parent directories are created at 0700 whatever the umask. A foreign owner, a symlink, a FIFO or other non-regular file, an extra hard link, or a non-regular, foreign-owned or hard-linked `-wal`, `-shm` or `-journal` sidecar exits 1 `internal`, as does a corrupt or foreign SQLite file. When another process holds the database and the open does not get it within 5 seconds in total, the open exits 12 `unavailable` with a null `reason`. A relative `HOME` or `XDG_STATE_HOME` is ignored, as for `XDG_CONFIG_HOME`.

A writer finds the next `seq` by scanning backwards from the end of the file for the last valid record. The scan stops, and the append fails closed with a write error (`cannot find the last sequence number`, nothing written), when it has examined 4096 candidate lines or 16 MiB of tail without finding one; a file whose tail is that much foreign or damaged text needs manual repair, because the sequence number must not restart.

## Audit and log

`audit.jsonl` has one `attempted` record just before each `ticketctl create --yes` and `sprint add --yes` call and an outcome record after it, paired by `attempt_id` (ticket-create's own; `finish` closes every `attempted` record the call opened, with `unknown` when the answer is not known and with `failed` and code `not_sent` when the call was never started), plus one `outcome` record per `draft` run and one per `accept` (no `attempted` record: there was no write call). A `draft` record has `target` the draft id, `inputs` `draft_id`, `origin` and `agent_id` (when known), and `result.outcome` `ready`, `abandoned`, `failed` (with the closed error code in `result.code`) or `unknown` (the run could not be read: the draft stays `drafting`); an error before a session existed leaves no draft and no record. A failed audit write of a `draft` outcome record never changes the result: it is a notice in the plain-text output of a stored draft (`warning: the audit record could not be written`), and `--json` and `--result-file` carry no notice for it. Fields: `ts`, `actor`, `decision_id` (list), `phase` (`attempted`, `outcome`), `attempt_id`, `action` (`create`, `sprint_add`, `draft`), `target` (`<site>/<project>` or the draft id), `inputs` (`draft_id`, `dedupe_key`, `plan_sha256`, `body_sha256`, `origin`, `overrides` (the closed list of Draft record and statuses), `override_count`, `override_escalation` (null or `ticketctl`), `agent_id`), `result` (`key`, `reused`, `ticketctl_attempt_id`, `outcome`, `code`), `seq`. `result.outcome` is one of `attempted`, `created`, `reused`, `accepted`, `failed`, `unknown`, `done` (sprint), `ready`, `abandoned`. `log.jsonl` records each command with counts and hashes; its events are `command`, `hook_result`, `lower_call`, `session`, `draft_state`, `lease` and `warning`, each written when its thing happens (a command ends, a hook returns, a lower tool call ends, a session outcome is read, a status changes, a lease is acquired, released, taken over, lost or stalled, a warning is raised). Neither file holds the title, body, notes or any model text, and neither holds secrets. Both writers check every record against a closed shape before touching the file (a mirror of `schemas/audit.json` and `schemas/log.json`, kept equal by tests) and refuse a record that has an unknown member or a value outside its pattern or enum. The shapes limit values to the closed character sets and lengths of the schemas (ids, hashes and closed codes), not to a closed list of words, so a caller must pass only fixed codes and never a title, a body, a note, an error message or model text. The runtime is stricter than the schemas in a few places, which is not a schema change: `exit_code` is within the signed 64-bit range, `seq` is at most 2^53, an integer field refuses an integer-valued float such as `1.0`, and a line with a trailing newline inside a value is refused by the patterns. An `attempted` record needs an `attempt_id`, an action of `create` or `sprint_add` and the result `{"outcome": "attempted"}`; an `outcome` record never says `attempted`. A failed audit write raises a distinct error that `create` maps to exit 1 (step 6, before any state change); a failed log write never changes a command's result. The `lease` events are written at `info` for `acquired` and `released` and `warn` for `taken_over`, `lost` and `stalled`. The finish step of `create` writes `warning` events (level `warn`, a `draft_id`, no other text) with the closed codes `audit_outcome_failed` (an outcome record could not be written; the other records are still closed), `lease_hold_failed` (the lease could not be kept renewed while `post-create` ran; the hook ran without renewal) and `finish_<part>_failed` for `<part>` one of `delete_workdir`, `close_records`, `post_create`, `release_lease`, `wait_hooks`, `close_terminal` and `close_store` (a part raised an unexpected error; the later parts still ran). These are log codes only, not members of the result `warnings` enum. Clarifications: the deferral of SIGINT, SIGHUP and SIGTERM in `create` lasts until the output and the `--result-file` are written, so a signal in that window never changes the exit code; an async `post-create` hook is cancelled (its group killed) on a signal exit and on an internal-error exit, and waited for on every other exit; an unexpected error after a write may have landed exits 12 `outcome_unknown`, not 1 `internal`.

## Concurrency

A per-draft lease is taken by `draft` (new and `--continue`), `create`, `discard` and `prune`, after the gate of Gate has run (a live draft is refused with exit 20 before any lease is taken: any status for `--continue`, `discard` and `prune`, `drafting` for `create`). A lease row holds the PID, the process start time, the expiry and a random `token` set at each acquisition. Its time to live is 60 seconds and a background thread of the holder renews it every 20 seconds, including while the process waits for a session or a prompt. Every transaction that changes a draft (T3, T5, T6, T9 to T18 of the Transitions table, `discard`, `prune`) is conditional on `token = mine`; a transaction that finds another token changes nothing and the call exits 12 `unavailable` (`locked`) before any ticketctl call. Freshness uses the larger of the monotonic and the wall-clock age of the last successful renewal (a negative age counts as zero): before the transaction of T10 and before a `sprint add --yes`, the holder refuses to continue (exit 12 `unavailable`) when that age is more than the time to live, so a forward step of the wall clock can make a holder refuse until its next renewal, within 20 seconds, while a wall clock stepped backwards never makes a stale lease fresh. A lease is taken over when its holder (PID plus start time) is dead or its expiry passed by more than one time to live; a takeover logs `taken_over` and a failed renewal is logged as `stalled`. If the compare-and-set fails after a write call returned, ticket-create still writes the audit outcome record, prints the key and exits 12 `unavailable` naming the key in `details.key`. A contended lease is exit 12 `unavailable` (`locked`) for `create`, `--continue` and a draft in any status other than `drafting`; `discard` refuses a draft whose lease is held with exit 20 `live` (one reason for in use); `prune` skips it. Two `draft` runs for different drafts do not interact. `list` and `show` take no lease.

## Dependencies

| Tool | Binding | Minimum | Install | Used for |
|---|---|---|---|---|
| ticketctl | A | `0.30.0` (the first release with `create`; `sprint add`, `sprints`, `search --text-file`, `sites resolve` and `validate` came earlier) | `uv tool install git+https://github.com/agent-workflow-kit/ticketctl` | the only writer: `create`, `sprint add`, and reads (`search`, `get`, `sprints`, `sites`, `validate`); its plan carries the final body as a Markdown string |
| agent-spawn | A | `0.34.0` (ticket-create's own pin: the first release with `launch --result-file`, `--no-implicit-done`, `--placement here` and `list --label`) | `uv tool install git+https://github.com/agent-workflow-kit/agent-spawn` | `launch`, `show`, `list`, `teardown`, `resume` |
| claude-session | none (through agent-spawn) | 0.45.0 (ticket-create's own pin: the version whose dry-run plan carries `tools` and which this interface was verified against; agent-spawn itself requires only the interface version 0.1.0, and 0.43.0 for `--implicit-done`) | installed for agent-spawn | its `secret_env` must name ticketctl's token variable; `notes_context` runs `memoctl context` |
| wtctl | none (agent-spawn requires it even with no worktree) | the version agent-spawn requires | installed for agent-spawn | worktree handling for agent-spawn |

A missing sibling exits 12 `tool_missing` naming its install command; one below its pinned minimum exits 12 `tool_too_old`.

## Upgrades

The state database has a version and only additive migrations; a database newer than the tool exits 12 `schema_newer`, and that refusal changes nothing on disk (no mode, no sidecar, no checkpoint). Exception: when a crashed database has a `-wal` but no `-shm` and the database plus `-wal` exceed 16 MB, the version probe may recreate the `-shm`; the main file and `-wal` stay unchanged. Below that size the probe reads a private temporary copy and creates nothing next to the database. Config keys are added, never repurposed.

## Residual risks

- The draft session is a trusted, unsandboxed run (the `draft-ticket` kind is not third-party-reading). Text it is shown (seed, duplicate titles, a parent summary) is fenced but can steer its output and its tool use; its permission profile denies the dangerous tools and the human watches it, and a replaced profile or sandbox setting is the user's own choice. Text from a third party given as a headless seed can steer the session without a human watching.
- The `draft-ticket` kind inherits MCP servers and claude-session has no per-call switch, so a connector that writes tickets bypasses the screen unless the kind is configured `mcp: none` or the profile denies `mcp__*` (the bundled profile does); the kind check warns `mcp_inherited` while the kind's profile inherits them.
- A shell profile that exports the ticketctl token gives every shell command of the session the token; keep the token in a file sourced only by ticketctl.
- A hijacked session with one approved write can plant a shim on `PATH` or edit a template or plugin file.
- Nothing stops a process that can write to the terminal's input queue after the prompt is shown; the flush and the fixed layout cover input that arrived earlier.
- A process with the same user id can read `state.db`, the prompts and the drafts, and can edit the config.
- ticketctl's confirmation is not a boundary against a caller that can allocate a pty; ticket-create's boundary is that the draft session is not given the credential and is told not to run ticketctl.
- claude-session keeps the prompt as delivered, the staged inputs (seed text, template) and the frozen artifact for 30 days after the automatic teardown and after `forget`; `discard` prints `claude-session forget --purge ID`.
- `--idea TEXT` and inline `--set` values are visible in `ps`; use `--idea-file` for anything sensitive.
- An unattended headless draft spends the user's model tokens and its cost is not recorded (interactive runs report no `cost_usd`).
- A process of the same user can swap an input file between ticket-create's digest check and ticketctl's read; the digest check narrows that window, and ticketctl does not accept `/proc/self/fd` paths.

## Platform notes

Linux and WSL are tested; macOS is a local checklist (`/dev/tty`, termios restore, the editor). The interactive draft needs no tmux. Python 3.12 or later.
