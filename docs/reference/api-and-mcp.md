# API and MCP Reference

The read-only HTTP API and the stdio/Streamable HTTP MCP server share the
governed aggregate query path. Query tools never expose raw source rows or
mutate the catalog/store. MCP additionally supports opt-in catalog authoring
with `--enable-authoring`: bounded sample profiling, process-local drafts,
validation, change preview, and explicit transactional apply. The REST API
remains read-only. LLM provider
setup for the in-app planner is in
[Chat with data](../guides/users/chat-with-data.md); the security posture
is summarized in [Security](../guides/operations/security.md).

```text
Streamlit Chat page      MCP client (stdio/HTTP)     HTTP API client
        |                          |                          |
        v                          v                          v
LLM intent planner          shared MCP tools          FastAPI endpoints
        |                          |                          |
        +----------- governed tool layer (one implementation) +
                         |
                         v
              query_metric / sql / freshness / manifest
```

Long-lived servers reload the catalog automatically when its YAML files change
on disk, so manifest and chart validation stay in sync with Config Builder
edits without a restart.

## Starting the Servers

For local and remote client setup and connection checks, see
[Connect Codex and Claude Desktop (Russian)](../guides/users/mcp-clients.md).

```sh
uv sync --extra ai    # MCP dependency
uv sync --extra api   # FastAPI dependency

uv run valuestream serve-mcp WORKSPACE [--enable-sql]
uv run valuestream serve-mcp WORKSPACE --transport http [--enable-sql]
uv run valuestream serve-api WORKSPACE --host 127.0.0.1 --port 8000 [--enable-sql]
```

CLI options are in the [CLI reference](cli.md#serve-api). Registration for
Claude Code:

```sh
claude mcp add valuestream -- uv run valuestream serve-mcp /absolute/path/to/workspace
```

## MCP Transports

`stdio` remains the default: the client owns a local subprocess. HTTP serves
the SDK Streamable HTTP protocol at `/mcp` in one Uvicorn worker, with stateless
request handling and JSON responses. The tools, resources, prompts, SQL opt-in,
query layer, catalog reload, bounded outputs, and provenance are shared.

HTTP requires `Authorization: Bearer <token>` on **every request**. Set the
token with `--token` or `VALUESTREAM_MCP_TOKEN`; unlike REST, there is no open
localhost mode or unauthenticated health endpoint. Missing, incorrect, or
duplicate Authorization headers return 401 with `WWW-Authenticate: Bearer`.
Host and Origin validation stays enabled; see the
[CLI options](cli.md#serve-mcp) and [security guide](../guides/operations/security.md#http-mcp-authentication).

One process serves one workspace fixed at startup. All holders of the token
have the same access to that workspace. HTTP MCP does not implement OAuth
discovery, user accounts, workspace selection, or per-user permissions.
Clients must support Streamable HTTP and sending a configured bearer header.
The REST URL from `serve-api` is not an MCP endpoint.

PNG image blocks and Plotly `render="spec"` are carried in MCP responses over
either transport. HTML modes retain the existing server-local `render.path`
contract: HTTP does not publish those files. Use PNG/spec for a remote client,
or retrieve HTML separately through your deployment's authorized file access.

## HTTP Endpoints

Interactive OpenAPI docs are served at `/docs`.

| Method & path | Purpose |
|---|---|
| `GET /health` | Liveness check (always open) |
| `GET /metrics` | Catalog manifest with per-metric dimensions, outputs, and chart kinds |
| `POST /metrics/{name}/query` | Run `query_metric` with filters, having, order_by, top_n, compare, quantiles |
| `POST /metrics/{name}/chart` | Validated chart spec plus rows |
| `GET /metrics/{name}/dimension-values` | Aggregate-backed dimension values |
| `GET /metrics/{name}/freshness` | Freshness metadata |
| `GET /sql/schema` | Governed DuckDB tables/views (only with `--enable-sql`) |
| `POST /sql` | One governed read-only SELECT (only with `--enable-sql`) |
| `POST /chat` | Plan and answer a natural-language question (requires a configured model) |

`POST /metrics/{name}/chart` also returns `warnings` describing any chart
parameter the planner substituted.

Error mapping: invalid requests return 400, missing aggregates 409, SQL
timeouts 504.

## Authentication

Set a bearer token with `--token` or `VALUESTREAM_API_TOKEN`; every endpoint
except `/health` then requires `Authorization: Bearer <token>`. With no token
set the API is open (trusted-localhost only), and `serve-api` refuses a
non-loopback bind.

## MCP Tools

| Tool | Purpose |
|---|---|
| `metric_list` | Find metrics by name, description, processor, dashboard, source field, field role, or required filter dimensions. Returns query time axes, outputs, and supported charts |
| `metric_query` | Query metric rows through `query_metric` (operator filters, having, order_by, top_n, top_n_within, compare, quantile suite), optionally with `include_total` and `share_of_total` |
| `metric_chart_query` | Query metric rows and return an explicit validated chart spec, plus `requested` and `warnings`. Accepts `top_n_within` |
| `dashboard_list` | List authored dashboards, pages, page filters, and tiles with their chart specs |
| `tile_query` | Run one authored tile exactly as the report page runs it |
| `kpi_query` | Return a KPI card's value, comparison delta, period, and sparkline |
| `dimension_values_tool` | Return aggregate-backed dimension values |
| `workspace_status_tool` | Per-processor aggregate readiness, recent runs, and unfinished runs |
| `freshness_get` | Return metric freshness metadata |
| `sql_schema` | List governed DuckDB tables/views and their non-masked columns (only with `--enable-sql`) |
| `sql_query` | Run one governed read-only SELECT over aggregate views and metric exports (only with `--enable-sql`) |

### Find a metric that returns field values

`metric_list(field="Name", field_role="values", required_filters=["Placement"])`
finds metrics that can list names for a placement. Use exact catalog column names.
`required_filters` takes the names of all required dimension filters. Apply their
values and the date window in `metric_query`. A match describes a catalog capability.
Data availability and the population covered depend on the metric, processor and date window.

| Field role | Meaning of `field_matches` | How to query the result |
|---|---|---|
| `group_by` | `observed_groups` | Group by the field and read every page for all groups observed in this metric's filtered result. |
| `ranked_item` | `top_k` | Query the metric and read the nested list in `ranked_items.output`. Each group returns up to `ranked_items.limit` frequent items with estimates and bounds. |
| `distinct_key` | `count_only` | Query the approximate distinct count. `distinct_key.column` identifies the counted key. `parts` lists directly declared key inputs when available. |

`field_role="any"` shows every matching role. `"values"` selects grouping and
ranked-item matches. For example, a count of `ActionID` assembled from
`Issue / Group / Name` matches `Name` as a key part. A frequent-items metric
over `Name` matches it as a ranked item. Its `item` and `estimate` fields belong
to the nested list. `top_n_by` operates on top-level query columns.
All discovery filters combine before pagination and apply to both detail levels.

### Server-side results, not client arithmetic

Metric values come from aggregate states, and most cannot be combined from
returned rows: per-channel distinct counts do not add up to the overall count,
daily rates do not average to a monthly rate, and quantiles or ROC AUC cannot be
merged at all. The server therefore steers clients to ask again instead of
recalculating:

- Every server sends `instructions` that tell the client to report only tool
  results and to re-query with a different `group_by`, `grain`, `start`/`end`
  or `compare` for totals, coarser breakdowns and period change.
- `metric_list` reports `additive` per metric. It is true only for a formula
  that is a linear combination of non-distinct count and sum states on a
  `binary_outcome`, `numeric_distribution` or `score_distribution` processor.
  Every other metric is reported as not additive, including counts on
  processors that keep per-entity or per-period state.
- The `supports_total` flag on each `metric_list` entry indicates whether it has a scalar total. Lifecycle summaries retain their entity key and reject total requests.
- `metric_query` with `include_total=true` returns `total` next to the rows:
  the same metric, filters and dates with no `group_by`, computed at summary
  grain. `having`, `top_n` and paging do not change it.
- `metric_query` with `share_of_total=true` adds a `<output>_share` column, each
  row's value over that total. It is rejected for a metric that is not additive,
  with a message pointing to `include_total`. A zero or missing denominator yields a nullable numeric share column, including on an empty page.
- `metric_query`, `metric_chart_query` and `tile_query` add a `rollup` note to
  multi-row results when a total is absent. For a metric query the note names the
  metric, says whether it is additive, and names the arguments that return the
  total. `metric_query` also returns `additive` with every result.
- `metric_query` and `metric_chart_query` accept `top_n_within` for top N per
  group, so per-group ranking does not need client-side sorting. Its columns
  must be effective grouping columns, including the time axis contributed by the grain. Equal rank values are ordered by the remaining grouping keys ascending, with nulls last.
- The `sql_query` description states that SQL bypasses metric definitions and is
  for questions the metric tools cannot express.
- The `valuestream-analytics` skill carries the full workflow. See
  [Agent skills](#agent-skills).

### Delivering a full table and plotting the same breakdown

Request `metric_query(format="csv")` for a file containing all query rows after filters,
comparison, having, ranking and sorting. The JSON `rows` preview starts at `offset`
and contains up to 10 rows (or a smaller requested limit). The export always starts
at row zero. `export.exported_rows` equals `row_count` and `export.scope` is
`full_result`. Ordinary JSON queries keep their existing page size. CSV cells
containing arrays or structs use JSON. For remote clients use MCP `resources/read`
with `export.uri` (`text/csv`). Local clients can open `export.path`. CSV resources
are scoped to the workspace and available for seven days in the render directory.

Every metric result includes a `query_spec` containing the metric, grain, dimensions,
filters, dates, comparison, ranking, sorting and requested output options. To plot
the result, pass that object unchanged to `metric_chart_query` together with the
visual arguments. It reruns the query against the current published aggregates.
Paging and delivery format apply separately to each call. Combining a spec with
separate query arguments is an error. For a line chart, for example, use the time
axis for `x`, one grouping dimension for `color`, and the others for `facet_col`,
`chart_fields.facet_row` or `chart_fields.line_dash`. A replay identifies any
grouping columns missing from the chart. A table chart can display them all.
Explicit MCP line charts render as lines even with few distinct x values.

Metric and chart provenance includes the logical catalog workspace name, catalog
hash, processor and source. Combo charts also return secondary query provenance.
Curve point arrays requested with `include_curves` are included in an overall
total when both options are enabled.

### Agent skills

Two skills are packaged under `src/valuestream/mcp/skills/` in the Agent Skills
layout (`<name>/SKILL.md` with `name` and `description` frontmatter):

| Skill | Served when | Purpose |
|---|---|---|
| `valuestream-analytics` | always | Answer metric, KPI, tile and chart questions through the query tools |
| `valuestream-catalog-authoring` | `--enable-authoring` | Create or edit a catalog from a sample |

The server advertises `io.modelcontextprotocol/skills`. Discover the skills with
`skills/list`, retrieve a manifest with `skills/get`, and read the instructions
with `resources/read` at `skill://<name>/SKILL.md`. Clients supporting only MCP
tools get the same rules in short form from the server instructions and tool
descriptions.

Clients that load skills from the project directory use copies of the same
files. This repository tracks them in `.claude/skills/` (Claude Code) and
`.agents/skills/` (Codex, OpenCode and other Agent Skills clients). For another
project, write them with [`valuestream install-skills`](cli.md#install-skills).
Edit only the packaged files and rerun the command; a unit test fails when a
tracked copy differs.

### Optional catalog authoring

These tools are registered only with `--enable-authoring`, on both transports.
An absent workspace or an existing directory without catalog files can start
in this mode without creating any files. Partial/invalid existing catalogs still
fail at startup. Query tools report an error until a catalog exists, and report
aggregate readiness separately after apply. See the [bootstrap workflow](../guides/users/mcp-clients.md#7).

| Tool | Contract |
|---|---|
| `sample_profile` | CSV/Parquet under workspace `data/`; 1–100,000 rows (default 1,000). Returns selected column names, types, null/unique counts; no raw rows. Up to eight distinct values per explicitly selected `example_fields` column |
| `catalog_authoring_help` | Read-only live reference. Omit `name` to list choices for a topic, then request one kind, operation, executable template, example or KPI recipe. For a nested schema reference pass its `$defs` name as `definition` |
| `catalog_draft_create` | Sample path, new `source_id`, optional approved fields and business goals. Returns a complete rows-count baseline, profile, revision, compact generation instructions and a callable `help_call`. Set `include_studio_prompt=true` to request the full Studio prompt |
| `catalog_draft_open` | Start a fresh draft for a published `source_id`. An optional `metric` returns its definition, processor, metrics sharing the processor, direct dependent metrics and affected tiles. Reads the source's configured CSV/Parquet sample with its reader settings. A wildcard requires a matching `sample_path` under `data/`. Supply `approved_fields` to choose the physical fields available to this edit and `limit` to bound the sample (default 1,000) |
| `catalog_draft_apply_template` | Apply `daily_rows` or `interaction_metrics` to the sampled source in one revision. Accepts `draft_id`, `expected_revision`, named column `bindings`, optional `outcomes`, `timestamp_format` and `dashboard_title`. Returns changed metric and tile IDs, current outputs and a ready-to-call preview after sample validation. A failed template preserves the previous draft and review token |
| `catalog_draft_apply_operations` | Edit a draft with 1–100 ordered Studio operations using its `expected_revision`. A batch can set processors, metrics and tiles or install a bound recipe. Successful batches return the new revision, operation summaries and the suggested validation or preview call. A batch touching another source is rejected before the revision advances. Use preview for the full edited catalog. Failure preserves the previous revision and review token |
| `catalog_draft_update` | Complete replacement sections plus `expected_revision`; structural errors leave the previous draft intact. Successful updates invalidate review |
| `catalog_draft_validate` | Catalog/expression/chart validation, Studio sample-field contract, then bounded transform/processor execution without publishing aggregates |
| `catalog_draft_preview` | Full draft, object changes and YAML diff by default. With `compact=true`, returns changed object IDs and the focused metric review. Optional `expected_metrics` and `expected_tiles` (full `dashboard/page/tile` IDs) verify coverage for the sampled source. Missing items appear in `issues` and invalidate the review token. Present a successful review before applying |
| `catalog_draft_apply` | Requires that review token and user authorization. Rechecks validation, sample fingerprint, and catalog/AI file hash; writes all catalog sections in the shared rollback-protected workspace transaction. Returns provenance config hash and `requires_data_run`; never starts ingestion |
| `catalog_draft_discard` | Releases the in-memory draft without altering workspace files |

The authoring server adds `valuestream-catalog-authoring` to the
[agent skills](#agent-skills). Clients supporting only MCP tools receive
the identical packaged Markdown in `authoring_guidance` from
`catalog_authoring_help(topic="workflow")`, `catalog_draft_create` and
`catalog_draft_open` over stdio and HTTP. Help for a named metric kind or
chart kind also returns focused `description_guidance`. Restart the server
after upgrading the package to load the updated skill and tool definitions.

Use help topic `template` to list named templates and inspect their default
bindings. Both templates group by day and the column bound to `channel`, which
can also be a region. For string dates supply the observed format (the default
is the Pega timestamp format). Pass JSON `null` for an already temporal column.
`interaction_metrics` includes `daily_rows`. Its default CTR counts Clicked and
Conversion, and its conversion rate counts Conversion. Both use classified rows
(Clicked, Conversion, Impression, Pending) as their denominator. The same CTR
classes label the propensity scores for ROC AUC. Visitors and actions are
approximate distinct counts over classified interactions. Volume counts all rows.
Bind other labels using `outcomes.positive`, `negative` and `conversion`.
The template's preview arguments cover its metrics and tiles. Extend them when
the user's request includes custom objects.

#### Metric and tile descriptions

The authoring skill requests `require_descriptions=true` in
`catalog_draft_preview`, as does the preview suggested by both named templates.
This check applies to new and changed metrics and tiles of the active source.
An empty description or one that only repeats the ID, label, title or tile's
metric name produces an issue and no review token. It also invalidates a
previous token. The check works in compact and full previews. The argument
defaults to false for compatibility with existing direct clients.

The check cannot judge business meaning. The authoring agent compares similar
questions against the preview before seeking approval. Metric descriptions
identify the selection rule, population, calculation, required filters, grain,
outputs, units and limitations. Tile descriptions explain the specific question,
authored filters, grouping, comparison and displayed scale. Templates use the
bound columns and outcome classes. Review the generated text again after
customizing a calculation or chart. Existing published catalogs keep their
descriptions until edited.

#### Authoring help and review

The `workflow` topic describes the edit and review sequence. Use `transform`,
`processor`, `state`, `metric` or `chart` for the corresponding discriminator's
validation schema. Use `expression`, `operation` or `recipe` for exact DSL shapes,
batch operations and installed KPI templates. The `example` topic includes a
daily row count and an Interaction History bundle covering rates, ROC AUC and
distinct counts. Bind their example field names and outcome rules to the
user's requirements. Sample values come only from explicit profile requests.

Opening a published source returns `stage="opened"` and keeps its existing IDs.
Creation returns `baseline`; successful edits return `edited`. A duplicate
source on create returns a callable `next_call` for opening it. A batch
touching objects owned by a different source reports their names and the
active source. When there is a single owner it also returns the open call.

For a focused edit, preview includes `metric_review.before` and `after`
with the processor, formula and affected tiles. For a binary-outcome formula
using `safe_div` on two count states, `metric_review.sample` reports the
input sample size, both totals and the rate computed from their sums. The
value uses the metric's normal zero-denominator behavior. An empty set of
groups yields `no_groups`; other metric shapes return `unsupported` for
this numeric check. These sample aggregates are computed in memory.
 Check the requested objects in preview even after successful
validation. Authoring failures and unsuccessful validate/preview results carry
a `help_call` with a tool name and arguments. Approved fields belong to the
draft; creating a wider profile alone does not expand them. Recreate the draft
with the newly approved fields when the task expands.

The generation prompt asks the client to write a short business description in
`metrics.metrics.<id>.description` for every new metric. The preview includes
the proposed wording. Use the [Builder description pattern](../guides/configuration/builder.md#metrics)
to distinguish overlapping metrics by their population, calculation, units and output selection.
For an existing metric with the same ID, omitting
`description` in a replacement keeps the previous text. Supply a new string
to edit it or an empty string to clear it. Hand-authored catalogs can still
omit the field.

Drafts live only in the server process: at most 32, each expiring after one hour
or restart. They retain configuration, approved field names, and a sample file
fingerprint, not frames, sample values, or generation prompts. All authenticated
HTTP clients have the same authoring access; draft ids are opaque handles, not
per-user permissions. Successful apply retries return the original receipt until
the draft expires. To inspect the resulting catalog, use `valuestream://catalog`.

Samples must be existing CSV or Parquet files under `data/`; absolute paths are
accepted only if they resolve there. Traversal and symlinks escaping the fixed
workspace are rejected, including configuration write targets. MCP does not
upload or stage raw samples. Reader settings remain bound to the exact sample
file; source transforms and analytics can be edited. Existing unsampled sources
and their artifacts must remain unchanged. The deterministic baseline counts
all records at summary grain and makes no inferred conversion/date assumptions.

Semantic validation issues are editable and prevent a review token. Structural
errors are rejected by update. Previewed removals require `confirm_removals=true`
in addition to review; inactive-source mutation guards still apply. Apply locks
the workspace, compares its exact base configuration, atomically replaces each
YAML file, validates the saved result, and restores original bytes on an exception.
This is rollback protection, not a filesystem-wide atomic snapshot for concurrent
readers or a guarantee against unrelated manual edits during commit.

Approved physical fields are mapped through `rename_capitalize` before the
shared Studio field-contract check. Hidden fields remain unapproved after the
rename. Score-distribution pooled-mean recipes validate their actual runtime
inputs (`CustomerID`, `Name`, and `InteractionID` for novelty), not the names of
their derived aggregate states.

Studio and MCP use `ai.catalog_authoring.apply_catalog_draft`, the Studio
validators and prompt dictionaries, `ai.samples.read_tabular_sample`, and
`config.writing` transactions. No MCP tool calls an LLM provider. Business query
and SQL tools continue to read through the aggregate layer. Sample-backed
validation cannot prove that unseen production rows satisfy the same contract.

The server also publishes two resources — `valuestream://catalog` (the
catalog YAML) and `valuestream://dashboards` (the dashboard manifest as
JSON) — and two prompts, `explore_workspace` and `starter_questions`.

## Reading a Dashboard Through the Tools

`dashboard_list` returns the ids that `tile_query` and `kpi_query` take.
Both queries return the authored tile `description`. The dashboard manifest
and `tile_query` expose `chart_fields.scale_mode`. For `index_100` and
`percent_change` the rows retain the metric's underlying units. Use
`render="spec"` to read the values plotted relative to each series' baseline.
A tile is not just a metric query: the tile tools apply its authored filters,
infer its grain and group-by from the chart, join a combo's secondary metric,
and remap a histogram's property to its distribution metric, so the numbers
match the report. The ad-hoc chart tool also supports extended kinds through
`chart_fields`, described below.

Authored tile filters define the metric's valid population, so they take
precedence over filters passed to the tool. Filters a tile cannot apply come
back in `ignored_filters` rather than being silently dropped, and sketch/state
blob columns are removed from tile rows and listed in `masked_columns`.

`applied_filters` contains the effective filters after authored overrides,
including authored filters the caller did not supply. `overridden_filters`
contains the caller's original values where they conflict with authored scope.
For example, authored `Channel: Web` overrides requested `Channel: Email`:
the applied value is `Web`, and `overridden_filters` reports `Email`.
Both tile and KPI tools use this contract. The report page and MCP use the
same KPI service for values, comparison windows, deltas, and sparklines.

## Errors and Substitutions

Tool execution failures return an MCP result with `isError: true`. The
diagnosis is included in both text content and `structuredContent`:

```json
{"error": {"kind": "aggregate_not_ready", "type": "AggregateNotReadyError",
           "message": "...", "remediation": "Run ingestion for this workspace..."}}
```

`kind` is one of `invalid_request`, `aggregate_not_ready`, `aggregate_missing`,
`sql_rejected`, `timeout`, or `dependency_missing`. When a metric or tile fails with an aggregate
error, `workspace_status_tool` reports which processors are `ready`, `stale`,
`unpublished`, or `missing`, using the same load a query performs.

`metric_chart_query` rejects a chart kind a metric cannot render, naming the
kinds that are available, rather than substituting one silently. When a valid
kind needs an axis or colour adjusted, it echoes what was asked in `requested`
and explains the change in `warnings`; compare `chart` with `requested` before
describing the result to a user.

## Chart Kinds

Each metric carries two lists. `chart_kinds` is what the LLM planner may
choose: kinds that render from a plain x/y/colour/facet spec.
`tool_chart_kinds` is the wider set an explicit caller may request, where the
kind's own inputs go in `chart_fields`:

| Kind | Required `chart_fields` |
|---|---|
| `funnel` | `stages` |
| `combo` | `secondary_metric` (optional `primary_mark`, `shared_y_axis`) |
| `interval` | `lower_output`, `upper_output` |
| `treemap`, `sankey` | `path` (two or more dimensions) |
| `boxplot`, `histogram` | `property` |
| `bar_polar` | `theta` |
| `pareto`, `waterfall`, `experiment_z_score`, `experiment_odds_ratio` | none beyond `x` and `y` |
| `gauge`, `gain_curve`, `lift_curve` | none |

`facet_row`, `line_dash`, `goal_line`, `x_axis_title`, and `y_axis_title` work
with any kind. A missing required field is named in the error. Fields a kind
does not use are dropped rather than echoed back, so the returned spec is
exactly what the chart factory will draw. A combo's secondary metric is
queried over the same dimensions and joined onto the rows, the same join the
dashboard tile path performs.

Supported row and column facets are preserved in the chart-factory tile;
facet dimensions and hierarchy paths are included in the aggregate grouping.
Rendering uses the original aggregate frame, including sketches where needed.
Only the response rows have binary sketch columns removed.

## Rendered Charts

`tile_query` and `metric_chart_query` take a `render` option, so a client can
see the chart rather than only its rows. The figure comes from the same chart
factory the report page uses.

| `render` | Result |
|---|---|
| `none` (default) | Rows only |
| `png` | The rendered image, attached as an image content block |
| `html` | A self-contained interactive page written to disk; the payload carries its `path` |
| `html_cdn` | The same page with Plotly loaded from its CDN — about 13 KB instead of 4 MB, but it needs a network |
| `spec` | The Plotly figure spec, for clients that draw Plotly themselves |

HTML is written rather than inlined: it is only useful in a browser, and the
markup would otherwise spend the response on something the caller cannot
render. Files go to `--render-dir`, defaulting to `valuestream-renders` under
the system temp directory. An explicitly supplied `--render-dir` is used as given.

Each export has a unique, exclusively created filename, so repeated calls and
different workspaces cannot overwrite previous charts. The returned path is
absolute. Files have a seven-day retention period, reported as `expires_at`;
subsequent exports remove expired files created by this renderer. Unrelated
files and symlinks are left untouched. Copy exports elsewhere to keep them.
PNG responses include an image block and structured query metadata.

Because the page is a file and only its path is returned, embedding Plotly's
JavaScript costs file size rather than response size, so `html` embeds it by
default: the page opens offline and keeps working after the CDN's current
version moves on. Use `html_cdn` when a small file matters more.

PNG needs the optional `viz` extra:

```sh
uv sync --extra viz    # installs kaleido
```

Without it, `render="png"` returns a `dependency_missing` error naming the
install command and pointing at `render="html"`. Chrome/Chromium must also
be installed; `BROWSER_PATH` can select its executable. Availability checks
verify the dependency and executable without launching a browser. Browser
startup failures return an actionable error with the HTML alternative.
Kaleido drives a headless Chrome, so the first render in a process pays a
browser start-up cost.

## Response Size

Two options keep responses small on a large catalog:

- `metric_list` defaults to `detail="compact"` and reports `matched_metrics`,
  `returned_metrics`, and `truncated`.
- `metric_query` defaults to `provenance="summary"`, which replaces the
  contributing chunk and run id lists with counts, and to
  `include_curves=false`, which omits the roc/pr point arrays. Set
  `provenance="full"` or `include_curves=true` when you need them. The HTTP
  API takes the same `include_curves` flag on `POST /metrics/{name}/query`.

`metric_list`, `metric_query`, `metric_chart_query`, and `tile_query` accept
`offset` (default 0) and `limit` (1–500). Follow `next_offset` until it is null.
Catalog pages are ordered by metric name. Query pages follow query ordering;
keep filters, ordering, and the underlying workspace unchanged between calls.
Pagination does not pin a snapshot across ingestion or catalog edits.

Row responses expose the total `row_count` before pagination, `returned_rows`,
`offset`, `next_offset`, and `truncated` (whether more rows remain after this
page). Both chart tools render the full result while limiting response rows:
`metric_chart_query` draws every row of the query and `tile_query` draws the
full tile, so `limit` and `offset` never truncate a rendered chart. These query tools publish typed
output schemas, and enum/limit constraints appear in their input schemas.
Tool annotations mark `metric_query` and rendering tools as non-destructive artifact producers.
MCP exposes no built-in `chat` or server-side LLM planner. The calling client
interprets free-form questions and invokes the deterministic analytics tools;
MCP tools do not require an LLM model or API key in the workspace.

## Query Criteria Semantics

Both `metric_query`-style tools and `POST /metrics/{name}/query` accept the
same intent fields:

- `filters` accept scalars, lists, or operator objects
  (`eq/ne/gt/gte/lt/lte/in/not_in/contains/starts_with/ends_with/is_null/not_null`)
  and apply to processor dimensions before aggregation.
- `having` applies the same operator objects to metric output columns after
  aggregation.
- `order_by` sorts the result; a `-` prefix means descending.
- `top_n` keeps the largest rows by `top_n_by` (a metric output column).
- `compare: "prior_period"` requires a time axis and adds `*_prev`, `*_delta`,
  and `*_pct_change` columns for each metric output.
- `quantiles: true` adds the Median/p25/p75/p90/p95 suite for digest metrics.
- Grain selection is deterministic inside Value Stream: clients supply query
  criteria (time axis, dimensions, date bounds), never a physical grain.
- Explicit chart requests infer the logical grain from a temporal axis such as
  `x="Day"`, `Month`, `Quarter`, or `Year` when the default summary hint is used.
  A daily line chart therefore retains `Day` in its query rows without requiring
  the client to choose a grain. Non-temporal charts retain summary grouping.
- Returned rows are capped; chart rendering (`metric_chart_query` and
  `tile_query`) retains the full result.

## Provenance Envelope

Metric-query responses include a provenance object: catalog and computation
hashes, selected physical grain, contributing pipeline run IDs and chunk IDs,
scanned aggregate-row count, and latest creation time. This is the same
envelope `query_metric_result` and the SDK's `to_result()` return.

Tile and KPI responses also include freshness and a `provenance` list, captured
from the actual queries rather than a second scan. Each entry includes its
metric, query options (including date bounds), catalog/computation hashes,
selected grain, and contributing chunk/run counts. A combo includes both
metrics; a KPI includes the current value, comparison, and sparkline queries
when applicable.

## Governed SQL Rules

With `--enable-sql`, SQL runs over `meta/aggregate_views.duckdb` (config-hash
and successful-chunk filtered views) plus any `meta/metric_export_*.duckdb`
files:

- Single `SELECT` (or `WITH ... SELECT`) only; comments, DDL/DML, multiple
  statements, and file/catalog functions such as `read_parquet` are rejected.
- Sketch state blob columns are masked from schemas and results.
- Row counts are capped and long queries are interrupted.
- DuckDB external file access, automatic extension loading, and community
  extensions are disabled before user SQL executes.
