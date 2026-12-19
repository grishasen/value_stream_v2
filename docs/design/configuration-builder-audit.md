# Configuration Builder audit plan

Use this plan to find incorrect catalog changes, lost work and places where
analysts need implementation knowledge to complete a task. It describes planned
checks. Record observed defects and proposed changes separately.

Start with [Configuration Builder](../guides/configuration/builder.md). Include
Build entry, Data Load and Reports at the points where users cross page
boundaries. Repeat shared editor and recipe checks in
[AI Configuration Studio](../guides/configuration/ai-config-studio.md) with
model calls off. Builder applies to the workspace. Studio edits a draft before
its separate workspace review. Keep those boundaries visible in every test.

## 1. Establish a reproducible baseline

Record the commit, dependency versions, navigation flag, browser, viewport and
fixture version. Run the initial selection below and record failures, skips
and durations before changing code. Extend the selection for each affected
reader, processor, expression, chart and query path.

```sh
uv run pytest -q \
  tests/unit/test_phase5_builder.py tests/unit/test_builder_checkpoint.py \
  tests/unit/test_builder_regressions.py \
  tests/unit/test_config_canonical.py tests/unit/test_ui_navigation.py \
  tests/unit/test_authoring_instrumentation.py tests/unit/test_kpi_recipes.py \
  tests/unit/test_business_kpi_recipes.py tests/integration/test_ai_studio_release_journey.py
```

Use a fresh temporary workspace per scenario. Prepare a valid empty catalog,
a copy of the demo catalog with synthetic data, a catalog with broken references
and a large catalog with similar labels and legacy tile ID collisions. Never
reuse another session's checkpoints or credentials. Capture the initial four
catalog files and optional `ai.yaml`, including which files are absent.

Track each case by task, fixture, editor mode and transition. Record the
expected result, existing test name, observed result and evidence. Mark cases
passed, failed, blocked or untested. Cover every supported kind at least once
using the runtime registries. Pair less common options and explicitly combine
high-risk conditions such as restore, changed catalog and destructive action.

## 2. Run two end-to-end tasks first

1. **Change one metric safely.** Set up two metrics on one processor, a formula
   depending on one metric and a tile for each. Change only the first metric's
   label. Leave the step, return, apply, reload and export. Compare the parsed
   catalog with an independently prepared expected change. Only the label
   should change. IDs, bindings, values and processor computation hash must
   remain stable. Repeat with a calculation change requiring new state. Check
   the impact shown before Apply and preserve the other metric's meaning.
2. **Build the first report.** From an empty catalog, configure a file source,
   day and channel grouping, a processor, a rate and a KPI card. Add a trend
   chart separately in the full editor. Use a
   synthetic day with two clicks, three explicit negatives and one unclassified
   event. Specify clicks divided by classified events. Expect 2/5 (40%).
   Split the events across two channels with different denominators to catch
   averaging rates. Compare recipe and manual definitions where supported.
   Apply must leave ingestion idle. Start it explicitly, check the result
   through the query layer and report, then rerun the same input. Counts must
   stay stable and provenance must match the applied computation.

For both tasks, inspect the proposed change, saved YAML, fresh session and
rendered result. A successful validation alone cannot establish metric meaning.

## 3. Exercise failure and recovery across all nine steps

| Area | Trigger | Evidence of correct behavior |
|---|---|---|
| Workspace Health | Missing column, out-of-order transform, corrected sample | Identify the failing field and step. Reload clears only resolved errors. Sample validation remains reachable when blocked. |
| Sources | Duplicate ID, no matches, CSV/Parquet switch, changed pattern, rename `pyChannel` to `Channel` and back | No implicit overwrite or read on opening Create. Stale samples are identified. Downstream selectors reflect the effective schema. |
| Dimensions | Two sources with partially overlapping fields, extend existing processors | Show exactly which groupings will change. Preserve unrelated groups and skip unavailable fields. |
| Processors | Change kind, grain, state or filter, then cancel and retry | No stale incompatible state. Show affected consumers and any automatically created metrics. |
| Metrics | Switch processor or kind, invalid ID, duplicate label, missing recipe state, zero denominator | Keep the intended target clear. Explain blocked Apply and distinguish zero from undefined. Check numerator, denominator and unit. |
| Reports / Tiles | Visual to Raw YAML and back, duplicate, move to occupied path, change page settings | Review and write the same path and metric output. Preserve unedited custom options, sibling tiles, layout and theme. |
| Chat Review | Edit only guidance, leave and restore | Only intended guidance changes on Apply. No prompt, secret or sample content in recovery files or telemetry. |
| Settings | Change theme versus a computational default, then apply a report edit | Explain the refresh decision. A pending source refresh survives a later presentation edit. |
| Export | Mix applied and unapplied edits, open downloaded catalog in a clean workspace | Export contains applied definitions only. The user can distinguish download, Apply and Run data. |

Repeat across editors with clean, changed, invalid, discarded and applied
objects. Exercise Back, Continue, Jump, browser reload, double click, object
switch and workspace switch. Test a valid, expired, malformed and stale
checkpoint. Confirm that restore cannot authorize an older revision.

## 4. Review the code behind each transition

Trace from the widget callback through validation and persistence to the next
render. Start with the two tasks above, then inventory every writer, including
deletion and recipe installation. Record the owner of each rule and every
caller that bypasses it.

| Files under `src/valuestream/` | Review questions |
|---|---|
| `ui/views/config_builder.py`, `ui/builder.py`, `ui/builder_checkpoint.py` | Do widget keys, draft identity, base revision, cleanup and restore agree after reruns? Can a clean visit create a change or an invalid draft disappear? |
| `ui/forms.py`, `ui/field_remap.py`, `ui/dimension_profile.py`, `config/validate.py` | Do the form, preview, validator and runtime agree on field names, types and transform order? Can an unsupported expression survive an unrelated edit? |
| `ui/recipe_library.py`, `recipes/kpi.py`, `ui/views/ai_config_studio.py` | Does the reviewed proposal match the installed objects? Are shared processors reused only when compatible? Does Studio leave workspace files untouched until its final Apply? |
| `ui/builder.py`, `config/writing.py`, `config/watch.py` | Where is the reviewed revision rechecked under lock? Which writes receive post-validation, rollback and cache invalidation? |
| `ui/views/data_load.py`, `ui/freshness.py`, `ui/instrumentation.py` | Does the next action reflect outstanding refreshes? Can a stale result look current? Are logs limited to permitted fields? |

Run three targeted fault tests on isolated copies.

1. Open sessions A and B on one revision. Apply in B after A reviews. Retry
   Apply or deletion in A. Check that B's changes survive and stale approval
   cannot silently modify a different object.
2. Inject an exception after each individual file write and at post-validation.
   Compare original bytes and file existence, including `ai.yaml`. Reload
   and retry once. Check for duplicate objects and false success notices.
3. Preview source, processor and metric deletion separately. Compare the
   proposed dependency paths with the actual diff. Check transitive formulas,
   orphaned page filters, chat descriptions, last-page removal and cancellation.
   Confirm aggregate files and run history survive catalog deletion.

## 5. Test whether simplification helps

Observe first-time analysts and experienced maintainers separately. Give them
the two tasks without menu names, then ask them to repair a missing field and
resume an interrupted edit. Before Apply ask what will change, what will remain
unsaved and whether they need to run data. Record their predictions before
revealing the result.

Capture numbered screenshots of each stable step using synthetic data. Link
each observation to a step, action and consequence. Test keyboard operation,
focus after reruns, screen-reader labels, error announcements, narrow windows
and 200% zoom directly. Measure unaided completion, wrong saves, backtracking,
help requests, time to first correct result and slow reruns. Separate waiting
for ingestion from editing time. Follow the
[rollout measurement rules](../guides/operations/authoring-rollout.md).

| If observed | Compare with the current flow | Guardrail |
|---|---|---|
| Users traverse nine steps to make one edit | Offer task entry for adding a source, changing a metric or building a report alongside the guided route | Keep direct access and draft recovery. |
| Users cannot choose a processor | Start with the business question and show compatible choices with reasons and missing fields | Never silently change shared calculation rules. |
| Users miss a blocking error | Link the summary to the exact field and show a valid example with the correction | Preserve entered values and technical diagnostics. |
| Users confuse Apply, Export and Run data | Show a short change summary, affected reports and the next required action | Keep exact YAML review and explicit ingestion. |

Change one variable per comparison. Use equivalent tasks and alternate the
order across participants. Keep changes that improve observed task outcomes
without introducing wrong saves, hidden side effects or accessibility regressions.
For code simplification, first reproduce divergent behavior in a test. Then
consolidate one duplicated rule at a time and rerun both authoring paths.

## 6. Triage and verify

Log each finding with task ID, fixture, commit, steps, expected and actual
behavior, impact, screenshot or diff, code location and regression test.
Separate confirmed defects, usability observations and unverified hypotheses.

- **P0** — silent incorrect results, unintended overwrite, data loss or sensitive data exposure.
- **P1** — blocked core task, unsafe recovery or misleading refresh instructions.
- **P2** — recoverable confusion, repeated work or reproducible slowdown.
- **P3** — minor wording or presentation issue with no effect on task completion.

Finish the audit with a coverage matrix, reproducible findings, explicit gaps
and a prioritized change list. Fix correctness and recovery before testing UX
changes. Close a defect only after reproducing it on the original revision,
verifying the fix and checking adjacent workflows. Require no open P0/P1 issues
for release, rerun the affected suites and both tasks, and update the relevant
guides with any behavior change. Stop test servers and verify their ports are free.

### Regression coverage for the first audit

Run `uv run pytest -q tests/unit/test_builder_regressions.py` for the focused
checks below. Each test uses an isolated empty or demo workspace.

| Finding | Required behavior | Representative test |
|---|---|---|
| P0 01 | Builder and Studio retain report themes across navigation | `test_settings_preserve_theme`, `test_studio_settings` |
| P0 02 | Chat Review retains the saved prompt | `test_chat_preserves_prompt` |
| P0 03 | A stale edit or a duplicate ID cannot overwrite a metric | `test_concurrent_edit`, `test_metric_conflict_under_lock` |
| P0 04 | A changed catalog invalidates a cascade preview | `test_stale_cascade`, `test_cascade_rechecks_reviewed_catalog` |
| P1 05 | Restore skips action widgets, including in older copies | `test_restore`, `test_restoring_legacy_widget_snapshot_ignores_actions` |
| P1 06 | Reopening a formula preserves its expression | `test_formula_return` |
| P1 07 | Incomplete YAML remains editable in the session | `test_preserve_invalid_edit` |
| P1 08 | A label change preserves recipe provenance | `test_recipe_label` |
| P1 09 | Tabs retain independent recovery copies | `test_checkpoint_ownership`, `test_restore_displaced_checkpoint`, `test_edit_while_recovery_is_pending` |
| P1 10 | Failed reloads and file changes invalidate observed fields | `test_reload_failure` |
| P1 11 | Repairs require valid replacements for all missing processors | `test_missing_processor_repair`, `test_repair_incompatible_reference_cannot_apply`, `test_processor_repair_requires_every_missing_binding` |
| P2 12 | A duplicate name remains selectable by ID in large and multilingual catalogs | `test_duplicate_metric_labels_are_searchable_by_id`, `test_many_duplicate_labels_remain_unique` |
| P2 navigation | Navigation stays separate from Apply and ends at Export | `test_navigation_is_independent_of_recipe_review_and_settings` |
| P2 export | Downloads exclude drafts and links reopen the correct object | `test_export_links_open_the_correct_draft` |
| P2 setup | Missing definitions lead back to the intended task | `test_first_report_setup_and_prerequisite_return`, `test_catalog_search_opens_a_specific_report_and_processor` |
| P2 after Apply | Show one confirmation with a usable next action | `test_metric_apply_without_aggregates_shows_one_notice_and_run_data`, `test_available_metric_links_to_its_report`, `test_ready_metric_without_a_report_can_start_a_matching_tile` |

### Follow-up audit regression coverage

| Finding | Required behavior | Representative test |
|---|---|---|
| P0 concurrent editing | Retain another session's file pattern, positive outcomes and timezone, including writes before the first local input | `test_stale_form_cannot_save_over_another_session` |
| P0 write race | Reject duplicate creations, stale updates and processor renames under the lock | `test_object_baseline_and_creation_rechecked_inside_lock` |
| P1 chat conflict | Keep a copyable local prompt in the session only | `test_chat_conflict_retains_copyable_local_text_only_in_session` |
| P1 recipe recovery | Recover the ID and placement, require new review and clear discarded inputs | `test_reviewed_recipe_recovers_inputs_without_replaying_approval`, `test_discard_recipe_does_not_restore_inputs_or_approval` |
| P1 refresh | Build through the forms, run explicitly, verify 40% and a stable rerun, then link to the page from Export | `test_first_report_through_forms_resolves_refresh_in_original_session` |
| P1 partial coverage | Keep only sources still missing a successful matching run | `test_refresh_checks_each_source_and_preserves_target` |
| P2 next action | Four stages, no writes before review, a separate run and an exact page link | `test_guided_first_report`, `test_first_report_failed_save_rolls_back_all_files` |
| P2 recipe placement | Offer the first page and card during review and retain metric-only installation | `test_recipe_creates_first_page_only_after_review`, `test_first_report_through_forms_resolves_refresh_in_original_session` |
| P2 fields | Suggest time from a fresh sample, allow summaries and recheck changed files | `test_first_report_summary`, `test_first_report_rechecks_changed_sample_and_outcomes` |
| P2 card defaults | Preselect the only metric and provide a readable title and page without creating a draft on entry | `test_first_report_through_forms_resolves_refresh_in_original_session` |
| P2 entry and recovery | Link from empty Home, require a fresh sample after recovery and block stale reviews | `test_empty_home_opens_first_report_and_leaving_is_clean`, `test_first_report_recovery_requires_new_sample_and_review`, `test_first_report_new_catalog_blocks_save_and_run` |

In a browser start on empty Home, follow **Create first report** and check
that each transition focuses the new heading. Edit a field midway down a
form and verify the scroll position stays put. Follow **Open report** and
verify the card displays 40% for the tutorial CSV.

Also verify in a browser that Tab moves from Back to Continue to Apply after
editing Settings. Choose Continue, follow the Settings draft link from Export,
and restore the edited value. This covers the full-page rerun that a fragment
test alone cannot verify.
