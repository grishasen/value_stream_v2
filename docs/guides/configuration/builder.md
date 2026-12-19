# Configuration Builder

Use Configuration Builder to make guided, reviewable changes to the active YAML
catalog. For a first hands-on walkthrough, see the
[Builder tutorial](../../tutorials/builder.md); this page is the operating
checklist.

## First report

When the workspace has no report tiles, choose **Create first report** on
**Home** or **Workspace Health**. The [four-step tutorial](../../tutorials/builder.md#create-a-first-report-in-four-steps)
includes a small CSV with a known answer.

1. **Connect data**. Choose a saved source or a file pattern relative to the
   workspace `data/` folder. **Load sample** checks a bounded sample. Confirm
   the suggested time field and date format for daily results or select
   **No time column** for a summary. Saved sources retain their settings.
2. **Choose a question**. Select a compatible saved metric or create a rate,
   positive outcome count, event count or numeric total. Check the outcome
   column and both value lists. They must be nonempty and disjoint. Only
   classified events enter the denominator. Breakdowns are optional. Leave the
   selection empty for an overall result. A new calculation gets a dedicated
   processor, leaving shared rules intact.
3. **Review the report**. Check the name, **Overview** page, card title and
   calculation. Expand **Technical details** for the proposed definitions.
   **Back** keeps your choices. **Save report** checks the catalog revision
   and validates all writes together. A failed save restores every file.
4. **Run and open**. Select **Run data** to process the source. The run uses
   the normal Data Load engine and skips previously processed inputs when
   the computation still matches. **Open report** takes you to the saved page
   when matching aggregates are available. Reusing an up-to-date metric can
   take you straight to the report.

Choose **Full editor** for custom readers, transformations, chart types or
page settings. Return to an unfinished setup from **Workspace Health**.
**Discard setup** clears only that draft. After **Restore checkpoint**, load
a fresh sample and review again. A changed sample returns you to the first
step. A changed catalog requires restarting the draft.

## Full editor

The Builder presents one current task at a time. Its compact header shows
**Step _x_ of 9**, the phase, and the task. Use **Back** and **Continue** for the
guided order, or **Jump to step** when you already know where to work.
Navigation never applies changes. **Back** and **Continue** keep their places
when a draft becomes ready. **Apply to workspace** has a separate place in
the header. The last step has no **Continue** button.

On **Workspace Health**, choose the shortest route for your task.

- Use **Create first report** for the four-step workflow. In an individual
  editor, follow the suggested action to add a missing source, processor or
  metric, then return to the original task.
- **Find in catalog** searches by name or ID across sources, processors,
  metrics, and report tiles. Selecting a result opens that object for editing.
- **Unapplied changes** links to individual drafts. Choose a change to review
  it, then use **Restore draft** if prompted.

1. Start in **Workspace Health** and resolve catalog validation errors.
2. Review or edit **Sources**, **Dimensions**, and **Processors**. Dimensions
   comes before Processors because it defines the workspace's common business
   dimensions that new processors start from.
3. In **Metrics**, create a metric from the recipe library or from scratch, or
   maintain an existing metric. The edit workflow starts with a searchable
   metric selector; metric selection synchronizes processor and kind, while
   changing processor or kind selects a compatible metric.
4. In **Reports / Tiles**, edit a tile and its page settings as one change.
5. Review the aggregate context available to Chat With Data in **Chat Review**.
6. Update shared defaults and report appearance in **Settings**.
7. Finish in **Export current workspace**, choose the next useful outcome, and
   download catalog files when needed. The header shows how many drafts are
   excluded. **Workspace current** appears only for a valid catalog with no
   pending drafts.

The **Validation Sample** panel is available beside Catalog Health in both
Workspace Health and Export whenever sources exist. Load or reload a bounded
source sample there to validate transforms against observed physical fields;
those field names remain active while you move between Builder steps. On an
editable step, **Apply to workspace** is available only when the draft is valid
and differs from the persisted catalog. For recipes, select **Review changes**
first. Correct missing or invalid inputs using the guidance shown in the editor.

Builder mirrors the current step to the URL as a stable `builder_step` value.
Reloading a clean session therefore returns to the same step even when there is
no draft checkpoint. Unknown or obsolete values fall back to **Workspace
Health**; the URL contains no draft or catalog content.

## Drafts, revisions, and Apply

Editor changes are session-local until you choose **Apply to workspace**. The
Builder compares canonical configuration content, not widget formatting, and
shows whether the draft is unchanged or has a new revision. A draft remains
available when you move to another Builder step. Return to the editor to
continue it, or choose **Discard draft** to restore the persisted definition.

Apply writes the current configuration transactionally and validates the
result. If either the write or validation fails, every affected catalog file is
restored to its exact prior contents. Applying configuration never ingests
source data and never materializes aggregates.

Builder checks the original source, processor, metric, workspace settings or
chat guidance again under the write lock. This also covers changes from
another tab, even if it edited a different field of the same object. Settings
include the report theme. New IDs and processor rename targets must still
be available when the write starts.

If the saved object changed, open the comparison in the draft panel, for
example **Compare saved metric and draft**. Copy the edits you want to keep,
choose **Discard draft**, then review the current version and reapply your
edits. If the change arrived during Apply, reload the catalog first. Chat
Review exposes the local prompt for copying during a conflict. Copy it
before closing the session because chat drafts never enter recovery files.

For a recipe, return to **Metrics** or choose **Review Metrics · KPI recipe**
in Workspace Health or Export. Builder restores the inputs, including a
custom metric ID and placement choices. Select **Review changes** again to
inspect the regenerated definitions. **Discard recipe draft** clears those
inputs without changing applied metrics.

Create drafts use the same recovery contract as maintenance drafts. For
example, a recovered **Create Metric** draft is offered before the source and
metric-kind selectors can replace its identity. When Apply is unavailable, the
editor states the exact missing or invalid input while **Continue** remains
available; the draft stays preserved until it is fixed, applied, or discarded.

After a successful Apply, the Builder recommends one explicit next action:

- **Create processor** for a new source when there are no processors yet.
- **Run data** when the change requires new aggregates or matching data is
  unavailable. If coverage cannot be verified, check Data Load first.
- **Open report** opens a page that uses the changed metric or tile and has
  matching aggregate coverage. You can then change pages in the sidebar.
- **Create report tile** starts a tile with the applied metric selected when
  it has data but no report uses it yet.

These handoffs preserve the Builder origin so the next page can report the
authoring outcome. An unresolved Run data requirement remains the recommended
outcome even if you apply a later report-only change. Starting a data run
remains a separate user action. If Data Load opened in another tab, return
to the original Builder tab and choose **Export current workspace**. Builder
checks the latest run for each affected source against the current computation
hash. A successful matching run clears that source from the reminder. Incomplete
or failed runs stay pending. Once the runs match, Builder checks the selected
report's aggregate coverage before offering **Open report**. If the run
history is unavailable, check Data Load before starting another run.

When a source with a processor changes its computation contract, the same
post-Apply screen immediately shows **Data refresh required**, names the
affected source, and offers **Run data**. You do not have to continue to Export
to discover that requirement, and the Apply action still never starts the run.

## Editors and technical detail

Editable tables start genuinely empty when no rows exist; they do not create a
placeholder configuration row. Add the first row deliberately. Exact YAML and
generated expression trees remain available in collapsed **Technical details**
sections, while the main editor leads with human labels and business meaning.

Returning to **Settings**, **Chat Review**, or **Metrics** reloads the theme,
agent prompt, or formula from the corresponding definition. Navigation alone
does not clear these values. If you leave an unfinished **Expression YAML**
edit, use **Restore draft** in the same session and correct the syntax before
applying. Unparseable expression text stays out of recovery files.

Section guidance explains the common path without surrounding every label with
helper copy. Ambiguous, high-risk, or syntax-sensitive controls keep targeted
tooltips and concrete examples, such as `ih_ai_engagement` for a processor ID
or `Channel, Direction` for grouping dimensions. Editable table columns expose
help from their headers where the meaning is not already evident. These focused
definitions are shared with AI Configuration Studio and the KPI recipe library.

The Processor editor groups short identity fields into compact rows and gives
dimension selectors more room. Source-field selectors combine discovered
schema fields with fields referenced by source transforms and processors,
including the `entities.subject` field. Selectors that open an object for
editing lead with its stable technical ID, followed by a concise human label
and kind. Review, metric-binding, and report selectors remain human-first, with
the stable ID shown second when it helps disambiguate similar names.

New processor templates derive the Subject Entity Field from the selected
source's first natural-key field. If no natural key exists, the Builder may use
an identity-like field observed in the source sample; otherwise the field stays
explicitly empty and the editor asks you to select an existing source field.

Source schema discovery and dimension profiling share one bounded inspection.
Existing-source editors inspect on demand. A create-source editor does not read
files when it first opens; choose the optional **Load sample** step after setting
Reader, Root, File Pattern, and grouping when you want its field controls
populated from a representative match. The first uncached read shows an
**Inspecting source** status; later controls reuse the bounded result while the
workspace, reader definition, and discovered file identity remain unchanged.
If inspection fails, the inline message names the source and path pattern.
Correct the reader, path, or permissions issue, then choose **Retry source
inspection** to invalidate only that source inspection. In create mode, choose
**Load sample** again after replacing or changing the matching sample files.
The same observed physical fields feed Workspace Health validation. Returning
to Workspace Health shows **Reload sample**, so schema-aware validation can be
refreshed without reopening or recreating the source.

Catalog-only validation remains conservative because YAML does not enumerate
every raw column. Data Load therefore keeps the **Validation Sample** panel
available even when Catalog Health is blocked. Loading a matching sample
revalidates the catalog against its observed fields and unlocks the data-run
controls when the transforms are valid; genuinely missing fields and
transform-order mistakes remain blocking authoring errors. When ingestion
starts, structural catalog validation still runs, while physical source
expressions are evaluated by the reader and transform executor against the
actual chunks instead of the incomplete catalog-inferred schema.

### Adding a source

Choose **Create New Source** on **Sources**. In an empty workspace, the source
creator opens automatically. The initial template uses the Parquet reader,
`data` as its workspace-relative root, and `**/*.parquet` as its recursive file
pattern. Change the reader, root, pattern, grouping, schema, defaults, filters,
or calculated fields in the same editor used for existing sources.

After the file settings are correct, optionally choose **Load sample**. Builder
reads one bounded matching sample, keeps only its field names and types in the
editor session, and populates Timestamp Column, Natural Key, Drop Columns, defaults, filters, and
calculated-field selectors. The preview does not ingest data or write catalog
configuration. Changing reader, root, pattern, or grouping marks the preview
stale and asks you to reload it. A failed reload clears the observed fields.
Builder also stops using them for validation if the workspace or source changes
or a sampled file disappears, changes size, or has a new modification time.
Choose **Load sample** again after fixing the source.
Rename / Capitalize updates the displayed field
names without another file read.

Enter a unique, reference-safe Source ID. The Builder rejects a duplicate ID
instead of silently replacing an existing source. Review the generated YAML,
then choose **Apply to workspace**. Apply validates and writes the source in the
catalog transaction, returns the editor to **Edit Existing Source**, and does
not run data. Use **Data Load** separately after files are available.
Apply inspects the current draft ID and reader settings, then evolves the
observed physical columns through transforms in order. Calculated fields may
therefore reference effective names such as `Channel` in the same create
operation that enables `rename_capitalize` for a physical `pyChannel` column.

**Timestamp Column** accepts an observed field or a typed name. The suggestion
leaves the schema unchanged until you choose a value. Select a timestamp for
time-based analysis. A summary can omit it.

When the Timestamp Column is `OutcomeDate` or `OutcomeTime`, create mode adds
the standard Pega preprocessing transforms to the generated source: it parses
the outcome timestamp (and `DecisionTime` when present), derives calendar
fields, derives `ActionID` from `Issue`, `Group`, and `Name` when available,
and casts the available propensity, priority, and revenue fields to `Float64`.
Loaded sample fields constrain these generated references so an optional
standard field is not added when it is absent. Use **Materialize Transforms**
to collect each transformed chunk once in memory for reuse by all processors;
leave it off when the chunk may not fit comfortably in memory.

Source filters support both the Rules grid and an editable **Filter AST YAML**
area in Raw AST mode. Invalid YAML or expression DSL stays in the draft and
blocks Apply with an inline error; it is never replaced by a read-only `{}`.
Choosing **Discard draft**, or deleting the source being edited, clears the
source widgets before the next full render so a later create operation starts
from the default template rather than inheriting stale values.

Use **AI Configuration Studio** instead when a sample-first workflow should
infer format-specific defaults and propose a dependency-closed catalog bundle
for review.

When **Use Rename / Capitalize Transform** is enabled, the Sample preview changes
immediately to the transformed schema. Every later field control and validation
uses those transformed names: for example, select `Channel` in required-field
mapping, defaults, filters, calculations, field approval, processors, and
Copilot operations after a source `pyChannel` becomes `Channel`. Metric
dimension properties, dashboard page filters, and report tile fields follow
the same contract. A stale raw reference such as `pyChannel` is rejected while
the transform is enabled.
Turning the transform off restores the raw schema and remaps compatible editor
state back to the source names.

### Recovering unapplied drafts

While at least one recoverable draft exists, Configuration Builder atomically
writes `meta/config_builder_checkpoint.json`. The checkpoint contains the
current step, a UTC timestamp, the full base-catalog hash, and only JSON-safe,
non-secret draft/widget data. Chat guidance and any draft containing prompt,
provider, API credential, token, password, sample/upload, bytes, DataFrame, or
raw-provider state that cannot be removed without making the draft incomplete
are not checkpointed.

When several tabs have saved drafts, select a **Recovery copy** by step, UTC
timestamp, and revision. Choose **Restore checkpoint** and open the relevant
editor to **Restore draft**, or choose **Discard checkpoint** for that copy.
Starting a new draft without selecting a copy leaves the existing copies
available for a future session. Restore skips button actions, including those
in older checkpoints. Each object must match its current baseline and pass validation
before **Apply to workspace** becomes available. If the catalog hash changed,
Builder shows **Reconciliation required** and never silently applies the older
draft.

The newest copy uses `meta/config_builder_checkpoint.json`. Other tabs' copies
use `meta/config_builder_checkpoint.<sha256>.json`. Applying or discarding the
last recoverable draft in a tab removes only its own revision. Copies expire
after seven days. Builder removes expired or malformed files on the next visit.
Deleting a copy never changes the applied YAML catalog.

## Dimensions

The Dimensions step is processor-independent. It edits one workspace-level
list of common business dimensions, persisted as `defaults.dimensions` in
`pipelines.yaml`. Every processor created afterwards starts from the common
dimensions its source can actually provide (matched case-insensitively
against the source's fields) as its Group By, and each processor may extend
or trim that list in the Processors step.

The **Processor Coverage** panel shows how the shared list maps onto existing
processors and which applicable common dimensions each one is missing. An
explicit toggle extends every existing processor with its missing applicable
dimensions inside the same Apply transaction. A processor's variant column
counts as covered: the processor already persists it as a dimension, and
validation rejects repeating it in group-by. Applying only the common list
never requires a data run; extending processors changes their aggregate
computation contract, so the Apply outcome then names the affected sources
and offers **Run data**.

Dimension recommendations are ranked as **Recommended**, **Review**, or
**Avoid**. Recommended and Review candidates may be selected for the draft by
default. Avoid candidates are never preselected; adding one must be an explicit
choice.

Dimension Packs present available, selected, and missing source fields as
responsive chips. One-Click Promotion leads with recommendation, group-by
safety, cardinality, null percentage, and the review reason. Exact profile and
pack values remain available as collapsed JSON technical detail.

## Processors

Selecting a **Kind** while creating a processor auto-fills the Description
with that kind's definition; text you typed yourself is never overwritten. A
short guide under Group By explains what the kind is for and lists example
KPIs (for `entity_set`: unique counts, audience overlap, Top-N frequent
values).

**Auto Outputs** starts from the selected kind's engine-default states (binary
outcome: counts plus a unique-subject sketch; entity set: CPC and theta sketches
over the entity column; derived kinds show their computed states). Switching
kind reseeds those defaults while preserving rows whose state, type, source
column, or **Enabled** value you changed. In particular, disabling a default
row remains an intentional edit. Add further sketch states (Top-K, CPC, theta,
digests) with **Add state** or as grid rows when the kind supports them.
**Parameters YAML** round-trips state-specific settings such as `lg_k`, `k`,
`lg_max_map_size`, `weight`, `mean`, `score_property`, and `outcome`; **Type**
and **Source Column** remain separate fields and cannot be redefined there.
After a state is added, the popover clears before the next state is authored.
Sketch-size keys are checked against the selected type so, for example,
`lg_max_map_size` cannot leak from a Top-K state into a CPC or theta state.

For `numeric_distribution`, selecting a **Numeric Property** immediately adds
its count, pooled mean, pooled variance, minimum, maximum, and selected
t-digest/KLL rows to **Processor Sketches**. The operation is additive and
idempotent: existing and manually edited rows are not replaced. Count and mean
are included because pooled variance needs both merge dependencies.

Applying or updating a processor automatically adds one distribution metric for
every unconditioned t-digest or KLL state that does not already have one. The
metric omits `quantile`, so it reads the median as its primary value and exposes
the full quantile suite to distribution charts. A numeric pooled-variance state
also creates a standard-deviation formula metric using `sqrt(variance)`;
standard deviation is derived rather than persisted because variance is the
mergeable aggregate. Existing generated metrics are reused, explicit percentile
metrics remain separate, and outcome-specific positive/negative digests are
left as internal inputs to curve and calibration metrics. The processor and any
automatic metrics are written in the same validated transaction; the separate
data run materializes the new state.

Kind-specific settings cover every engine-read property: `entity_set` exposes
the sketched **Entity Column**, and `entity_lifecycle` exposes its customer,
order, monetary, and purchase-date key columns.

**Dedup Keys** is available only for `binary_outcome` and
`score_distribution`, the processor kinds that consume `dedup_keys` at runtime.
Rows with the same configured values are counted once within each load chunk;
leaving the control empty aggregates every row. Other processor kinds do not
persist a no-op dedup setting.

Renaming an existing processor is one transactional catalog change. It replaces
the old processor ID, retargets metrics whose `source` referenced that ID, and
moves the matching Chat With Data description in `ai.yaml` before validating
the resulting workspace.

## Metrics

When two metric choices share the same processor, label, and kind, the
selector includes the metric ID in each matching label. Type that ID to
select the right metric. The same labels appear in report filters and the
tile editor. **Find in catalog** can search any metric by ID.

Choose **Create Metric**, then **From Recipe Library** for a reviewed business
definition or **From Scratch** for the direct editor. The recipe path asks you
to bind a compatible processor, business fields, algorithms, or ordered funnel
stages. With no existing pages, turn on **Add the recommended tile to a report**
and enter a report name to create the first page. Leave it off for a metric
only. Choose **Review changes** to inspect the exact processor, metric, and
optional report patches. The one top action then applies the reviewed recipe.

If a recipe adds aggregate state, the Apply outcome names the affected source
and offers **Run data**. The transaction does not start that run. After a
successful metric Apply, the Builder reloads the catalog and opens the saved
metric for maintenance. See the
[KPI recipe reference](../../reference/kpi-recipes.md).

The main editor exposes **Metric Label** directly below the immutable Metric
ID. This is the human-readable `display.label` used by report axes and
selectors; leave it blank to fall back to a label derived from the Metric ID.
Unit, number format, and favorable direction remain under **Report
presentation**.

Changing the label, description, or report presentation preserves the KPI
recipe binding. Editing the calculation turns it into a custom metric.

If Workspace Health reports an unknown processor, open **Metrics → Edit
Existing Metric** and choose the entry marked **Repair**. Select a replacement
for every affected metric. Check the validation messages for missing states
or incompatible report outputs. **Apply to workspace** saves the replacements
together once the catalog passes validation. The metric IDs, calculations,
and report bindings stay in place.

Use the following pattern for a new metric's **Description**. Fill in the parts
that distinguish it from the other metrics in the catalog.

> Use for [business question]. Within [eligible population and time window],
> [counting unit and calculation, including numerator and denominator for a rate].
> For [unqualified wording], use [default metric and output]. For [more specific
> wording], use [alternative]. Filter or sort by [output] when [validity condition].

Use the actual output names, units and configured groups. For example, an
experiment significance metric can specify Pearson `chi2_p_val` across all
nonempty arms. Its p-value is null if fewer than two arms contribute or the
pooled outcomes contain only one class.
An explicit Test vs Control question selects the two-proportion `z_p_val`.
For effect size, distinguish percentage points from relative percent change.
For a funnel, say whether the operands count events or distinct customers.
If the catalog owner has not chosen a default, identify the question that
resolves the choice. Review related descriptions together in the draft preview.

Generated Metric IDs are always ASCII-safe, including when the display name
contains accents or other Unicode characters. If a manually entered ID is
invalid, the draft remains available for correction but does not prevent
continuing to Reports.

A digest state is the mergeable binary accumulator persisted by a processor;
it is not itself a public query result. Its automatically authored distribution
metric is the stable catalog name that tells the query layer to decode that
state and lets reports bind to it. Use **Create Metric** only for additional
named percentiles or other derived interpretations of the same digest.

## Reports and tiles

With no tiles, **Reports / Tiles** hides library filters. It can start with
the newly installed or only metric, its recommended chart, an editable report
name, **Overview** and a card title from the metric label. Choose a chart in
the library or edit the proposal to start a draft. Once tiles exist, use
**Filter by metric** to narrow the library and **Metric** to set the tile's
calculation.

Open **Reports / Tiles** and select a tile in the report library. Dashboard
and page pickers show the title and ID. Dashboard titles that repeat across
the workspace and page titles that repeat within a dashboard produce warnings.

| Action | Result when you apply |
|---|---|
| **Edit** | Updates the tile at its original dashboard, page, and tile ID. |
| **Move** | Transfers the tile to the selected page with its original ID. The source page remains available. An occupied destination blocks the move. |
| **Duplicate** | Starts a draft from the source tile, gives the copy an unused ID, and lets you choose its destination. |
| **New** | Creates a tile with a catalog-wide unique ID. |

Visual and Raw YAML use the same save rules. Review the full destination path
and the proposed diff before **Apply to workspace**. The diff includes edits
to dashboard title and layout, page title, filters, time ranges, and the tile.
Apply validates the proposal and checks the catalog revision under the authoring
lock. If another author changed the catalog, discard the stale draft and reopen
the tile. Creating or moving a tile writes the reviewed dashboard change once.

An older catalog may already reuse a tile ID on different pages. Validation
lists the conflicting paths and permits unrelated edits while you repair the
IDs. The writer rejects new cross-page collisions. Duplicate IDs within a page
are validation errors.

After restoring a checkpoint, open **Reports / Tiles** to review the saved
source and destination. An older draft with different source and destination
pages requires **Review as move** before Apply. Use **Edit recovered proposal**
to adjust the dashboard, page, or tile YAML during review, or **Discard draft**
to remove the proposal. Each save rechecks the original catalog revision.

Visual mode preserves settings outside its controls. A new Raw YAML draft
starts from the same scaffold as Visual mode. The tile text survives reruns
caused by page settings, and editing a new dashboard name preserves the page
name you entered. The editor saves trimmed dashboard and page titles.

Box plots bind only to a `distribution` metric. The selected metric already
identifies its processor digest and source property, so the tile exposes no
separate Property, Y, or Value control. Use X, Color, and optional facets only
to group the selected distribution.

The collapsed **Report inventory** is searchable and uses dashboard, page,
tile, metric, and chart labels designed for recognition. Enable technical IDs
only when exact catalog identity is needed. The visual report library groups
tiles by purpose and chart type and keeps large groups behind a compact
selector. Its chart labels and purposes are shared with both chart selectors;
the persisted chart kind remains visible only as secondary technical detail and
normally round-trips unchanged.

Heatmaps use one adaptive **Heatmap** choice. The selected metric supplies cell
intensity, so there is no Value or Color field. X and optional Y contain only
configured time grains and persisted processor dimensions. Leave Y empty with
a daily X for a calendar layout; set both axes for a matrix or cohort layout.
Intensity is selected only from the chosen metric's read-only output contract;
there are no separate Property or statistic controls. Retired heatmap aliases
are rejected by catalog-v2 validation.

Combo charts also use metric-owned values. The tile's selected **Metric**
supplies the primary Y series, so no Y field is shown. **Y2 Metric** offers
only other scalar metrics with the same metric kind and backing processor.
The report query derives both metrics independently and joins them on their
shared time and dimension keys.

Pareto charts follow the same metric-owned Y convention. Choose only the X
category; the selected metric supplies the ranked bar values and cumulative
share curve.

Waterfall charts also derive Y from the selected metric. Choose only the X
category. Bar colors are assigned by change semantics (increase, decrease, or
total), so Waterfall has no selectable Color dimension or facet controls.

Polar bar charts derive Radius from the selected metric. Choose only the
Theta category and optional Color grouping.

Treemap charts derive Color from the selected metric. Choose only the Path
hierarchy; advanced mode may optionally configure a separate size value.

Donut charts derive slice values from the selected metric. Choose only the
Names category and optional Color grouping.

Sankey charts derive link values from the selected metric. Choose an ordered
**Flow Path** containing at least two time/dimension fields. Every adjacent
pair becomes another link layer; legacy Source/Target tiles remain readable
and are migrated to Flow Path when edited visually.

The Metric editor shows **Outputs** as a read-only list computed from the
metric kind and its configuration. In report charts where the measure was
previously implicit—KPI, Gauge, Line, Bar, Stacked Area, Waterfall, Pareto,
Combo primary Y, Polar radius, Treemap value/color, Donut value, Sankey value,
and Heatmap intensity—the visual and advanced editors show the corresponding
role as a metric-output selector. It contains only that read-only output list.

Interval charts separate category and numeric roles. Choose a time or dimension
for X; Y and every Error field offer only outputs produced by the selected
metric. Variant comparison metrics therefore expose their estimates, confidence
bounds, standard error, lift, and related statistics without mixing dimensions
into numeric selectors.

The library always shows every purpose group and every chart kind of the
active group, whether or not the workspace uses it yet. Kinds with configured
reports list them as selectable pills; kinds without any offer **Create … 
report**, which opens a new tile draft with that chart preselected (and the
metric filter's metric, when one is chosen). Chart availability inside the
draft still follows the chosen metric's compatibility. A search hides chart
kinds without matching tiles, since searching targets existing reports.

## Removing catalog definitions

Deletion always starts from the explicitly selected object and shows exact
`dashboard/page/tile` paths before it can change the workspace.

- On **Sources**, **Delete source** previews its processors, direct and
  transitive dependent metrics, report tiles, and page filters that would have
  no remaining tile support.
- On **Processors** in **Edit Existing Processor**, **Delete processor** keeps
  the source and every other processor while cascading the selected
  processor's direct and transitive dependent metrics, tiles, and unsupported
  page filters.
- On **Metrics** in **Edit Existing Metric**, **Delete metric** never selects a
  neighboring metric implicitly. Metrics with `depends_on` references block
  the deletion until those references are resolved. If report tiles use the
  metric, you must separately choose to cascade those exact tiles before the
  final confirmation becomes available.

Builder checks the reviewed catalog version under the write lock before
deleting a source, processor, or metric. If the catalog changed, reopen the
dialog and review the new dependency list before confirming again.

Each confirmed deletion updates the affected catalog files and related
`ai.yaml` descriptions in one rollback boundary, then validates the resulting
workspace. Source, processor, metric, and tile cascades retain dashboard and
page containers. To remove a container, open **Report inventory → Manage
dashboards** and confirm the exact page or dashboard target separately. A page
confirmation cannot authorize another page or the whole dashboard; deleting
the last page also removes its dashboard. Aggregate Parquet files and run
history are not deleted by catalog CRUD; use the separate `valuestream vacuum`
lifecycle when persisted files are eligible for removal.

## Exporting

**Export current workspace** offers a next action after an Apply. Downloads
always contain the applied YAML files. If a draft should be included, use its
**Review** button beside the downloads, apply the change in its editor, then
return to Export. You can also download the applied version and keep editing
later. Validation and collapsed YAML previews follow the download buttons.

## Related docs

- [Builder tutorial](../../tutorials/builder.md) — complete guided walkthrough.
- [Workspaces & catalog](workspaces-and-catalog.md) — the validate-load-verify
  loop this workflow supports.
- [Expression DSL](../../reference/expression-dsl.md) — formula grammar.
- [Chart catalog](../../reference/chart-catalog.md) — chart kinds and required
  tile fields.
