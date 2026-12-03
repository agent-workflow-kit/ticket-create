# ticket-create

Drafts tickets with an interactive Claude session and creates them after one explicit confirmation.

## Status

Pre-release (0.x). The commands below are implemented and tested offline. The steps in this README have not yet been followed on a clean machine against a live ticket system; the release notes will say when they have.

## Layer

L2 (composite). Works fully standalone; it does not need the `awkit` harness.

## What it does

- `ticket-create draft` runs a Claude session of kind `draft-ticket` in your terminal, interviews you about the ticket and stores the result as a draft with an id.
- `ticket-create create <draft_id>` shows the draft on a review screen, lets you edit it, and after one explicit `yes` creates the ticket through ticketctl, optionally adding it to a sprint.
- Creating a ticket needs a human at a terminal and always asks. There is no option to skip the question.
- The draft skill and the template are configurable: your organization's ticket format lives in your own config or skill, not in this repository.

## Install

Python 3.12 or later, Linux or WSL (macOS is a local checklist, not yet verified). The Claude Code CLI must be installed and logged in, because every draft runs a Claude session.

```sh
uv tool install git+https://github.com/agent-workflow-kit/ticket-create
```

The picker `ticket-create browse` is optional and needs Textual. Install it with the `tui` extra; without it `browse` exits 2 with this hint and every other command works as before.

```sh
uv tool install 'ticket-create[tui] @ git+https://github.com/agent-workflow-kit/ticket-create'
```

Then run `ticket-create validate` right away: it checks the config, the sibling tools and the skill before you start a draft.

### Required siblings

ticket-create calls these programs; none is imported. A missing one is reported with its install command (exit 12 `tool_missing`), an old one with the minimum (exit 12 `tool_too_old`).

| Tool | Minimum | Install |
|---|---|---|
| [ticketctl](https://github.com/agent-workflow-kit/ticketctl) | 0.30.0 | `uv tool install git+https://github.com/agent-workflow-kit/ticketctl` |
| [agent-spawn](https://github.com/agent-workflow-kit/agent-spawn) | 0.34.0 | `uv tool install git+https://github.com/agent-workflow-kit/agent-spawn` |

agent-spawn in turn needs [claude-session](https://github.com/agent-workflow-kit/claude-session) (0.45.0 or later) and [wtctl](https://github.com/agent-workflow-kit/wtctl) installed, even for a draft with no worktree. Configure ticketctl for your ticket system first; ticket-create only reads its `sites` and `--config` (see ticketctl's own README).

[memoctl](https://github.com/agent-workflow-kit/memoctl) is optional and is not called by ticket-create: when `--repo` is known, claude-session's `notes_context` can load your notes into the draft session through it. See [Dependencies](docs/interface.md#dependencies).

## Keep the token away from the draft session

Two lists protect your ticket-system token, and they protect different processes. Set both.

- `secret_env` is claude-session's config key (`~/.config/claude-session/config.yaml`). List the variable that ticketctl reads its token from (the `token_env` of your ticketctl site, and its `email_env` if you use one). claude-session then never passes it to the draft session, so the model cannot read it.
- `credential_env` is ticket-create's own key. List the same names. It removes them from the environment of hooks and the editor only; ticketctl, which ticket-create starts to write the ticket, keeps its own environment and so its token. `validate` warns while it is empty.

The bundled permission profile also denies `ticketctl`, `agent-spawn`, `ticket-create` and `mcp__*` to the session, so only ticket-create writes to the ticket system. That is guidance for a cooperative session, not a sandbox; see [Residual risks](docs/interface.md#residual-risks) and keep the token out of your shell profile.

## Configure

The config is `~/.config/ticket-create/config.yaml` (`XDG_CONFIG_HOME` is respected) plus drop-ins in `config.d/*.yaml`. Every key, with its default and a comment, is in [config.example.yaml](config.example.yaml); the rules are in [Configuration](docs/interface.md#configuration). Unknown keys are refused.

The draft prompt lists the project's open sprints and open epics, so the session can offer a parent; `prefetch.sprints` and `prefetch.epics` (both on by default) switch those reads off, and `epic_type` (default `Epic`) names the issue type the epic list searches for.

A minimal config for one project:

```yaml
ticketctl:
  site: my-site                  # a site name from your ticketctl config
credential_env: [MY_TICKET_TOKEN]   # the variable ticketctl reads its token from
projects:
  my-site/KEY:                   # <site>/<project key>
    default_type: Task
```

Only `mode`, `model`, `timeout`, `duplicates.*` and `retention.*` can also come from `TICKET_CREATE_*` environment variables. Then run the offline checks:

```sh
ticket-create validate
```

`validate --probe` also asks ticketctl and agent-spawn what they would do (no model call, no write). It is the check to run after an upgrade.

## First draft

```sh
ticket-create draft --idea "login page times out after a minute"
```

This starts an interactive Claude session (the skill `ticket-create:draft-ticket`) in your terminal. Answer its questions; when you agree with the draft the session ends and the draft is stored. On a terminal you are then asked `Review and create now? [y/N]`. Pass `--no-review` to stop after storing, or `--mode headless` with `--idea` or `--idea-file` for an unattended draft (it needs no terminal, but a model reads the seed without you watching).

`--dry-run` prints the plan (site, project, skill, prefetch counts) and launches nothing.

To keep your terminal free, run the session in a tmux window: `ticket-create draft --placement window` (or `placement: window` in the config, optionally with `term_placement`, the termctl placement name; `--term-placement NAME` on one call). It needs tmux 3.2 or newer and termctl, which agent-spawn uses to open the window; the command waits in your terminal until the session ends, and then everything is as above. A window draft can be started with no terminal on stdin or stdout, but the review offer and `create` still ask you at a terminal, so a caller with none leaves the draft stored for you. `draft --continue` reuses the draft's placement unless you pass `--placement`. The default stays `here`, and the window placement has not been verified against a live run yet.

## Review and create

```sh
ticket-create create DRAFT_ID
```

`DRAFT_ID` is the full id or any unique prefix of at least 6 characters. The review screen shows what ticketctl will send (its plan), the warnings and the near-duplicates. At the prompt `Create this ticket? [y/N]` press `e` to edit the title and body in your editor (`editor`, else `$VISUAL`, `$EDITOR`, `vi`). When some text is cut from the screen the prompt changes to `K item(s) are cut. v shows them in full, e edits, anything else cancels:`; it offers only `v` (read the cut text in full) and `e`, and `y` is refused until the text has been shown. Only `y` or `yes` writes the ticket; nothing, including `--json` or an `auto:` actor, skips the question. Flags such as `--type`, `--parent`, `--ticket-label`, `--sprint` and `--set NAME=VALUE` override the draft before you confirm.

`create --dry-run` runs everything up to the question and prints the plan. If a call fails after the ticket may exist, run `create` again: the same dedupe key finds the ticket instead of making a second one.

## Manage drafts

- `ticket-create list` shows drafts newest first (`--all` includes created ones); `show DRAFT_ID [--body]` prints one.
- `ticket-create discard DRAFT_ID...` deletes drafts and tears down their parked agent; `prune` deletes drafts past `retention.open` and `retention.done` and sweeps old temporary files. There is no cron block: run `prune` by hand.
- A draft shown as `orphan` lost its process; continue it with `ticket-create draft --continue DRAFT_ID`.
- `ticket-create validate [--probe]` checks the config, siblings, skill and templates.
- `ticket-create export --audit` and `export --log` print the public records.

- `ticket-create browse` opens a terminal picker over your drafts (needs the `tui` extra, below): `enter` shows a draft, `c` runs `create` on it, `o` runs `draft --continue`, `x` runs `discard`, `p` and `P` run `prune --dry-run` and `prune`, `/` filters, `q` quits and `?` lists the keys. Every key runs the command of the same name, so `create` still shows its own review screen and asks its own `y`. With `--result-file PATH`, `c` and `o` only write `{"intent", "selected"}` and exit, so a script or another TUI can run the command itself. Keys and rules: [Browse picker](docs/interface.md#browse-picker).

Every flag is in [Commands](docs/interface.md#commands).

## Exit codes and troubleshooting

The full table is in [Exit codes](docs/interface.md#exit-codes). With `--json` every failure prints an error envelope with a `code`, a `reason` and a closed set of `details`.

- 10 `draft_not_found`: no draft has that id. A prefix shorter than 6 characters is 2 `invalid_argument`; a prefix that matches several drafts is 21 `ambiguous_draft`.
- 12 `tool_missing` or `tool_too_old`: install or upgrade the sibling named in `details`.
- 12 `skill_not_found`: the skill was not found in the plugin directories searched; check `skill` and `plugin_dirs`.
- 2 `no_terminal`: an interactive draft in this terminal needs one; use `--placement window` or `--mode headless` with a seed.
- 2 `tui_missing` or `no_terminal` from `browse`: install the `tui` extra, or run it in a terminal.
- 12 `lower_failed` with `details.tool` `termctl`: the window could not be opened (no tmux, tmux too old, no server); use `--placement here` or `--mode headless`.
- 13 `needs_human`: `create` and `discard` ask a human; run them in a terminal.
- 14 to 18: the draft session did not report (quit, killed, timed out, lost, failed). The message names `draft --continue DRAFT_ID`.
- 20 `refused`: see the `reason` (`already_created`, `draft_not_ready`, `live`, `declined`, ...).
- 22: the draft's content is missing or invalid, or a required field is missing; `create --dry-run` names the required fields.
- 12 `outcome_unknown` after a write: the ticket may exist. Run `create` again for the same draft.

## Hooks

`pre-draft`, `pre-create`, `post-draft` and `post-create`; see [Hooks](docs/interface.md#hooks). `pre-create` runs after your yes and before anything is written, sees only draft state (origin, generation, earlier attempts, plan hash, warning codes, never ticket text) and can only veto (exit 11) or ask you once more (exit 13). A gate that needs only what ticketctl's payload holds still belongs in ticketctl's own `pre-create` hook.

## Where things live

Under `~/.local/state/ticket-create/` (`XDG_STATE_HOME` is respected), private to you (directories 0700, files 0600): `state.db` (the drafts, private), `log.jsonl` and `audit.jsonl` (public append-only records with no titles, bodies or model text, printed by `export`), and short-lived `prompts/`, `results/` and `tmp/`. ticket-create never rotates the two JSON-lines files; archive them yourself. The draft session's own frozen artifact is kept by claude-session; `discard` prints the `claude-session forget --purge ID` command that deletes it early. See [Files](docs/interface.md#files).

## The plugin

`plugin/` is a Claude Code plugin named `ticket-create` with the default skill `ticket-create:draft-ticket` and the bundled permission profile. ticket-create passes it to every draft session itself; you do not install it. Replace the skill with `skill` or `--skill`, add your own plugin directories with `plugin_dirs`, and replace the profile with `permission_profile` (`validate` warns when a replacement stops denying the dangerous tools).

## Documentation

- [awkit architecture](https://github.com/agent-workflow-kit/awkit-docs/blob/main/architecture.md)
- [awkit design guide](https://github.com/agent-workflow-kit/awkit-docs/blob/main/design-guide.md)
- [interface](docs/interface.md), [design](docs/design.md), [plan](docs/plan.md)

## License

MIT — see LICENSE.
