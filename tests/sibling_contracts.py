"""The registry of what ticket-create relies on from its sibling tools (issue #45).

``docs/contracts.md`` shows this registry as a table (``python -m tests.sibling_contracts``
prints the table block) and ``tests/test_sibling_contracts.py`` keeps the two equal, checks that
every cited test and pinned copy exists and that every fact is covered or marked unverified.

A fact is ``pinned`` when a pinned schema copy or a test covers it, and ``unverified`` when the
sibling's published documents do not state it (or ticket-create has no guard for it); an
unverified fact names what is missing in ``note``.
"""

# ruff: noqa: E501
from __future__ import annotations

from dataclasses import dataclass

# The sibling versions whose documents and schemas the facts below were read from; they equal
# tests/schemas/PINS.json.
DOC_VERSIONS = {
    "ticketctl": "0.42.2",
    "agent-spawn": "0.38.3",
    "claude-session": "0.45.4",
    "memoctl": "0.29.2",
}

SC = "test_sibling_contracts.py"
TC = "test_ticketctl_client.py"
SE = "test_session.py"
PS = "test_pinned_schemas.py"
FK = "test_fakes.py"
LD = "test_links_design.py"
PF = "test_prefetch.py"


@dataclass(frozen=True)
class Fact:
    id: str
    tool: str
    fact: str
    source: str
    pins: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    status: str = "pinned"
    note: str = ""


FACTS: tuple[Fact, ...] = (
    # --- ticketctl ----------------------------------------------------------------------
    Fact(
        "T-01",
        "ticketctl",
        "`create`, `search`, `get`, `sprints`, `sprint add`, `sites resolve` and `validate --probe` "
        "accept every flag ticket-create sends, in the `--flag=value` form, with text only in files",
        "Global flags, create, search, sprints, sprint add, validate",
        tests=(
            f"{SC}::test_every_ticketctl_flag_the_client_can_send_is_documented",
            f"{SC}::test_the_create_and_sprint_add_calls_use_only_their_documented_flags",
            f"{TC}::test_the_plan_call_passes_files_never_text",
            f"{TC}::test_config_and_site_flags_use_the_equals_form",
        ),
    ),
    Fact(
        "T-02",
        "ticketctl",
        "`--yes` needs `--expect-plan`, and `create --yes` also `--dedupe-key`; `--dry-run` needs neither; "
        "`--override-escalation` is human-only (an `auto:` actor exits 2 `human_only`), and ticket-create "
        "sends it only on the one retry after a human said yes to an escalation, with a `human:` actor",
        "Human actions, Exit codes (2 `yes_requires_expect_plan`, `dedupe_key_required`, `human_only`)",
        tests=(
            f"{SC}::test_override_escalation_is_only_sent_when_asked_and_never_by_a_plan_call",
            f"{SC}::test_every_ticketctl_yes_call_carries_expect_plan_and_a_create_carries_the_dedupe_key",
            f"{TC}::test_the_write_call_argv",
            f"{TC}::test_the_write_call_refuses_a_bad_plan_hash",
            f"{TC}::test_the_write_call_refuses_a_missing_dedupe_key",
        ),
    ),
    Fact(
        "T-03",
        "ticketctl",
        "The `create --dry-run` plan: `action`, `steps`, `changes[]`, `warnings`, `dedupe_key`, "
        "`dedupe_match` and `plan_sha256`; unknown keys may appear",
        "Plan object, schemas/cli/plan.json, create.json",
        pins=("ticketctl/cli/plan.json", "ticketctl/cli/create.json"),
        tests=(
            f"{PS}::test_sample_validates_against_pinned_schema",
            f"{PS}::test_ticketctl_create_schema_accepts_plan_and_result",
            f"{TC}::test_a_ready_plan_exposes_the_description_and_the_hash",
            f"{TC}::test_a_plan_missing_a_required_key_is_lower_failed",
            f"{TC}::test_plan_ignores_unknown_keys",
        ),
    ),
    Fact(
        "T-04",
        "ticketctl",
        "The plan's `description` change carries the final body as one Markdown string, with "
        "ticketctl's attribution paragraph first for an `auto:` actor (mandatory) and, for a `human:` "
        "actor, only when `attribution.enabled` (default true)",
        "Plan object (rich-text `from` and `to` are the rendered Markdown), Attribution",
        tests=(
            f"{SC}::test_the_recorded_plan_has_a_string_description_change",
            f"{TC}::test_the_description_is_the_to_of_the_description_change_even_when_not_first",
            f"{TC}::test_a_plan_whose_description_is_missing_or_not_a_string_is_lower_failed",
        ),
        note="the live check of V-13 remains",
    ),
    Fact(
        "T-05",
        "ticketctl",
        "A dedupe hit: the dry-run plan has empty `steps` and `dedupe_match`, or exits 20 "
        "`already_exists` (`details.existing_key`); a keyed `create --yes` that finds its own "
        "ticket exits 0 with `reused: true`",
        "Dedupe (Create), Plan object, Result object",
        pins=("ticketctl/cli/result.json", "ticketctl/cli/error.json"),
        tests=(
            f"{TC}::test_an_empty_plan_with_a_dedupe_match_is_already_created_with_the_key",
            f"{TC}::test_dry_run_exit_20_already_exists_is_already_created_with_the_existing_key",
            f"{TC}::test_row_exit_0_reused",
            f"{TC}::test_row_exit_20_already_exists",
            f"{TC}::test_an_empty_plan_whose_match_is_not_a_key_is_already_created_without_a_key",
        ),
        note="`dedupe_match` is still documented as a provider id or a key (the ask on "
        "ticketctl#31 for a key and a URL is open); ticket-create treats a non-key as no key",
    ),
    Fact(
        "T-06",
        "ticketctl",
        "The `create --yes` result: `key`, `url`, `reused` (and `result`, `changed`)",
        "Result object, schemas/cli/result.json",
        pins=("ticketctl/cli/result.json",),
        tests=(
            f"{TC}::test_row_exit_0_created",
            f"{TC}::test_f10_exit_0_with_no_url_member_is_unknown",
        ),
    ),
    Fact(
        "T-07",
        "ticketctl",
        "The exit codes 0, 1, 2, 10, 11, 12, 13, 20, 21, 22 and 130 (an interrupt prints no "
        "envelope); a success schema only with exit 0",
        "Exit codes, Output by exit code",
        pins=("ticketctl/cli/error.json",),
        tests=(
            f"{SC}::test_the_ticketctl_exits_the_lower_table_names_are_documented",
            f"{SC}::test_the_lower_table_names_only_exit_and_reason_pairs_ticketctl_documents",
            f"{SC}::test_the_lower_table_gives_each_create_exit_its_meaning",
            f"{PS}::test_ticketctl_success_schemas_need_exit_zero",
            f"{PS}::test_ticketctl_error_envelope_needs_a_non_zero_exit",
            f"{PS}::test_ticketctl_interrupt_prints_no_envelope",
            f"{TC}::test_row_exit_12_outcome_unknown",
            f"{TC}::test_row_exit_13_escalated",
            f"{TC}::test_row_exit_21_ambiguous",
        ),
    ),
    Fact(
        "T-08",
        "ticketctl",
        "The error envelope: `code`, `reason`, `retryable`, `outcome_unknown` (a boolean), `details` "
        "with `candidates`, `required_fields`, `existing_key`, `hook`, `hook_stderr`, `field_errors`",
        "Error envelope, schemas/cli/error.json",
        pins=("ticketctl/cli/error.json",),
        tests=(
            f"{TC}::test_f1_exit_12_with_the_outcome_unknown_flag_keeps_a_create_unknown",
            f"{TC}::test_f1_a_flag_that_is_not_the_boolean_true_does_not_count",
            f"{TC}::test_blocked_missing_required_fields_maps_to_its_own_code",
            f"{TC}::test_row_exit_12_rejected_on_labels_says_the_site_refuses_the_dedupe_label",
            f"{TC}::test_the_form_probe_with_the_probe_type_lists_the_candidates",
        ),
    ),
    Fact(
        "T-09",
        "ticketctl",
        "`search --text-file` is a phrase match; the output is `{tickets, truncated}`",
        "search, schemas/cli/search.json",
        pins=("ticketctl/cli/search.json",),
        tests=(
            f"{TC}::test_search_passes_the_phrase_by_file_and_lists_rows",
            f"{TC}::test_search_flags_a_truncated_listing",
        ),
    ),
    Fact(
        "T-10",
        "ticketctl",
        "`get KEY` prints `{tickets, errors}`; a missing single ticket is exit 10",
        "get, schemas/cli/get.json",
        pins=("ticketctl/cli/get.json",),
        tests=(
            f"{TC}::test_get_returns_the_ticket_fields_it_needs",
            f"{TC}::test_get_exit_10_is_none",
            f"{TC}::test_get_with_no_ticket_for_the_key_is_a_failure",
        ),
    ),
    Fact(
        "T-11",
        "ticketctl",
        "`sprints list` prints `{site, sprints}` (at most 500, by ascending id), `sprints show ID` "
        "prints `{site, sprint}` (exit 10 when missing), an ambiguous board is exit 21",
        "sprints, schemas/cli/sprints-list.json, sprints-show.json",
        pins=("ticketctl/cli/sprints-list.json", "ticketctl/cli/sprints-show.json"),
        tests=(
            f"{TC}::test_sprints_list_and_show",
            f"{TC}::test_sprints_show_exit_10_is_none",
            f"{TC}::test_sprints_list_ambiguous_is_exit_21_with_candidates",
        ),
    ),
    Fact(
        "T-12",
        "ticketctl",
        "`sprint add KEY --sprint ID` plans and writes under `--expect-plan`; an empty `steps` is "
        "`unchanged`; exit 20 `sprint_closed` and `stale_ticket`",
        "sprint add|remove KEY, schemas/cli/sprint-add.json",
        pins=("ticketctl/cli/sprint-add.json",),
        tests=(
            f"{TC}::test_sprint_add_plan_argv_and_parse",
            f"{TC}::test_sprint_add_plan_with_no_steps_means_already_in_the_sprint",
            f"{TC}::test_sprint_add_write_argv",
            f"{TC}::test_sprint_add_unchanged_is_done",
            f"{TC}::test_sprint_add_write_exits",
        ),
    ),
    Fact(
        "T-13",
        "ticketctl",
        "`sites resolve KEY` prints `{key, site, rule}` offline; several candidate sites are exit 21",
        "sites, schemas/cli/sites-resolve.json, sites.json",
        pins=("ticketctl/cli/sites-resolve.json", "ticketctl/cli/sites.json"),
        tests=(
            f"{TC}::test_sites_resolve_returns_the_site",
            f"{TC}::test_sites_resolve_ambiguity_is_exit_21_with_the_site_names",
        ),
        note="`sites resolve --project P` exists since 0.32.0; ticket-create still sends a "
        "placeholder key (`P-1`), which every version accepts",
    ),
    Fact(
        "T-14",
        "ticketctl",
        "`validate --probe` prints `{valid, probe, warnings, sites}` and exits 0 whenever it ran",
        "validate, schemas/cli/validate.json",
        pins=("ticketctl/cli/validate.json",),
        tests=(
            f"{TC}::test_validate_probe_reports_problems_and_bad_queries",
            f"{TC}::test_validate_probe_missing_required_key_is_a_failure",
        ),
    ),
    Fact(
        "T-15",
        "ticketctl",
        "The dedupe key grammar `[A-Za-z0-9._:@/-]{1,128}`, the actor grammar "
        "`(human|auto):[A-Za-z0-9._@-]{1,64}` and at most 16 `--decision-id` (more is exit 2 `invalid_argument`)",
        "Identifiers, Human actions",
        tests=(f"{SC}::test_our_grammars_fit_ticketctls_dedupe_key_and_actor",),
    ),
    Fact(
        "T-16",
        "ticketctl",
        "The default whole-command deadline is 120 s and excludes the confirmation and pre hooks",
        "Reliability (Timeouts), Config",
        tests=(f"{TC}::test_f3_the_write_budget_is_above_ticketctls_own_deadline",),
    ),
    Fact(
        "T-17",
        "ticketctl",
        "Minimum 0.30.0: `create` (0.30.0), `sprint add` (0.27.0), `get` (0.17.0), `sprints` (0.18.0), "
        "`search` (0.16.0), `sites resolve` (0.10.0) and `validate --probe` (0.13.0) all exist there",
        "CHANGELOG 0.42.2, docs/interface.md at v0.30.0",
        tests=(f"{SC}::test_the_dependency_minimums_cover_the_flags_we_use",),
        note="the v0.30.0 interface document already names `dedupe_key`, `dedupe_match`, "
        "`plan_sha256`, `reused`, `existing_key`, `dedupe_key_required` and the Plan and Result objects",
    ),
    Fact(
        "T-18",
        "ticketctl",
        "The sprint selector rules: `open` is the board's one active sprint (several are exit 21 "
        "`ambiguous_sprint`), `next` is the future sprint with the earliest non-null `start`, "
        "else the lowest id; a closed sprint is exit 20 `sprint_closed`",
        "sprint add|remove KEY",
        tests=(
            "test_create_sprint.py::test_several_active_sprints_are_exit_21_with_the_candidates",
            "test_create_sprint.py::test_next_is_the_earliest_start_else_the_lowest_id",
            "test_create_sprint.py::test_a_closed_sprint_is_exit_20_sprint_closed",
        ),
        note="ticketctl has had `sprints resolve open|next` since 0.31.0 for these rules; "
        "ticket-create keeps its own copy, so a change of the rules in `sprint add` must change "
        "these tests",
    ),
    Fact(
        "T-19",
        "ticketctl",
        "`search --project P --type T --status-category new --status-category indeterminate "
        "--limit N --fields key,title,status`, with no text and no board, prints the search result "
        "`{tickets, truncated, next, count}`; repeated filter flags are ORed and the type is an "
        "issue type name",
        "search, Search result, schemas/cli/search.json",
        pins=("ticketctl/cli/search.json",),
        tests=(
            f"{TC}::test_search_by_type_lists_rows_with_no_text_file",
            f"{TC}::test_search_refuses_a_type_outside_the_type_grammar",
            f"{PF}::test_open_epics_are_searched_by_type_and_status_category",
        ),
        note="the v0.30.0 interface document already lists `--type` and `--status-category`; "
        "that a site's epic type is named `Epic` is V-20 (design.md)",
    ),
    Fact(
        "T-20",
        "ticketctl",
        "`sprints list --project P --state active|future --limit N` without `--board` derives the "
        "board from the project (its scrum boards, else the site's only project): no board is exit "
        "10, several are exit 21 `ambiguous_board`, a cut-off lookup is exit 12 "
        "`lookup_incomplete` and a board without sprints is exit 22 `invalid_value`",
        "sprints, schemas/cli/sprints-list.json",
        pins=("ticketctl/cli/sprints-list.json",),
        tests=(
            f"{TC}::test_sprints_list_by_project_and_state_passes_no_board",
            f"{PF}::test_an_unresolvable_board_leaves_the_sprints_out_with_no_failure",
            f"{PF}::test_open_sprints_are_listed_active_first_then_future",
        ),
        note="the exit codes are documented, not live-checked (V-20)",
    ),
    Fact(
        "T-21",
        "ticketctl",
        "`link add KEY --type NAME --direction inward|outward --other KEY2` plans and writes one link "
        "under `--expect-plan` (all three options required, no default direction; `outward` means "
        "`KEY` is the source of the type's outward phrase); the plan has one `add_link` step and one "
        "`links` change, or empty `steps` (`unchanged`) when the link exists; the hooks are `pre-link` "
        "and `post-link`; there is no `link list` (`get --fields links` reads them)",
        "link add|remove KEY, Plan object, Hooks, schemas/cli/link-add.json, link-remove.json",
        pins=("ticketctl/cli/link-add.json", "ticketctl/cli/link-remove.json"),
        tests=(
            f"{LD}::test_the_pinned_link_schemas_exist_and_are_the_pinned_release",
            f"{LD}::test_the_two_link_schemas_differ_only_in_name_and_title",
            f"{LD}::test_the_pinned_plan_names_the_link_actions_steps_and_hooks_the_design_relies_on",
            f"{LD}::test_a_link_add_plan_and_result_validate_and_a_missing_step_key_does_not",
        ),
        note="`link remove` is pinned only to complete the pair: ticket-create never calls it "
        "(D-38); ticketctl's live check W22 is pending upstream (V-21)",
    ),
    Fact(
        "T-22",
        "ticketctl",
        "An unknown or ambiguous link type, or a link of a ticket to itself, is exit 22 `invalid_value` "
        "with the known names in `details.candidates` and nothing sent; an unreadable link list is "
        "exit 12 `provider_changed` with nothing sent; a missing ticket, type or link is exit 10",
        "link add|remove KEY (Naming a link, Unreadable data)",
        pins=("ticketctl/cli/error.json",),
        tests=(
            f"{LD}::test_an_unknown_link_type_is_exit_22_with_the_candidates",
            "test_create_links.py::test_a_failed_link_stops_the_step_and_names_the_links_done",
            "test_create_links.py::test_a_definite_refusal_is_a_failed_link_with_its_code",
        ),
        note="the exit table of the link commands is pinned as data in `tests/links_design.py`; "
        "the mapping (a failed link, the audit code, no new write) is tested in "
        "`test_create_links.py`",
    ),
    Fact(
        "T-23",
        "ticketctl",
        "Minimum for the link step 0.37.0: the first release with `link add|remove` and the hook "
        "family `pre-link` and `post-link`; the table minimum 0.30.0 stays for every draft without links",
        "CHANGELOG 0.37.0, docs/interface.md `link add|remove KEY`",
        tests=(
            f"{LD}::test_the_dependency_text_gates_the_link_minimum_by_use_and_names_the_pending_live_check",
        ),
        note="the version is the issue comment's (ticketctl PR 99); the CHANGELOG itself is not "
        "copied here, so only ticket-create's own text is pinned",
        status="pinned",
    ),
    # --- agent-spawn --------------------------------------------------------------------
    Fact(
        "A-01",
        "agent-spawn",
        "`launch` accepts every flag ticket-create passes (`--kind`, `--mode`, `--placement here`, "
        "`--wait`, `--no-implicit-done`, `--no-promote`, `--result-file`, `--label`, ...)",
        "Launch flags, Global flags",
        tests=(
            f"{SC}::test_the_launch_flags_are_documented_by_agent_spawn",
            f"{SE}::test_the_headless_argv_is_the_golden_list",
            f"{SE}::test_the_interactive_argv_is_the_golden_list_with_every_optional_flag",
            f"{SE}::test_the_launch_flags_equal_the_interface_table",
        ),
    ),
    Fact(
        "A-02",
        "agent-spawn",
        "`resume` accepts the flags ticket-create passes and refuses `--repo`, the worktree flags "
        "and `--ephemeral`",
        "resume, Resume order step 1",
        tests=(
            f"{SC}::test_the_resume_flags_are_documented_and_none_is_refused",
            f"{SE}::test_the_resume_argv_passes_every_safety_flag_and_nothing_a_resume_refuses",
            f"{SE}::test_the_interactive_resume_argv_places_here_and_has_no_wait_flags",
        ),
    ),
    Fact(
        "A-03",
        "agent-spawn",
        "The launch and resume result object (`agent`, `phase`, `outcome`, `end_reason`, `exit_code`, "
        "`run`, `first_working_at`, `warnings`), and a headless `--wait` exits with the run's "
        "outcome code (V-17)",
        "launch, Outcome table, schemas/cli/launch.json, resume.json",
        pins=(
            "agent-spawn/cli/launch.json",
            "agent-spawn/cli/resume.json",
            "agent-spawn/defs.json",
        ),
        tests=(
            f"{PS}::test_sample_validates_against_pinned_schema",
            f"{SE}::test_a_done_run_comes_from_the_result_file_with_its_report",
            f"{SE}::test_a_headless_wait_exit_equals_the_runs_outcome_code",
        ),
        note="the live run of V-17 remains",
    ),
    Fact(
        "A-04",
        "agent-spawn",
        "`--result-file` receives exactly what `--json` prints, atomically with mode 0600, for any "
        "exit; a write failure is only a warning (V-7)",
        "Result file",
        tests=(
            f"{SC}::test_the_result_file_mode_is_the_documented_one",
            f"{FK}::test_result_file_receives_the_same_json_atomically",
            f"{FK}::test_result_file_equals_form_and_error_exit",
            f"{FK}::test_result_file_write_failure_is_a_warning_not_a_failure",
            f"{SE}::test_a_result_file_that_cannot_be_written_is_only_a_warning_and_show_is_used",
        ),
        note="the mode is a documented constant checked against ticket-create's own fake; "
        "agent-spawn's behavior is not run",
    ),
    Fact(
        "A-05",
        "agent-spawn",
        "Exits: the result object for 0, 11 to 18 and 22; the error envelope for 1, 2, 10, 11, 12, 13, "
        "20 and 21; 13 to 18 are the run's outcome",
        "Exit codes, Output by exit code, schemas/cli/error.json",
        pins=("agent-spawn/cli/error.json",),
        tests=(
            f"{PS}::test_agent_spawn_error_envelope_is_allowed_for_the_documented_exits",
            f"{PS}::test_agent_spawn_error_envelope_is_never_printed_for_success_or_wait_outcomes",
            f"{PS}::test_agent_spawn_result_object_is_allowed_for_documented_exits",
            f"{SE}::test_exits_that_produced_no_run_follow_the_pre_run_table",
        ),
    ),
    Fact(
        "A-06",
        "agent-spawn",
        "The `launch --dry-run` plan: `agent_settings.kind`, `reads_third_party`, `would_refuse` and "
        "`warnings` (pinned), and `session_plan` as claude-session's own plan, which agent-spawn's "
        "schema leaves untyped and ticket-create reads for `session_plan.warnings`, "
        "`session_plan.profile.mcp` and `session_plan.profile.fallback`; exit 0, or 20 when refused",
        "launch, schemas/cli/launch-dry-run.json",
        pins=("agent-spawn/cli/launch-dry-run.json",),
        tests=(
            f"{SE}::test_a_passing_kind_check_returns_no_warnings_and_passes_no_result_file",
            f"{SE}::test_a_misspelled_kind_exits_zero_with_signals_and_is_refused",
            f"{SE}::test_a_plan_without_session_plan_warnings_is_refused",
            f"{SE}::test_inherited_mcp_is_the_warning_mcp_inherited_not_a_failure",
            f"{PS}::test_agent_spawn_read_commands_need_exit_zero_and_dry_run_zero_or_twenty",
        ),
        status="unverified",
        note="`session_plan.warnings`, `.profile.mcp` and `.profile.fallback` are claude-session's "
        "dry-run output; missing: a pinned copy of claude-session's cli/exec-dry-run.json and "
        "kinds.json",
    ),
    Fact(
        "A-07",
        "agent-spawn",
        "The `resume --dry-run` plan has `resume: true` and `would_refuse`",
        "resume, schemas/cli/launch-dry-run.json",
        pins=("agent-spawn/cli/launch-dry-run.json",),
        tests=(f"{SE}::test_the_resume_check_needs_a_resume_document_and_no_refusal",),
    ),
    Fact(
        "A-08",
        "agent-spawn",
        "`show AGENT_ID` prints `agent` and `runs[]` (with `run`, `mode`, `outcome` and "
        "`first_working_at`); an unknown agent is exit 10",
        "show, schemas/cli/show.json",
        pins=("agent-spawn/cli/show.json",),
        tests=(
            "test_gate.py::test_a_stored_id_is_looked_up_with_show_and_never_with_list",
            "test_gate.py::test_a_stored_id_whose_show_exits_10_is_no_agent",
            f"{SE}::test_show_last_run_carries_the_mode_and_number_and_refuses_a_run_that_is_not_newer",
        ),
    ),
    Fact(
        "A-09",
        "agent-spawn",
        "`list --label k=v` (repeatable, ANDed) prints `{agents}`, ordered by `created` descending "
        "(newest first, ties by `agent_id`), without torn-down agents unless `--status` is given",
        "list, schemas/cli/list.json",
        pins=("agent-spawn/cli/list.json",),
        tests=(
            "test_gate.py::test_without_a_stored_id_the_labels_decide",
            "test_gate.py::test_two_label_hits_are_a_lookup_error_never_no_agent",
            "test_gate.py::test_torn_down_other_kind_and_foreign_label_hits_are_not_candidates",
        ),
    ),
    Fact(
        "A-10",
        "agent-spawn",
        "`teardown AGENT_ID` exits 0 (prints the teardown object) or 10 (no such agent); other "
        "exits are failures",
        "teardown, schemas/cli/teardown.json",
        pins=("agent-spawn/cli/teardown.json",),
        tests=(
            f"{SC}::test_the_teardown_exits_we_accept_are_documented",
            "test_manage.py::test_discard_tears_down_the_parked_agent_and_prints_the_forget_hint",
            "test_manage.py::test_discard_teardown_exit_10_counts_as_gone",
            "test_manage.py::test_discard_failed_teardown_keeps_the_row",
        ),
    ),
    Fact(
        "A-11",
        "agent-spawn",
        "The label grammar (key and value characters, `agent` and `kind` reserved) that "
        "`owner=ticket-create`, `draft=<id>` and `repo=<id>` must fit",
        "Labels",
        tests=(f"{SC}::test_our_labels_fit_the_agent_spawn_label_grammar",),
    ),
    Fact(
        "A-12",
        "agent-spawn",
        "The `--actor` and `--decision-id` grammars (and at most 32 decision ids; ticket-create keeps to "
        "ticketctl's 16)",
        "Global flags",
        tests=(
            f"{SC}::test_our_actor_and_decision_ids_fit_agent_spawn",
            f"{SE}::test_a_decision_id_that_fails_its_grammar_is_refused",
            f"{SE}::test_more_decision_ids_than_the_limit_are_refused",
        ),
    ),
    Fact(
        "A-13",
        "agent-spawn",
        "`--placement here` is interactive only and needs a terminal on stdin and stdout "
        "(exit 2 otherwise); it implies `--wait`; the interactive launch prints one result line (V-18)",
        "Launch flags (`--placement`)",
        tests=(
            f"{SE}::test_an_interactive_launch_without_a_terminal_exits_2_no_terminal",
            f"{SE}::test_the_interactive_launch_prints_one_result_line_and_writes_the_file",
        ),
        status="unverified",
        note="the tests assert ticket-create's own fake and messages only; missing: a pinned "
        "copy or constant of agent-spawn's `--placement here` rules, and the live run of V-18",
    ),
    Fact(
        "A-14",
        "agent-spawn",
        "The agent id grammar `ag-[a-z2-7]{8}`",
        "Identifiers, schemas/defs.json",
        pins=("agent-spawn/defs.json",),
        tests=(f"{SC}::test_the_agent_id_grammar_is_the_pinned_one",),
    ),
    Fact(
        "A-15",
        "agent-spawn",
        "Minimum 0.34.0: `--implicit-done` flags (0.34.0), `--placement here` (0.25.0), `--placement window` and `--term-placement` (0.22.0), "
        "`list`/`show` and labels (0.16.0), `wait` and result files (0.14.0); `--no-implicit-done` "
        "needs claude-session 0.43.0",
        "CHANGELOG 0.38.3, Launch flags",
        tests=(f"{SC}::test_the_dependency_minimums_cover_the_flags_we_use",),
    ),
    Fact(
        "A-16",
        "agent-spawn",
        "`first_working_at` (launch and resume results, `show` runs) is null for a run that never "
        "reached `working`; with exit 14 it tells a wrong skill from a quit session (V-2)",
        "launch (`first_working_at`), show, schemas/cli/launch.json",
        pins=("agent-spawn/cli/launch.json", "agent-spawn/cli/show.json"),
        tests=(
            "test_outcomes.py::test_row_exit_14_interactive_that_never_worked_carries_the_wrong_skill_hint",
            f"{SE}::test_an_interactive_exit_14_without_a_file_uses_show",
        ),
        note="the live check of V-2 remains",
    ),
    Fact(
        "A-17",
        "agent-spawn",
        "A launch that escalates exits 13 with `phase: launch` and no run, and ends there; "
        "ticket-create passes no `--override-escalation`",
        "Launch order, Output by exit code",
        tests=(
            f"{SE}::test_an_escalation_message_names_where_the_owner_can_be_found",
            f"{SE}::test_a_launch_phase_run_with_an_outcome_exit_is_not_a_pre_run_error",
            f"{SE}::test_the_launch_flags_equal_the_interface_table",
        ),
        status="unverified",
        note="the tests assert ticket-create's own fake and messages only; missing: a pinned "
        "agent-spawn example of the exit 13 `phase: launch` envelope",
    ),
    Fact(
        "A-18",
        "agent-spawn",
        "wtctl is needed whenever the launch's cwd is real (not `--cwd session-dir`), also with "
        "`--worktree none`, because it finds the records of the cwd; a missing one exits 12 "
        "`tool_missing` (V-8); ticket-create checks it for every launch",
        "Concepts, Launch order (tool resolution)",
        tests=(
            f"{SC}::test_every_launch_needs_wtctl_unless_its_cwd_is_the_session_directory",
            "test_siblings.py::test_a_missing_agent_spawn_names_the_wtctl_requirement",
        ),
        status="unverified",
        note="the cited tests assert a constant against itself and our own message; the agent-spawn "
        "rule (wtctl needed when `--worktree` is not `none`, and otherwise whenever the cwd-records "
        "lookup needs it) is not copied from a pinned excerpt; ticket-create checks wtctl on every "
        "launch, which is stricter",
    ),
    Fact(
        "A-19",
        "agent-spawn",
        "`--placement window` hosts an interactive run in a termctl window (tmux 3.2 or newer) and "
        "is agent-spawn's default for an interactive launch, so ticket-create passes the placement "
        "every time; `--wait` and `--result-file` work for any placement and a window needs no "
        "terminal on the caller (the `here` usage checks apply to `here` only); "
        "`--term-placement NAME` goes to `termctl open --placement` (V-22); tmux 3.2 or newer is "
        "termctl's floor (its interface, tmux checks), not agent-spawn's; agent-spawn ignores "
        "`--placement` with a headless run and warns, so ticket-create's `invalid_combination` "
        "for a placement flag with a headless run is stricter",
        "Launch flags (`--placement`, `--term-placement`), Launch order (place), resume",
        tests=(
            f"{SC}::test_the_window_flags_are_documented_by_agent_spawn",
            f"{SE}::test_a_window_launch_passes_placement_wait_and_the_term_placement",
            f"{SE}::test_a_window_resume_passes_placement_wait_and_the_term_placement",
            f"{SE}::test_a_window_launch_needs_no_terminal_and_reads_the_result_file",
        ),
        status="unverified",
        note="the tests assert ticket-create's own fake and argument vectors; the live run of V-22 "
        "remains",
    ),
    Fact(
        "A-20",
        "agent-spawn",
        "A window that cannot be opened is an error that names termctl as the failing tool: exit "
        "12 `failed` or `tool_missing` with `tool: termctl` (`lower_code` `tmux_missing`, "
        "`tmux_too_old` or `server_unavailable`), or exit 2 `usage` with `tool: termctl` "
        "(`not_supported`), before any run exists",
        "Launch order (window preflight, tool resolution), schemas/cli/error.json (`tool`, "
        "`lower_code`); agent-spawn's own `--dry-run` runs the window preflight too, so the kind check "
        "of a real draft can return it",
        pins=("agent-spawn/cli/error.json",),
        tests=(
            f"{SE}::test_a_termctl_failure_in_a_window_is_one_fixed_error_without_lower_text",
            f"{SE}::test_the_same_failure_without_a_window_is_the_ordinary_lower_failed",
            "test_draft_window.py::test_a_window_the_kind_check_cannot_open_is_the_same_fixed_error",
            "test_draft_continue.py::test_the_resume_check_of_a_window_continuation_maps_a_termctl_failure",
        ),
        status="unverified",
        note="the envelope shape is pinned; that a missing tmux really produces it is the live "
        "run of V-22; agent-spawn's interface says exits 1 and 2 print an envelope, and the fake "
        "and the pinned-schema tests allow it at both",
    ),
    # --- claude-session -----------------------------------------------------------------
    Fact(
        "C-01",
        "claude-session",
        "The built-in kind `draft-ticket`: trusted (`reads_third_party` false), `implicit_done` true, "
        "`mcp` inherit, `cwd` caller, `notes_context` true",
        "config.example.yaml (kinds.draft-ticket), Built-in kinds",
        tests=(
            f"{SC}::test_the_draft_ticket_kind_defaults_the_launch_assumes",
            f"{SE}::test_a_misspelled_kind_exits_zero_with_signals_and_is_refused",
            f"{SE}::test_inherited_mcp_is_the_warning_mcp_inherited_not_a_failure",
        ),
    ),
    Fact(
        "C-02",
        "claude-session",
        "The run's outcome object, which agent-spawn relays: `phase`, `outcome`, `end_reason`, "
        "`exit_code`, `report` with `status`, `implicit`, `summary`, `reason` and `artifact` "
        "(`name`, `path`, `sha256`, `size`)",
        "Outcome object, schemas/cli/outcome.json",
        pins=("claude-session/cli/outcome.json",),
        tests=(
            f"{SC}::test_the_run_fields_we_read_exist_in_claude_sessions_outcome_schema",
            f"{SC}::test_the_recorded_run_matches_claude_sessions_report_and_outcome_enums",
        ),
    ),
    Fact(
        "C-03",
        "claude-session",
        "The report and artifact are frozen when ingested (a copy at `report.artifact.path`, "
        "hashed by `sha256`, `size` in bytes); a headless clean exit without a report is "
        "`report.implicit: true`, `status: done`, `summary: null`",
        "Artifact contract for callers, Outcome mapping",
        pins=("claude-session/cli/outcome.json",),
        tests=(
            "test_outcomes.py::test_row_done_with_an_implicit_report_is_implicit_done_exit_22",
            "test_outcomes.py::test_a_file_changed_after_the_report_is_a_sha_mismatch_invalid",
            "test_outcomes.py::test_a_file_of_another_size_than_reported_is_invalid",
        ),
        note="the frozen file's mode 0600 in a mode 0700 directory is live-verified only (V-5)",
    ),
    Fact(
        "C-04",
        "claude-session",
        "The outcome to exit code table: done 0, blocked and needs-input 13, exited-unreported 14, "
        "killed 15, timeout 16, lost 17, failed 18",
        "Outcome mapping, schemas/cli/outcome.json (exit_code_rules)",
        pins=("claude-session/cli/outcome.json",),
        tests=(
            f"{SC}::test_the_outcome_exits_of_the_interface_table_are_claude_sessions",
            "test_outcomes.py::test_every_row_of_the_interface_table_has_a_case_here",
        ),
    ),
    Fact(
        "C-05",
        "claude-session",
        "`secret_env` (default none) strips the named variables from every kind; only the kind's "
        "`env.allow` unlocks one, never a per-call `--env-allow`; `--env-allowlist-only` (always "
        "passed by ticket-create) replaces `env.allow` and turns off inheritance, so no `secret_env` "
        "variable is passed, even one the kind's `env.allow` names (V-6)",
        "Config (secret_env), Launch flags (--env-allow, --env-allowlist-only)",
        tests=(
            f"{SC}::test_secret_env_is_never_unlocked_by_us",
            f"{SE}::test_the_token_like_variable_is_removed_and_not_named_in_the_argv",
            f"{SE}::test_the_session_env_copies_only_named_variables_without_credentials",
        ),
        note="that the user's `secret_env` names ticketctl's token variable is the user's config; "
        "the live check of V-6 remains",
    ),
    Fact(
        "C-06",
        "claude-session",
        "A kind with `notes_context` runs `notes_context_cmd` (default `memoctl context`) at session "
        "start with `--repo=<id>` (left out without a repo) and one `--label=k=v` per session label; "
        "the default source is `startup`",
        "Config (notes_context_cmd, notes_context_sources)",
        tests=(f"{SC}::test_the_notes_context_command_gets_labels_and_repo_memoctl_accepts",),
    ),
    Fact(
        "C-07",
        "claude-session",
        "`claude-session exec` appends the report and escalation instructions, so the skill carries "
        "none; the permission profile is a settings fragment whose `${CSESSION_DIR}` is expanded and "
        "which allows `claude-session report`",
        "Session directory (instructions.md), Config (permission profiles)",
        tests=(
            "test_bundled_plugin.py::test_the_skill_text_has_no_report_or_escalation_instructions",
            "test_bundled_plugin.py::test_the_profile_allows_only_the_report_command_and_the_artifacts_directory",
            "test_bundled_plugin.py::test_the_profile_is_a_closed_settings_fragment",
        ),
    ),
    Fact(
        "C-08",
        "claude-session",
        "`--input-file` stages the file at `inputs/<run>/<basename>` (readable, write-denied) and the "
        "SessionStart line lists the input paths (V-19)",
        "Launch flags (--input-file), SessionStart context line",
        tests=(
            "test_bundled_plugin.py::test_the_template_staged_for_the_session_is_named_as_the_prompt_says",
        ),
        status="unverified",
        note="the test asserts only that ticket-create names the staged template as its prompt says; "
        "missing: a pinned copy of claude-session's staging and SessionStart line rules, and the "
        "live check of V-19",
    ),
    Fact(
        "C-09",
        "claude-session",
        "`--env-allowlist-only` takes plain names matching `[A-Za-z_][A-Za-z0-9_]*` (no patterns such "
        "as `LC_*`)",
        "Launch flags (--env-allowlist-only)",
        tests=(f"{SC}::test_our_env_names_fit_claude_sessions_env_grammar",),
    ),
    # --- memoctl ------------------------------------------------------------------------
    Fact(
        "M-01",
        "memoctl",
        "`memoctl context --repo=<id> [--label=k=v]...` is the command claude-session runs; "
        "it only reads, and exits 10 with empty text when there are no notes",
        "context",
        tests=(f"{SC}::test_the_notes_context_command_gets_labels_and_repo_memoctl_accepts",),
    ),
    Fact(
        "M-02",
        "memoctl",
        "The `context --json` output: `text`, `note_ids`, `shown`, `eligible`, `omitted`",
        "context, schemas/cli/context.json",
        pins=("memoctl/cli/context.json", "memoctl/defs.json"),
        tests=(f"{SC}::test_memoctl_context_output_validates_against_the_pinned_schema",),
    ),
    Fact(
        "M-03",
        "memoctl",
        "The repo id grammar (claude-session's) and the label grammar (agent-spawn's), so a valid "
        "ticket-create repo id and label are valid for `context`",
        "Identifiers and grammars",
        tests=(f"{SC}::test_our_repo_grammar_fits_memoctls",),
    ),
    Fact(
        "M-04",
        "memoctl",
        "`draft-ticket` is in memoctl's default `context.author_kinds`, so a draft session's notes "
        "would be shown to later sessions; ticket-create never runs memoctl and its profile denies "
        "`memoctl add`, `delete` and `cron`",
        "Config (context.author_kinds), context",
        tests=(
            f"{SC}::test_ticket_create_never_runs_memoctl",
            f"{SC}::test_the_profile_denies_the_memoctl_writes_because_draft_notes_are_shown",
            "test_bundled_plugin.py::test_the_profile_denies",
        ),
    ),
    Fact(
        "M-05",
        "memoctl",
        "A repo id longer than 255 characters is refused by `memoctl add` (exit 2) and gives "
        "`context` exit 10; a label value is at most 256 characters",
        "Identifiers and grammars, context",
        tests=(
            f"{SC}::test_our_repo_limit_is_memoctls_and_fits_the_agent_spawn_label_value",
            "test_draft.py::test_an_over_long_repo_id_never_reaches_agent_spawn_or_any_gateway_call",
        ),
    ),
)

COLUMNS = ("ID", "Fact", "Sibling document (version)", "Pinned copy", "Covering tests", "Status")


def _cell(items: tuple[str, ...]) -> str:
    return "<br>".join(f"`{item}`" for item in items) if items else "none"


def render_table() -> str:
    lines = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
    for f in FACTS:
        version = DOC_VERSIONS[f.tool]
        status = f.status if not f.note else f"{f.status}: {f.note}"
        row = (
            f.id,
            f.fact.replace("|", "\\|"),
            f"{f.tool} {version}, {f.source}".replace("|", "\\|"),
            _cell(f.pins),
            _cell(f.tests),
            status.replace("|", "\\|"),
        )
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


if __name__ == "__main__":
    print(render_table())
