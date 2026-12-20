---
name: valuestream-catalog-authoring
description: Create or edit Value Stream catalogs, metrics, KPI cards, reports and dashboards through MCP. Use for requests such as создать метрику, добавить график, обновить описание отчёта or define which metric a model should choose.
---

Use the connected Value Stream MCP tools for sample inspection and catalog edits. A `data/` path belongs to the server workspace. Use `valuestream-analytics` for questions about published results.

## Write for the model that will run the query

Give every new metric and every report tile (including cards, tables, template and recipe outputs) its own catalog `description`. The next model may see only `metric_list` or `dashboard_list`, without this conversation. Put the selection rule first. Use the catalog's language and exact configured names. Keep essential instructions in the descriptions even if chat guidance exists. Give dashboards and pages informative titles. Their tiles carry the detailed guidance.

### Metric description

- **Choose.** Lead with the business question and common wording that selects this metric. Name the closest alternative and the condition that selects it. For similar metrics state the agreed default for an unqualified question. If there is none, say what to clarify.
- **Count.** Define one observation, eligible population, inclusions, exclusions, relevant outcome labels, duplicate handling, key and scope. Explain the time field, window, reset or cutoff and terminal bucket where relevant. Distinguish report dates from the history used to build a bucket.
- **Calculate.** Explain the calculation in business terms. For rates give both operands and their populations, weighting and aggregation level. Distinguish a ratio of pooled counts from an average of rates. For estimates name the distinct key or approximation and its limitations.
- **Run.** Give the required filters and values, grouping dimensions, grain and supported comparisons for the intended question. Identify the returned output to read, rank or filter by its exact name. For multiple outputs explain which question selects each relevant column. For experiment significance use Pearson `chi2_p_val` across eligible variants by default and `z_p_val` for explicit Test vs Control when configured.
- **Interpret.** State the unit, raw scale, meaningful direction and reference value. Explain when the result is valid and how to interpret zero, null, missing groups or an empty denominator according to the actual calculation. Call out non-additive results, needed volume checks and conclusions the data cannot support. Request totals at the intended grain from the server.

### Report tile description

Explain the decision this tile supports and when to choose a neighboring view. Describe who qualifies, any fixed filters, time basis, grouping, selected metric output, axes, series and facets. For a card explain its scope, comparison period and delta or target when configured. For tables explain the ranking, cutoff and relevant columns. Describe each applicable detail in terms of what one point, cell or card means.

Separate filters that change the population from display transforms. Describe the underlying unit and displayed scale. For an index or change explain the baseline per series, what happens when it is missing or zero, and one illustrative reading. Check whether query rows already include the transform. Never label an index as a percentage. Use the rendered tile for display-only values.

For example, if both frequency views exist, “CTR on the fifth impression” selects the all-customer rate by exposure bucket. “Should we cap repeats after unanswered impressions?” selects the first-response view with `PriorPositive=false`. A click on the current impression still counts. With `index_100`, 50 means half that series' first displayed rate. Compare both views if the question is ambiguous or asks why overall CTR stays high. Check volumes before suggesting a cap. Use this example only when the catalog supports these fields and views.

## Draft and verify

1. Profile the sample. Request example values only for fields that need interpretation. Reuse supplied business rules. Resolve material ambiguities such as the outcome classes or timestamp format. Never infer a default, outcome meaning, currency or causal claim from a field name alone.
2. For an existing catalog, use `catalog_draft_open(source_id, metric)` with the published ID and required fields. Inspect the processor, shared metrics and affected tiles. Preserve unrelated objects and use a separate processor when one consumer needs different rules. Continue at step 4. For a new source, use `catalog_draft_create` with all required fields. The baseline counts rows only.
3. Call `catalog_draft_apply_template` with `draft_id`, `expected_revision` and `template`. Choose `daily_rows` for counts by day and channel or `interaction_metrics` for CTR, conversion rate, ROC AUC, distinct visitors and actions. The latter includes daily rows. Supply confirmed bindings, outcome rules and dashboard title. The default IH CTR counts Clicked and Conversion over classified rows. Adapt all generated descriptions to the actual bindings and questions.
4. For custom objects look up the kind or operation with `catalog_authoring_help`. Use the latest revision for each edit. Follow a returned `help_call` on error. If the same failure persists after correcting inputs, report the tool, field and issue.
5. Check the template's suggested preview against the request. Pass all requested `expected_metrics` and `expected_tiles` (dashboard/page/tile) to `catalog_draft_preview` with `require_descriptions=true` when supported. Check the focused before/after review and sample operands where available. Use a full preview if compact review omits any relevant description. On older servers inspect all new descriptions manually.
6. **Test selection before approval.** Read the proposed descriptions without relying on the conversation. Try a short business question, a similar question that needs a different output or view, and an ambiguous question. For each, identify the intended metric or tile, filters, grouping, output, unit and interpretation, or the exact clarification needed. Cross-check against the processor, formula and tile settings. Check for stale descriptions after changes to shared definitions. Correct omissions, title-only text, contradictions and indistinguishable alternatives within scope, then preview again. Flag conflicts outside scope. A successful schema check alone cannot establish meaning.
7. Show the metric definitions, tile changes and the selection rules to the user. Apply the reviewed revision with its review token only after confirmation. Verify published descriptions with `metric_list` and `dashboard_list`. Ingestion is separate. Once aggregates are ready, follow `valuestream-analytics` to verify results.
