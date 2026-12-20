# Value Stream — Processor Specifications

This document specifies every built-in Processor in enough detail that an implementer can write the code from scratch without referring to the legacy application. Each spec covers:

- the YAML configuration shape,
- the input expectations on the Source schema,
- the output (state) schema at each grain,
- the chunk-aggregation algorithm (in pseudocode),
- the merge / compact algorithms,
- the derived metrics that bind to it,
- edge cases and invariants.

Companion docs:

- reference/algorithms.md — formulas for sketches, statistical tests, RFM, ML metrics.
- reference/expression-dsl.md — grammar for `filter` / `derive_column` / `expression` AST.
- reference/readers-and-formats.md — how Sources turn files into LazyFrames.

---

## 1. The Processor interface

Every processor implements the same Python protocol (sketched here in pseudocode for clarity). All references to "DataFrame" are Polars.

```python
class Processor(Protocol):

    # Static identity & configuration
    id: str
    kind: str              # one of binary_outcome | numeric_distribution | ...
    source_id: str
    group_by: list[str]    # transformed source columns preserved for reporting
    time.grain: str        # one physical base grain
    states: dict[str, StateSpec]
    config_hash: str

    # 1. Output schema announcement
    def schema(self, grain: str) -> pyarrow.Schema:
        """Returns the Parquet schema for one grain.
        Includes group-by columns, time-grain column,
        all state columns, and the 5 provenance columns."""

    # 2. Per-chunk aggregation
    def chunk_aggregate(
        self,
        lazy_frame: pl.LazyFrame,        # output of the source's transforms
        chunk_ctx: ChunkCtx,             # chunk_id, run_id, period, config_hash
    ) -> pl.DataFrame:                   # at the FINEST grain
        """Reduces the chunk's rows to one row per (group_by tuple, time_grain).
        Output schema must match self.schema(finest_grain)."""

    # 3. State merging across rows
    def merge(self, frame: pl.DataFrame) -> pl.DataFrame:
        """Group by (group_by columns + time_grain) and apply the per-state-type
        merge rule. Used by compaction and by the query layer to fold
        multiple chunks' partials into a single answer."""

    # 4. Base-grain projection/merge
    def compact(
        self,
        frame: pl.DataFrame,             # chunk aggregate
        target_grain: str,               # configured base grain
    ) -> pl.DataFrame:
        """Project or merge the chunk aggregate to the one stored base grain."""

    # 5. Optional: derived helpers
    def derive(self, frame: pl.DataFrame, params: dict) -> pl.DataFrame:
        """Some processors expose derived helpers (e.g. RFM segmentation);
        most leave this to the metric DSL."""
```

The default `merge` and `compact` implementations are generic — they iterate
over `self.states` and dispatch to the per-state-type merge rule. Ingestion
calls `compact` only for `time.grain`; query-time rollups reuse the same merge
contract for coarser calendar grains. Subclasses override the merge only when
it requires extra context (e.g. pooled variance needs the
`_n_minus1_variance` and `_n_mean_diff_sq` temporaries documented in
reference/algorithms.md §2.3).

When the target uses the processor's finest physical level, `compact` first
checks whether the prepared target keys are unique. Unique rows are projected
directly instead of re-merging singleton sketches; duplicate keys and every
coarser target continue through the normal state merge rules. The projected
result is stamped with the current chunk provenance and processor config hash
in the same way as a merged result.

The 5 provenance columns are added by the engine wrapper, not by the processor itself.

---

## 2. State types — quick reference

| State type | Storage dtype | Build from | Merge rule | Used by |
|---|---|---|---|---|
| `count` | `INT64` | `pl.len()` or `pl.sum(<bool 0/1>)` | `SUM` | binary_outcome, frequency_response, numeric_distribution, score_distribution, entity_lifecycle, funnel, snapshot |
| `value_sum` | `FLOAT64` | `pl.sum(col)` | `SUM` | binary_outcome, numeric_distribution, snapshot |
| `min` | matches data | `pl.min(col)` | `MIN` | numeric_distribution, entity_lifecycle |
| `max` | matches data | `pl.max(col)` | `MAX` | numeric_distribution, entity_lifecycle |
| `pooled_mean` | `FLOAT64` (explicit `source_column` or recipe plus `weight`) | `pl.mean(col)` or named recipe | `weighted_mean(value, weight)` | numeric_distribution, score_distribution |
| `pooled_variance` | `FLOAT64` (explicit `source_column`, `mean`, and `weight`) | `pl.var(col)` | Welford-merge | numeric_distribution |
| `tdigest` | `BLOB` | `datasketches.tdigest_double(k=500)` | deserialize/merge/serialize | numeric_distribution, score_distribution |
| `kll` | `BLOB` | `datasketches.kll_floats_sketch(k=200)` | KLL merge | optional, alternative to tdigest |
| `cpc` | `BLOB` | `datasketches.cpc_sketch(lg_k=11)` | union | default distinct count for binary_outcome, score_distribution, entity_lifecycle, entity_set, funnel, snapshot |
| `hll` | `BLOB` | `datasketches.hll_sketch(lg_k=12, tgt_type=HLL_8)` | union | explicitly selected distinct-count alternative |
| `theta` | `BLOB` | `datasketches.theta_sketch(lg_k=12)` | union/intersect/diff | entity_set (cohort) |
| `topk` | `BLOB` | `datasketches.frequent_strings_sketch(lg_max_map_size=10)` | merge | optional |

reference/algorithms.md gives the full algorithmic detail.

`count` and `value_sum` states may carry a `where` expression on processors
that accept those states. The predicate is applied to that state only, after
the processor-wide filter and any processor deduplication. For a distinct
count, excluded rows are removed before distinctness is evaluated; they do not
create a synthetic null member.

Configuration Builder exposes these kind-specific state settings through a
`Parameters YAML` mapping beside the state name, type, and source column. The
mapping is preserved in `processors.yaml`; `type` and `source_column` remain
dedicated fields. Empty mappings use the defaults shown above. The Builder
accepts `lg_k` only for CPC/HLL/theta states, `k` only for t-digest/KLL states,
and `lg_max_map_size` only for Top-K states.

Whenever a structured authoring path writes a processor, each unconditioned
t-digest or KLL state receives a persisted `distribution` metric if no
distribution binding exists.
The state remains the mergeable binary storage contract; the metric is the
public query/report binding. Explicit `quantile` metrics can coexist with it.
States marked `outcome: positive` or `outcome: negative` are excluded because
they are paired implementation inputs for curve and calibration metrics.

---

## 3. binary_outcome processor

### 3.1 Purpose

Counts of positive / negative / total rows per group-by tuple, optionally with `value_sum` columns and touchpoint attribution. Used for engagement (CTR), conversion (rate, revenue), and experiment (z/chi2/G).

### 3.2 YAML

```yaml
processors:
  - id: engagement                          # snake_case
    source: ih
    kind: binary_outcome
    group_by: [Day, Week, Month, Quarter, Year, Channel, PlacementType, Issue, Group, CustomerType]
    time:
      property: OutcomeTime
      grain: daily

    outcome:
      column: Outcome
      positive_values: [Clicked]
      negative_values: [Impression, Pending]

    dedup_keys: [InteractionID, ActionID, Rank]   # optional; default omitted

    variant_column: ModelControlGroup             # optional, enables variant_compare
    variant_role_map:                              # optional
      Test: Test
      Control: Control

    touchpoint:                                    # optional, conversion-style
      customer_column: CustomerID
      event_column: ConversionEventID
      output_state: Touchpoints

    value_aggs:                                    # optional, conversion-style
      - {column: Revenue, alias: Revenue, agg: sum}

    filter:                                        # optional, processor-level filter (AST)
      op: in
      column: ModelControlGroup
      values: [Test, Control]

    states:
      Count:               {type: count}
      Positives:           {type: count, outcome: positive}
      Negatives:           {type: count, outcome: negative}
      Revenue:             {type: value_sum, source_column: Revenue}     # for conversion
      Touchpoints:         {type: count}                                  # for conversion
      UniqueCustomers_cpc: {type: cpc, source_column: CustomerID, lg_k: 11}
      UniqueActions_cpc:   {type: cpc, source_column: ActionID,   lg_k: 11}
      TopCampaigns:        {type: topk, source_column: Campaign, lg_max_map_size: 10}
```

Three concrete bindings of this kind exist in the canonical workspace:

- `engagement` — variant_column = ModelControlGroup, no touchpoint, no value_aggs.
- `conversion` — no variant_column, with touchpoint and `Revenue` value_agg.
- `experiment` — `group_by` includes `ExperimentName` and `ExperimentGroup`, variant_column = ExperimentGroup, filter restricts to `ModelControlGroup ∈ [Test, Control]`.

### 3.3 Source schema requirements

The Source must, after its transforms, expose:

- `<outcome.column>` (string) — typically `Outcome`.
- All columns referenced in `group_by`.
- `<dedup_keys>` columns (default `InteractionID, ActionID, Rank`) — needed only if dedup is desired.
- `<variant_column>` (if set).
- `<touchpoint.customer_column>` and `<touchpoint.event_column>` (if touchpoint is set).
- `<value_aggs[*].column>` (if value_aggs is set).
- A calendar derivation: `Day` (date), `Month` (string YYYY-MM), `Year` (Int16), `Quarter` (string YYYY_Qn). The default `derive_calendar` transform produces these.

### 3.4 Output schema (daily grain)

```
+--------------------+--------+
| Day                | DATE   |  -- finest time grain
| <dim columns>      | string |
| <variant_column>   | string |  -- only if variant_column set
| <extra dim cols>   | string |
| Count              | INT64  |
| Positives          | INT64  |
| Negatives          | INT64  |
| <value_aggs aliases>|FLOAT64|  -- only if value_aggs set
| Touchpoints        | INT64  |  -- only if touchpoint set
| <configured CPC/HLL/Theta/Top-K sketch states> | BLOB   |
| pipeline_run_id    | UUID   |
| chunk_id           | STRING |
| period             | STRING |  -- "YYYY-MM"
| created_at         | TIMESTAMP |
| config_hash        | STRING |
+--------------------+--------+
```

`monthly` drops `Day`; `summary` drops `Day` and any other calendar dim (`Month`, `Year`, `Quarter`).

### 3.5 chunk_aggregate algorithm

```text
INPUT lazy_frame F (rows after source transforms)

# Step 1. Apply processor-level filter, if any.
if config.filter is set:
    F = F.filter(eval_ast(config.filter))

# Step 2. Restrict to known outcomes.
F = F.filter(F[outcome.column] in (positive_values + negative_values))

# Step 3. Compute the binary outcome.
F = F.with_columns(
    Outcome_Binary = (F[outcome.column] in positive_values).cast(Int8))

# Step 4. Deduplicate per (interaction key) keeping the most "positive" row.
if dedup_keys is set:
    F = F.filter(
        F.Outcome_Binary == max(F.Outcome_Binary).over(dedup_keys)
    )

# Step 5. Optional touchpoint attribution.
if touchpoint is set:
    T = (F.filter(Outcome_Binary == 1)
            .group_by([touchpoint.customer_column, touchpoint.event_column])
            .agg(pl.len().alias(touchpoint.output_state)))
    F = F.join(T, on=[touchpoint.customer_column, touchpoint.event_column], how="left")
    F = F.with_columns(F[touchpoint.output_state].fill_null(0))

# Step 6. Group-by and aggregate.
group_keys = group_by + (variant_column or []) + finest_time_grain_columns
agg_exprs = [
    pl.len().alias("Count"),
    pl.sum("Outcome_Binary").alias("Positives"),
    *[ getattr(pl.col(va.column), va.agg)().alias(va.alias) for va in value_aggs ],
    *[ pl.sum(touchpoint.output_state).alias(touchpoint.output_state) ] if touchpoint set,
    *[ build_sketch(pl.col(s.source_column), s).alias(name)
       for name, s in states.items() if s.type in ("cpc", "hll", "theta", "topk") ],
]
G = F.group_by(group_keys).agg(agg_exprs)

# Step 7. Compute Negatives.
G = G.with_columns(Negatives = G.Count - G.Positives)

OUTPUT G
```

### 3.6 merge algorithm

```text
INPUT frame F at some grain
group_keys = group_by + (variant_column or []) + time_grain_columns

# Apply per-state-type rule.
agg_exprs = []
for name, spec in states.items():
    if spec.type in (count, value_sum):
        agg_exprs.append(pl.sum(name).alias(name))
    elif spec.type in (cpc, hll, theta, topk):
        agg_exprs.append(merge_sketch(pl.col(name), spec).alias(name))
    elif spec.type in (min, max):
        agg_exprs.append(getattr(pl, spec.type)(name).alias(name))
    # ...

# Re-derive Negatives after sum (or carry it; both work).
M = F.group_by(group_keys).agg(agg_exprs)
M = M.with_columns(Negatives = M.Count - M.Positives)
OUTPUT M
```

### 3.7 compact algorithm

```text
INPUT finer_grain frame F, target_grain G

if target_grain == 'monthly':   drop_columns = ['Day']
if target_grain == 'summary':   drop_columns = ['Day', 'Month', 'Year', 'Quarter']

F2 = F.drop(drop_columns)
OUTPUT merge(F2)
```

### 3.8 Derived metrics (canonical bindings)

| Metric | Kind | Inputs | Output |
|---|---|---|---|
| `CTR` (engagement, conversion) | `formula` | `Positives, Negatives` | scalar per row |
| `ConversionRate` | `formula` (alias of `CTR`) | same | same |
| `StdErr` | `formula` | `CTR, Positives + Negatives` | √(p(1-p)/n) |
| `AvgTouchpoints` | `formula` | `Touchpoints, Positives` | mean per conversion |
| `Revenue` | (state column) | `Revenue` | passthrough |
| `Lift` | `variant_compare` | `Positives, Negatives` per variant | TestCTR, ControlCTR, AbsoluteRateDifference + CI, Lift + CI, Lift_Z_Score, Lift_P_Val, StdErr |
| `Proportion_Significance` | `proportion_test` | `variant_column`, `test_role`, `control_role`, `Positives`, `Negatives` | Count, Positives, Negatives, z_score, z_p_val |
| `Experiment_Significance` | `contingency_test` | `Positives, Negatives` per variant_column | chi2/G/z stats + odds ratio + CIs |
| `UniqueCustomers` | `approx_distinct_count` | `UniqueCustomers_cpc` | scalar per row |

See reference/algorithms.md §3 (variant_compare), §4 (contingency_test), §6 (CPC/HLL/Theta distinct).

### 3.9 Edge cases and invariants

- `Count = Positives + Negatives` always after dedup (rows with outcome ∉ positive ∪ negative are filtered out).
- Empty groups are written as zeros — the engine never silently drops a group-by tuple it has seen.
- Variant comparison requires *both* variant roles present; if a group has only `Test`, `Lift_*` columns are NULL.
- `variant_compare` and `proportion_test` select exactly the configured
  `test_role` and `control_role`; unrelated variants are excluded rather than
  being folded into the test population. Their `variant_column` must be
  persisted in processor `group_by` (or the processor's explicit
  `variant_column`) and is validated before ingestion.
- Sketch parameters must be identical for the same state across all chunks;
  changing parameter values or sketch type requires replay from source chunks.
- `dedup_keys` only matters within a chunk; cross-chunk dedup is impossible without raw rows. If exact cross-chunk dedup is needed, switch the relevant state to `theta` (set algebra at chunk boundaries).

---

## 4. numeric_distribution processor

### 4.1 Purpose

Per-group descriptive statistics for numeric properties: count, sum, mean, variance, min, max, plus a t-digest for arbitrary quantiles, ROC-style histograms, etc. Replaces the legacy `descriptive` family.

### 4.2 YAML

```yaml
processors:
  - id: descriptive
    source: ih
    kind: numeric_distribution
    group_by: [Day, Week, Month, Quarter, Year, Channel, CustomerType]
    time:
      property: OutcomeTime
      grain: daily
    properties: [ResponseTime]
    quantile_engine: tdigest
    states:
      ResponseTime_Count: {type: count}
      ResponseTime_Sum: {type: value_sum, source_column: ResponseTime}
      ResponseTime_Mean: {type: pooled_mean, source_column: ResponseTime, weight: ResponseTime_Count}
      ResponseTime_Var: {type: pooled_variance, source_column: ResponseTime, mean: ResponseTime_Mean, weight: ResponseTime_Count}
      ResponseTime_Min: {type: min, source_column: ResponseTime}
      ResponseTime_Max: {type: max, source_column: ResponseTime}
      ResponseTime_tdigest: {type: tdigest, source_column: ResponseTime, k: 500}
```

`properties` identifies the approved numeric inputs and `states` is the exact
persisted output contract. The engine does not generate, merge, or rename
states implicitly. In Configuration Builder, selecting a numeric property is
an authoring shortcut that appends the merge-safe `<property>_Count`,
`<property>_Mean`, `<property>_Var`, `<property>_Min`, `<property>_Max`, and
`<property>_<quantile_engine>` definitions to the editable state grid. Existing
or manually edited rows are preserved. Standard deviation is not persisted as
a separate state: applying the processor creates a formula metric that evaluates
`sqrt(<property>_Var)`. Sketch construction always uses the bulk implementation.

### 4.3 Source schema requirements

Each property in `properties` must exist in the Source's row schema. Numeric properties produce numeric states; string/categorical properties produce only `Count`. Group-by and time-grain columns must exist.

### 4.4 Output schema (daily grain, abbreviated)

```
| Day | <dim columns> |
| Outcome_Count       | INT64 |
| Propensity_Count    | INT64 |
| Propensity_Sum      | FLOAT64 |
| Propensity_Mean     | FLOAT64 |
| Propensity_Var      | FLOAT64 |
| Propensity_Min      | FLOAT64 |
| Propensity_Max      | FLOAT64 |
| Propensity_tdigest  | BLOB |
| ... (one set per numeric property) ...
| <provenance>
```

### 4.5 chunk_aggregate algorithm

```text
INPUT lazy_frame F

if config.filter:
    F = F.filter(eval_ast(config.filter))

properties = config.properties
schema = F.schema()
existing_props = [p for p in properties if p in schema]
numeric_props  = [p for p in existing_props if schema[p] is numeric]
group_keys = group_by + finest_time_grain_columns

agg_exprs = []
for p in existing_props:
    agg_exprs.append(pl.col(p).count().alias(f"{p}_Count"))
for p in numeric_props:
    agg_exprs += [
        pl.col(p).sum().alias(f"{p}_Sum"),
        pl.col(p).mean().alias(f"{p}_Mean"),
        pl.col(p).var().alias(f"{p}_Var"),
        pl.col(p).min().alias(f"{p}_Min"),
        pl.col(p).max().alias(f"{p}_Max"),
    ]

# t-digest state via map_groups (one struct field per numeric property,
# then unnest into top-level columns to avoid nested schema growth).
if config.quantile_engine == "tdigest":
    agg_exprs.append(map_groups_build_tdigests(numeric_props, k=500)
                       .alias("__tdigests"))

G = F.group_by(group_keys).agg(agg_exprs)
if "__tdigests" in G.columns:
    G = G.unnest("__tdigests")

OUTPUT G
```

`map_groups_build_tdigests(props, k)` builds one t-digest per numeric property by feeding the property's values into a `datasketches.tdigest_double(k)`. See reference/algorithms.md §2.4 for the exact procedure.

### 4.6 merge algorithm — pooled variance

The non-trivial part of merging is variance. `merge` follows the Welford pooled formula. For each numeric property `p`:

```text
let n_i  = group i's <p>_Count
let m_i  = group i's <p>_Mean
let v_i  = group i's <p>_Var

global_n    = sum(n_i)
global_mean = sum(n_i * m_i) / global_n        # weighted_mean
ssw         = sum((n_i - 1) * v_i)             # within-group SS
ssb         = sum(n_i * (m_i - global_mean)^2) # between-group SS
global_var  = (ssw + ssb) / (global_n - 1)     # pooled variance
```

The full implementation precomputes two helpers (`{p}_n_minus1_variance = (Count - 1) * Var`, `{p}_n_mean_diff_sq = Count * (Mean - GroupMean)^2`) per row before the group-by, then sums them, and finally divides by `global_n - 1`. This avoids a self-join and keeps the operation associative across multiple merge passes.

The merge rule for the t-digest column is "deserialize, merge, reserialize" via `datasketches`.

### 4.7 compact algorithm

Same shape as binary_outcome's: drop the appropriate calendar columns, then `merge`.

### 4.8 Derived metrics

| Metric | Kind | Inputs | Output |
|---|---|---|---|
| `Mean(p)`, `Var(p)`, `StdDev(p)` | (state passthrough or formula) | `<p>_Mean`, `<p>_Var` | scalar |
| `Distribution(p)` | `distribution` | `<p>_tdigest` or `<p>_kll` | quantile suite |
| `Median(p)`, `p25(p)`, `p75(p)`, `p90(p)`, `p95(p)`, `p99(p)` | `quantile` | digest state plus required `quantile` | scalar |
| `Skew(p)` | `formula` | `p25, p50, p75` | Bowley skew = `(p75 + p25 − 2·p50) / (p75 − p25)` |

`distribution` exposes the complete quantile suite to boxplots and related
charts. `quantile` always requires an explicit value between 0 and 1.
Configuration Builder automatically creates `StdDev(p)` as a formula metric
when it applies a numeric processor with a pooled-variance state.

### 4.9 Edge cases

- A property may exist in some chunks and not in others. The engine fills missing property states with sentinel values (`Count=0`, sketches empty) and never errors on a missing property.
- `Count <= 1` per group makes variance undefined; the engine emits NULL.
- Strings as properties must NOT be passed to numeric aggregations; the engine filters them automatically based on schema.

---

## 5. score_distribution processor

### 5.1 Purpose

ML model evaluation per group-by tuple: ranks the model's score by outcome,
stores per-outcome score t-digests, supports unconditioned t-digest/KLL states
and CPC/HLL/Theta/Top-K states over configured source fields, and computes
`personalization` and `novelty`. Replaces the legacy `model_ml_scores` family.

### 5.2 YAML

```yaml
processors:
  - id: model_ml_scores
    source: ih
    kind: score_distribution
    group_by: [Day, Week, Month, Quarter, Year, Channel, CustomerType]
    time:
      property: OutcomeTime
      grain: daily

    score_properties:
      - {column: Propensity, role: primary}
      - {column: FinalPropensity, role: calibrated}

    outcome:
      column: Outcome
      positive_values: [Clicked]
      negative_values: [Impression, Pending]

    dedup_keys: [InteractionID, ActionID, Rank]

    states:
      Count:                         {type: count}
      personalization:               {type: pooled_mean, weight: Count, recipe: personalization}
      novelty:                       {type: pooled_mean, weight: Count, recipe: novelty}
      Propensity_tdigest_positives:       {type: tdigest, source_column: Propensity,      score_property: Propensity,      outcome: positive, k: 500}
      Propensity_tdigest_negatives:       {type: tdigest, source_column: Propensity,      score_property: Propensity,      outcome: negative, k: 500}
      FinalPropensity_tdigest_positives:  {type: tdigest, source_column: FinalPropensity, score_property: FinalPropensity, outcome: positive, k: 500}
      FinalPropensity_tdigest_negatives:  {type: tdigest, source_column: FinalPropensity, score_property: FinalPropensity, outcome: negative, k: 500}
      UniqueCustomers_cpc:           {type: cpc, source_column: CustomerID, lg_k: 11}
      Priority_kll:                  {type: kll, source_column: Priority, k: 200}
      Category_topk:                 {type: topk, source_column: Category, lg_max_map_size: 10}
```

The ingestion runner assigns a hidden source-order index before transforms when
`personalization` or `novelty` is present. Their bounded samples are restored to
that source order inside the group callback, so Polars streaming scheduling and
the `bulk` sketch plan cannot silently select different rows. This stabilization
carries a score-processor algorithm revision in its computation hash. The
adaptive native Polars reductions for large personalization/novelty groups carry
a separate revision because their deterministic floating reduction can differ
from the scalar path in insignificant trailing digits. Together these revisions
require a replay for affected sources with older score-distribution aggregates;
unrelated sources retain their existing computation hashes. The hidden index is
discarded with the raw chunk and is never persisted.

### 5.3 chunk_aggregate algorithm

```text
F = lazy_frame
F = F.filter(F[outcome.column] in (pos ∪ neg))
F = F.with_columns(Outcome_Boolean = (F[outcome.column] in pos))
F = F.filter(any(Outcome_Boolean) over group_keys)             # drop groups with zero positives
F = F.filter(F.Outcome_Boolean == max(F.Outcome_Boolean).over(dedup_keys))
G = F.group_by(group_keys).agg(
    pl.len().alias("Count"),
    map_groups(personalization, [CustomerID, Name]).alias("personalization"),
    map_groups(novelty, [CustomerID, InteractionID, Name]).alias("novelty"),
    build_tdigest(F[states.Propensity_tdigest_positives.source_column] where Outcome_Boolean is true).alias("Propensity_tdigest_positives"),
    build_tdigest(F[states.Propensity_tdigest_negatives.source_column] where Outcome_Boolean is false).alias("Propensity_tdigest_negatives"),
    build_tdigest(F[states.FinalPropensity_tdigest_positives.source_column] where Outcome_Boolean is true).alias("FinalPropensity_tdigest_positives"),
    build_tdigest(F[states.FinalPropensity_tdigest_negatives.source_column] where Outcome_Boolean is false).alias("FinalPropensity_tdigest_negatives"),
    build_cpc(F[CustomerID]).alias("UniqueCustomers_cpc"),
)
```

`personalization` and `novelty` formulas live in reference/algorithms.md §5; their inputs are `(CustomerID, ActionName)` and `(CustomerID, InteractionID, ActionName)` respectively.

Each t-digest or KLL state selects its transformed input with the required
`source_column`. `score_properties` declares each score column and its role;
it does not generate states. Only states with
`outcome: positive` or `outcome: negative` apply an outcome-side filter.
Unconditioned states include all retained outcome rows. Explicit
CPC/HLL/Theta/Top-K states also require `source_column`.
Curve metrics then select stored positive and negative t-digest states with
`positive_state` and `negative_state` in `metrics.yaml`.

### 5.4 merge algorithm

- `Count` → SUM.
- `personalization`, `novelty` → weighted mean by `Count`.
- t-digest/KLL states → deserialize/merge/reserialize.
- CPC/HLL/Theta/Top-K states → their state-specific union/merge.

### 5.5 Derived metrics

| Metric | Kind | Inputs | Output |
|---|---|---|---|
| `ROC_AUC` | `curve_from_digests` | `<ScoreProperty>_tdigest_positives, <ScoreProperty>_tdigest_negatives` | scalar |
| `AvgPrecision` | `curve_from_digests` | same | scalar |
| `Calibration` | `calibration_from_digests` | same property-backed positive/negative digest pair | struct: bins, predicted, observed |
| `Personalization`, `Novelty` | (state passthrough) | `personalization`, `novelty` | scalar |
| `UniqueCustomers` | `approx_distinct_count` | `UniqueCustomers_cpc` | scalar |

reference/algorithms.md §4 describes the curve reconstruction.

### 5.6 Edge cases

- Empty positives or negatives: `ROC_AUC = 0`, `AP = 0`, calibration arrays default to `[0.0]`.
- Highly imbalanced groups: t-digest with `k=500` is well-calibrated for `n ≥ 100` per group; the engine emits a warning when a chunk produces a group with `Count < 100`.
- `Count < 50_000` uses the full group for `personalization` and `novelty`;
  `50_000 ≤ Count < 100_000` uses the second-half slice; `Count ≥ 100_000`
  uses a 50,000-row middle slice. These fixed implementation thresholds are
  specified in `reference/algorithms.md §5`.

---

## 6. entity_lifecycle processor (CLV)

### 6.1 Purpose

Per-customer lifetime aggregates from a transaction-like Source (Product Holdings). Used to derive RFM segments, CLV inputs, and downstream BG/NBD or Pareto/NBD models.

### 6.2 YAML

```yaml
processors:
  - id: clv
    source: holdings
    kind: entity_lifecycle
    group_by: [ControlGroup]
    time:
      property: PurchasedDateTime
      grain: summary
      calendar:
        timezone: UTC
        week_start: monday
        fiscal_year_start_month: 1

    keys:
      customer_id:    CustomerID
      order_id:       HoldingID
      monetary:       OneTimeCost
      purchase_date:  PurchasedDateTime

    lifespan_years: 9

    states:
      unique_holdings:      {type: count, source_column: HoldingID, distinct: true}
      lifetime_value:       {type: value_sum, source_column: OneTimeCost}
      MinPurchasedDate:     {type: min,       source_column: PurchasedDateTime}
      MaxPurchasedDate:     {type: max,       source_column: PurchasedDateTime}
      UniquePurchasers_cpc: {type: cpc, source_column: CustomerID, lg_k: 11}
```

### 6.3 chunk_aggregate algorithm

```text
F = lazy_frame
F = F.filter(F[purchase_date_col] > now() - relativedelta(years=lifespan_years))
F = F.with_columns(F[monetary_col].cast(Float64))

# Calendar derivation specific to lifecycle (per row).
F = F.with_columns(
    Day      = F[purchase_date_col].dt.date(),
    Month    = F[purchase_date_col].dt.strftime("%Y-%m"),
    Year     = F[purchase_date_col].dt.year().cast(String),
    Quarter  = concat(Year, "_Q", F[purchase_date_col].dt.quarter().cast(String)),
)

group_keys = group_by + [customer_id_col, "Year", "Quarter"]   # entity-level keys

agg = [
    build_state(state_id, typed_state_spec)
    for state_id, typed_state_spec in processor.states
]

G = F.group_by(group_keys).agg(agg)

OUTPUT G
```

### 6.4 merge / compact

- `unique_holdings` → SUM (per-(entity, year, quarter) granularity allows lossless sum across chunks).
- `lifetime_value` → SUM.
- `MinPurchasedDate`, `MaxPurchasedDate` → MIN/MAX.
- `UniquePurchasers_cpc` → union.
- Compaction to summary drops `Year, Quarter` and re-merges.

### 6.5 Derived metric — `lifecycle_summary` (RFM)

The metric explicitly binds the four required state roles; the names below are
examples, not reserved identifiers:

```yaml
CLV_Summary:
  processor: clv
  kind: lifecycle_summary
  entity_column: CustomerID
  holdings_state: unique_holdings
  monetary_state: lifetime_value
  first_purchase_state: MinPurchasedDate
  last_purchase_state: MaxPurchasedDate
```

```text
INPUT compacted lifecycle frame F

observation_end = max(F.MaxPurchasedDate)
group_keys      = group_by + [customer_id]    # entity-level

S = F.group_by(group_keys).agg([
    pl.n_unique(customer_id).alias("customers_count"),
    pl.sum(unique_holdings).alias("unique_holdings"),
    pl.sum(lifetime_value).alias("lifetime_value"),
    pl.min(MinPurchasedDate).alias("MinPurchasedDate"),
    pl.max(MaxPurchasedDate).alias("MaxPurchasedDate"),
])

S = S.with_columns(
    frequency      = unique_holdings - 1,
    recency_raw    = (MaxPurchasedDate - MinPurchasedDate).days,
    tenure         = (observation_end - MinPurchasedDate).days,
    monetary_value = lifetime_value / unique_holdings,
)
S = S.with_columns(
    recency        = tenure - recency_raw,                     # so larger = more recent
    monetary_value = if_else(frequency == 0, 0.0, monetary_value),
)

# Quartile labeling.
labels    = ["1","2","3","4"]
labels_r  = ["4","3","2","1"]    # reversed for recency

S = S.with_columns(
    f_quartile = bin_quantiles(frequency,                  4, labels,   right_closed=True),
    m_quartile = bin_quantiles(monetary_value.fill_nan(null), 4, labels, right_closed=True),
    r_quartile = bin_quantiles(recency,                    4, labels_r, right_closed=True),
)

S = S.with_columns(
    rfm_seg     = concat(r_quartile, f_quartile, m_quartile),
    rfm_segment = lookup_segment(rfm_seg, rfm_segments_dict, default="Unknown"),
    rfm_score   = mean(r_quartile.to_decimal, f_quartile.to_decimal, m_quartile.to_decimal),
)

OUTPUT S
```

`rfm_segments_dict` maps RFM codes (e.g. `"344"`) to segment names. Built-in presets: `retail_banking`, `telco`, `e_commerce`, `default`. See reference/algorithms.md §7 for the full code-to-segment tables.

### 6.6 Edge cases

- `unique_holdings` of 0 or 1 implies `frequency = 0` and forces `monetary_value = 0`.
- Customers with equal values receive the same quartile label. Repeated boundaries can leave bins empty.
- Customers with a single purchase get `recency = 0` (so `tenure - recency_raw = tenure`).

---

## 7. entity_set processor

### 7.1 Purpose

Pure approximate-set processor for unique-count style metrics that are not easily attached to another processor: DAU, MAU, unique reach, audience overlap, retention cohorts. Optional component (no equivalent in legacy app, but called out in `wiki/chunked-bi-metrics.md` and `wiki/industry-patterns-for-bi-metrics.md`).

### 7.2 YAML

```yaml
processors:
  - id: unique_users
    source: ih
    kind: entity_set
    group_by: [Day, Week, Month, Quarter, Year, Channel, PlacementType]
    time:
      property: OutcomeTime
      grain: daily
    states:
      ActiveUsers_cpc:    {type: cpc,   source_column: CustomerID, lg_k: 11}
      ActiveUsers_theta:  {type: theta, source_column: CustomerID, lg_k: 12}
```

### 7.3 chunk_aggregate algorithm

```text
G = F.group_by(group_by + finest_time_grain_columns).agg(
    build_cpc(F[source_column]).alias("ActiveUsers_cpc"),
    build_theta(F[source_column]).alias("ActiveUsers_theta"),
)
```

### 7.4 merge — set algebra

- CPC and HLL merge with `union`.
- Theta merges with `union`; intersect/diff are exposed via the metric DSL (`set_op` kind, see reference/algorithms.md §6).

### 7.5 Derived metrics

| Metric | Kind | Inputs | Output |
|---|---|---|---|
| `ActiveUsers` | `approx_distinct_count` | `ActiveUsers_cpc`, `ActiveUsers_hll`, or `ActiveUsers_theta` | scalar |
| `RetainedUsers_30d` | `set_op` | `ActiveUsers_theta(window_t-30, t-1)`, `ActiveUsers_theta(window_t-1)` | `count(intersection)` |
| `NewUsers_today` | `set_op` | `ActiveUsers_theta(today)`, `ActiveUsers_theta(history)` | `count(diff)` |

Relative `time_window` operands are evaluated from the daily aggregate at
`grain: summary`. Their anchor is the query `end` date when supplied, otherwise
the latest available `Day`. `last: Nd` is inclusive of the anchor; `between:
[offset_a, offset_b]` applies inclusive day/week offsets such as `[-30d,
-1d]`. Windowed set queries require a configured daily grain so retention is
computed from persisted sketches rather than raw events.

An operand without `time_window` means all aggregate history through the
anchor. When it is combined with a windowed operand, the planner removes the
query's lower scan bound so the all-time operand is not shortened by a report
date preset.

Reports therefore read exact daily freshness for windowed set metrics and
anchor relative presets to the latest common covered day across the page. A
partial month ending on September 18 remains anchored to September 18; its
monthly period label must not advance the window anchor to September 30.

The planner is responsible for finding the right `period` partitions and for assembling theta operands.

---

## 8. funnel processor

### 8.1 Purpose

Per-stage counts plus implied drop-off rates. Stage assignment is configured as a list of named conditions (AST). One row per `(group_by tuple, time_grain)` carries `<stage>_Count` for every stage.

### 8.2 YAML

```yaml
processors:
  - id: action_funnel
    source: ih
    kind: funnel
    group_by: [Day, Week, Month, Quarter, Year, Channel, PlacementType]
    time:
      property: OutcomeTime
      grain: daily
    stages:
      - {name: Impression, when: {op: eq, column: Outcome, value: Impression}}
      - {name: Clicked,    when: {op: eq, column: Outcome, value: Clicked}}
      - {name: Conversion, when: {op: eq, column: Outcome, value: Conversion}}
    entity: CustomerID                # optional; if set, also produces "<stage>_Customers_cpc"
    states:                           # optional unscoped recipe states
      Region_cpc:   {type: cpc, source_column: Region, lg_k: 11}
      Category_topk: {type: topk, source_column: Category, lg_max_map_size: 10}
```

### 8.3 chunk_aggregate

```text
F = lazy_frame
G = F.group_by(group_by + finest_time_grain_columns).agg([
    pl.sum(when(stage1.when).then(1).otherwise(0)).alias("Impression_Count"),
    pl.sum(when(stage2.when).then(1).otherwise(0)).alias("Clicked_Count"),
    pl.sum(when(stage3.when).then(1).otherwise(0)).alias("Conversion_Count"),
    *[ build_cpc(when(s.when).then(F[entity]).otherwise(NULL)).alias(f"{s.name}_Customers_cpc")
       for s in stages ] if entity is set,
    *[ build_configured_sketch(state.source_column).alias(state.name)
       for state in unscoped_sketch_states ]
])
```

Stage customer sketches remain conditioned by the stage expression. Explicit
states that do not use a generated stage-state name are unscoped and can build
CPC, HLL, Theta, or Top-K over any configured source field, even when the
funnel has no `entity` default.

### 8.4 Derived metrics

| Metric | Kind | Inputs | Output |
|---|---|---|---|
| `<stageA>_to_<stageB>_rate` | `formula` | `<B>_Count, <A>_Count` | `B / A` |
| `<stageA>_dropoff` | `formula` | `<A>_Count, <B>_Count` | `(A − B) / A` |

---

## 9. snapshot processor

### 9.1 Purpose

State KPIs that don't fit additive rollups — current open subscriptions, MRR today, current backlog, current open tickets. Two flavors:

- `periodic` — one snapshot per cadence (daily / weekly / monthly), each independent.
- `accumulating` — one row per business entity, mutated through milestones (created → first_response → resolved).

### 9.2 YAML — periodic

```yaml
processors:
  - id: subscription_state
    source: subscriptions
    kind: snapshot
    snapshot_kind: periodic
    cadence: daily
    group_by: [Day, Week, Month, Quarter, Year, Plan, Region]
    time:
      property: as_of_date
      grain: daily
    states:
      ActiveSubs:  {type: count}
      MRR:         {type: value_sum, source_column: monthly_recurring}
      ChurnedSubs: {type: count, where: {op: eq, column: status, value: churned}}
```

### 9.3 YAML — accumulating

```yaml
processors:
  - id: ticket_lifecycle
    source: tickets
    kind: snapshot
    snapshot_kind: accumulating
    entity: ticket_id
    group_by: [Team, Severity]
    time:
      property: created_at
      grain: summary
    milestones:
      - {name: created_at,        property: created_at}
      - {name: first_response_at, property: first_response_at}
      - {name: resolved_at,       property: resolved_at}
    states:
      OpenTickets:      {type: count, where: {op: is_null, column: resolved_at}}
      MeanResolveHours: {type: pooled_mean, source_metric: resolve_hours, weight: ResolvedTickets}
      ResolvedTickets:  {type: count, where: {op: not_null, column: resolved_at}}
```

### 9.4 chunk_aggregate (periodic)

```text
F = lazy_frame.with_columns(as_of_date = today())   # or chunk's effective date
G = F.group_by(group_by + ['as_of_date']).agg(...)
```

Periodic snapshots never add `entity` to their grouping key. If an `entity`
field is present for sketch source defaults, it remains an input column only;
the persisted aggregate still has one row per `(as_of_date, group_by_tuple)`.

Snapshot rows retain `as_of_date`; physical storage still uses the common
`period=YYYY-MM` hive partition derived from that date. The query layer keeps
the latest `as_of_date` (bounded by the query range when supplied).

### 9.5 chunk_aggregate (accumulating)

```text
For each entity in the chunk:
    - upsert the entity's row with the latest non-null milestone columns
    - state aggregates are recomputed from the merged row

The "merge" rule is therefore "MAX(as_of_date) wins per entity"
inside the snapshot.parquet, with a deterministic tiebreaker.
```

Accumulating snapshots first keep the latest row per entity within a chunk.
Across chunks, immutable partials coexist and the query merge keeps the latest
`as_of_date` per entity with `created_at` as the deterministic tiebreaker. This
preserves atomic publication and history; vacuum removes superseded files.

---

## 10. frequency_response processor

### 10.1 Purpose

`frequency_response` measures how the response to an action changes as the same
customer sees it again: the engagement rate after the 1st, 2nd, 3rd, ...
impression of the same action in a fixed trailing time window. Its purpose is
to show after how many impressions an action's response falls far enough that
it should stop being shown. It can split that curve by the action's rank inside
a configurable scope (for example channel and placement) and by whether the
customer already responded.

This is a sequence-aware processor. Its published contract remains
aggregate-first: only daily count states are queryable. Ingestion can
either rescan bounded source history or retain a minimal, rebuildable sharded
checkpoint that is never exposed to reports.

### 10.2 YAML

```yaml
processors:
  - id: frequency_response
    source: ih
    kind: frequency_response
    time:
      property: DecisionTime
      grain: daily
      calendar:
        timezone: UTC
    columns:
      customer: CustomerID
      interaction: InteractionID
      action: ActionID
      rank: Rank
    outcome:                         # classified exactly like binary_outcome
      column: Outcome
      positive_values: [Clicked]
      negative_values: [Impression, Pending]
    scope_by: [Channel, Placement]   # count impressions and rank actions inside these
    window_hours: 168
    partition_lag_hours: 24          # default 0; dependency padding only
    max_frequency: 20                # terminal impressions bucket (20 = 20+)
    max_rank: 3                      # terminal ScopeRank bucket (3 = 3+)
    frequency_column: ExposureBucket
    window_granularity: exact        # default; `daily` counts calendar days
    # customer_sample:               # optional deterministic customer subsample
    #   fraction: 0.125
    checkpoint:
      mode: persistent_sharded       # default: source_scan
      shards: 64                     # default 64; routing, not anonymization
      retention_days: 8              # optional; default/min ceil((168+24)/24)
      threads: 4                     # optional; rolling DuckDB connection only
      memory_limit: 4GB              # optional; rolling DuckDB connection only
    group_by:
      - Day
      - Channel
      - Placement
      - Name
      - ExposureBucket
      - ScopeRank                    # optional derived dimension
      - PriorPositive                # optional derived dimension
      - ConsecutiveNonResponses      # optional, exact only, 5 means 5+
      - TimeSinceLastExposure        # optional, exact only, four time bands
    states:
      Positives: {type: count, outcome: positive}
      Negatives: {type: count, outcome: negative}
```

These states are **canonical**: the processor classifies every contact as
positive or negative, so the state set is fixed and both configuration editors
render it read-only with a plain-language definition. A catalog may publish a
subset, but never a different name, type, or selector; anything else fails
validation. The engagement rate is `Positives / (Positives + Negatives)`.

`outcome` works exactly as in `binary_outcome`: every row whose outcome is one
of `positive_values` or `negative_values` is an **impression** of its action, at
any rank; rows with any other outcome are ignored. Both lists must be
non-empty and disjoint.

`scope_by` is a required list of zero or more **physical transformed source
columns**. It answers "inside what" the processor looks:

- the number of impressions counts the same customer and action with the same
  values of every `scope_by` field;
- `ScopeRank` ranks the decision's shown actions among those with the same
  `scope_by` values.

`[Channel, Placement]` keeps both apart; `[Placement]` counts a Web and a
Mobile impression of the same placement together; `[]` counts and ranks across
everything. `scope_by` must not repeat the customer, interaction, action, rank,
decision-time, or outcome bindings, and it is separate from the published
`group_by`. Rows with a null scope value cannot form a contact and are dropped.

The processor derives `Day`, the configured number-of-impressions column
(`frequency_column`), `ScopeRank`, `PriorPositive`, `ConsecutiveNonResponses`
and `TimeSinceLastExposure`. Other group-by columns must be present after
source transforms. Only the frequency column is required in `group_by`. The transformed
source must not already contain any of the derived names. Raw bindings may not
use the reserved `__valuestream_` prefix or a derived name. `rank` must have an
integer dtype; configure strict source casts when the raw export uses text
fields. These checks run on the target schema before it is combined with
history, so relaxed union coercion cannot mask a bad target day.

After classification and filtering, ingestion projects contact identity,
decision time, the current/history marker, raw report group fields, and the
internal rank, positive flag, and row-order fields needed for sequencing. The
exact-window Polars and DuckDB plans, and the daily DuckDB plan, omit the
`ScopeRank` and `PriorPositive` window calculations when those optional
dimensions are not published in `group_by`. The two exact-only dimensions
also run only when selected. Both reuse the existing exact checkpoint.
Each extra grouping can increase aggregate size and query time. Changing
`group_by` requires rebuilding this processor's aggregates from source.

A processor-level `filter` runs on transformed source rows before contacts,
number-of-impressions buckets, or derived columns exist. It may reference only
raw/transformed source fields. Filter derived dimensions at query time.
Canonical states do not accept state-level `where` expressions
or any other extra settings.

Catalogs written for the retired rank-2 opportunity contract fail validation
with a migration hint: `alternative_group_by` became `scope_by`;
`positive_values`, `exposure_values`, and `candidate_values` became the
`outcome` block; `columns.placement` moved into `scope_by`, `columns.outcome`
into `outcome.column`, and `columns.propensity` and `columns.priority` are no
longer used. Its states (`Responses`, `ComparableResponses`,
`RunnerPropensitySum`, the priority diagnostics, and the `Fresh*` states) are
reported as retired.

### 10.3 Contact and number-of-impressions semantics

For one target day, the engine plans the target chunk plus the bounded set of
preceding calendar-day chunks needed to cover
`window_hours + partition_lag_hours`. The latter field is an input-planning
allowance for sources whose partition timestamp can trail the configured
decision timestamp; it does not change the semantic exposure window.

With `checkpoint.mode: source_scan`, the processor receives the transformed
target/history rows in an ephemeral frame. With `persistent_sharded`, each raw
target is transformed, filtered, classified, projected, and assigned a
deterministic logical customer shard. Polars passes the complete prepared
current payload as an Arrow C Stream to a temporary relation in one long-lived
`rolling.duckdb` writer; it is not persisted. The database persists the
normalized impression history required by later targets, tagged with its
source chunk id and logical shard, plus a transactional fingerprint journal.

Both modes canonicalize the configured decision-time field to timezone-naive
UTC `Datetime(us)` truncated to whole seconds before contact normalization.
`Day` then attaches UTC and converts to the configured calendar timezone. A raw
decision-time field used in `group_by` therefore has the same type and value in
both modes; the strict `(t − window, t]` boundary is
evaluated at second precision, which both engines compute identically.
Dictionary-backed projected fields are likewise represented as strings in the
source-scan relational tail, matching DuckDB `VARCHAR`; customer sharding still
hashes the original logical `Categorical`/`Enum` value first.

Frequency targets run in ascending ISO-date order in one process. For each
logical shard, one native SQL plan combines temporary current impressions with
rolling history, performs cross-partition contact normalization, the exact
timestamp window, the prior-response test, and the scope rank, then streams
only enriched target contacts to Polars. Polars applies canonical count
aggregation, grouping, and provenance. Appending the target's narrow history,
recording its fingerprint, and pruning expired state is one DuckDB
transaction. Impression rows remain uncollapsed until current and history are
combined, preserving cross-partition duplicate precedence. The connection
remains open across the complete source run and closes once at the source-run
boundary.

The DuckDB connection is used only by its owning ingestion thread. A single
queried shard keeps the batched lazy Arrow-to-Polars path. With multiple shards,
the owner materializes the next shard as a detached Arrow table while one
worker aggregates the preceding detached table; at most two complete focal
shard results are live. DuckDB's `memory_limit` governs DuckDB, not those
detached Arrow/Polars allocations, so shard count remains the operator's bound
on this pipeline working set.

The two modes implement the same following rules:

1. A contact is identified by customer, interaction, action, the `scope_by`
   values, and rank. Repeated outcome rows for that contact are collapsed; a
   positive outcome wins over a negative one.
2. Every contact of the target chunk is emitted once. Historical rows influence
   the number of impressions, the prior-response flag, and the rank of a
   decision that straddles partitions, but are never emitted again.
3. The number of impressions counts the same customer, action, and `scope_by`
   values, at any rank, in the strict interval
   `(decision_time - window_hours, decision_time]`, including the current
   contact. Ties at the same second are ordered by interaction and source
   order. `max_frequency` is a terminal bucket: with a value of 7, the seventh
   and every later impression are stored as `7` and may be labelled `7+`.
4. `ScopeRank` is the dense rank of the recorded `rank` among the decision's
   contacts with the same customer, interaction, and `scope_by` values, so the
   first shown action in a placement is rank 1 whatever its interaction-wide
   arbitration rank. `max_rank` is its terminal bucket.
5. `PriorPositive` is true when an earlier contact in the same window, for the
   same customer, action, and `scope_by` values, was positive. The contact's
   own outcome and later contacts never count.
6. `ConsecutiveNonResponses` counts consecutive negative contacts immediately
   before the current one for that customer, action and scope, at any rank.
   Stop at the last positive or the start of the window, whichever is later.
   The published count is capped at 5 independently of `max_frequency`.
   For outcomes miss, miss, click, miss, the counts are 0, 1, 2, 0.
   A click contributes to the rate at the length of the run it ends.
7. `TimeSinceLastExposure` measures elapsed time from the immediately preceding
   contact in the same sequence, regardless of its outcome. Published values
   are `0. No prior exposure`, `1. Under 6h`, `2. 6 to <24h`, and `3. 24h+`.
   An earlier contact at the same second belongs in the under-6h band.
   A gap equal to or longer than `window_hours` means no prior exposure
   in this window. Contacts before the selected report dates can still qualify.

Both sequence dimensions require `window_granularity: exact`. Daily history
loses the ordering and elapsed time needed across midnight.

The fixed window makes the x-axis reproducible. It is not a calendar-week
bucket and it does not reset at midnight or on Monday.

### 10.4 Reading the curves

Customers who respond are usually shown the same action again more often than
customers who do not, and heavy visitors accumulate high impression counts. An
all-customer engagement curve can therefore rise with repeated impressions
even when each customer responds less every time. Split or filter by
`PriorPositive` before reading a decline as fatigue: the `PriorPositive = false`
curve answers "if the customer has not responded after N−1 impressions, how
likely is a response to the N-th?", which is the decision a frequency cap
makes. Keep `scope_by` fields apart in reports, because channel and placement
rates can differ tenfold and a pooled curve then mostly shows their mix. The
curves are observational, not a causal estimate of wearout.

For cooldown analysis, group the engagement rate and the impression count
by the same two dimensions. Compare gaps within one run length and check
the number of observations in each cell. Run length zero combines first
exposures in the window and repeats immediately after a positive. The gap
dimension separates them. An empty cell has no observed rate. Keep earlier
responders when studying resets, or filter `PriorPositive: false` for first
responses only. Test a proposed suppression rule against a holdout.

Example tiles for a catalog with the formulas below and both dimensions enabled:

```yaml
tiles:
  - id: engagement_by_run_and_gap
    title: Click rate by prior unanswered impressions and spacing
    description: Compare click rates across gaps at the same run length, including earlier clickers. Five includes longer runs.
    metric: EngagementRate
    chart: heatmap
    x: ConsecutiveNonResponses
    y: TimeSinceLastExposure
    value_format: percent
  - id: impressions_by_run_and_gap
    title: Impressions behind each click-rate cell
    description: Check the number of impressions behind each rate using the same scope and filters.
    metric: FrequencyImpressions
    chart: heatmap
    x: ConsecutiveNonResponses
    y: TimeSinceLastExposure
    value_format: integer
```

### 10.5 Merge and derived KPIs

All stored states merge by addition. Canonical formulas include:

```text
engagement rate = Positives / (Positives + Negatives)
impressions     = Positives + Negatives
```

`contact_policy.engagement_rate_by_impressions` installs the engagement rate as
a line over the frequency column.

`frequency_threshold_share` derives two query-time values from the same daily
count states without persisting another aggregate. With threshold `k`, its
primary output is
`sum(Positives + Negatives where frequency > k) / sum(Positives + Negatives)`;
`PositiveShareAboveThreshold` is
`sum(Positives where frequency > k) / sum(Positives)`. Both use zero for a zero
denominator. The query retains the frequency bucket while merging states, then
groups it away before dividing. A metric definition must set `threshold` below
`max_frequency`; the terminal bucket cannot resolve a cap at or above that
value. `positive_state` and `negative_state` bind the canonical states, and
`frequency_column` must match the processor's configured column. Grouping or
filtering a query by the frequency column is rejected for this metric kind.
It cannot participate in `depends_on` formulas because those formulas merge
away the bucket before they evaluate their dependencies.
The KPI library provides a repeat-share recipe (`k = 1`) and an editable
historical cap-cost recipe (default `k = 3`). The latter's positive share is
an observed share, not a causal forecast of conversions lost to a new cap.

### 10.6 Dependency, idempotency, and limitations

Sources bound to this processor must discover ISO `YYYY-MM-DD` chunk IDs. The
target chunk remains the output and idempotency unit, while its input
fingerprint includes every bounded history file. Changing a historical file
therefore invalidates each later target whose window depends on it. Ordinary
processors bound to the same source still receive only the target chunk.

`partition_lag_hours` defaults to `0`. Set it to a conservative upper bound
when chunk dates are based on a later event time (for example, outcome date
versus decision time). The planner reads
`ceil((window_hours + partition_lag_hours) / 24)` preceding calendar days, then
the processor still enforces `(decision_time - window_hours, decision_time]`
by timestamp. Exactness requires UTC-aligned daily chunk IDs, or an equivalent
partition convention whose displacement from decision time stays within the
configured allowance. Extra dependency days only increase source I/O.

For `window_granularity: daily`, that allowance is fixed at zero. The daily
algorithm still resets an intra-chunk counter at each UTC decision-day boundary
and deduplicates repeated historical contact identities across chunks in the
planned closure, but it cannot reconstruct a decision omitted from that
closure; zero lag is a source-partition contract, not proof inferred from the
chunk id.

Every transformed history chunk is validated independently for the decision
time, customer, interaction, action, rank, outcome, `scope_by`, and any
processor-filter fields before it is combined or checkpointed. This prevents a
relaxed multi-day schema union from turning a missing history key into null and
silently undercounting the number of impressions.

`checkpoint.mode` has these exact meanings:

- `source_scan` (the compatibility default) retains no processor state and
  rereads the bounded source closure for each target.
- `persistent_sharded` is the compatibility name for schema-revision-9 bounded
  rolling DuckDB state. Revision 9 is the default and only supported checkpoint
  schema. One `rolling.duckdb` has the stable path
  `.valuestream/state/frequency_response/source=<source>/processor=<processor>/rolling.duckdb`.
  Schema, hashing, Polars-version, processor-config, and layout values do not
  create directory levels. Schema and hashing revisions, Polars version,
  processor computation hash, shard count, history projection, and customer
  dtype are stored inside the database as compatibility metadata; DuckDB
  version is audit-only. Shard hashing revision 2 uses `pl.Expr.hash` with the
  single seed `0x243F6A8885A308D3`, compatible with the Polars 2.0 hash API.
  Schema revision 9 retains `seed_0` through `seed_3` as metadata slots, all
  mirroring that one seed; only `seed_0` is passed to the hash function. A hash
  revision or Polars version change reinitializes the checkpoint at the same
  path and rebuilds history from authoritative input before reuse.
  The complete current impressions remain temporary
  until the target succeeds; persisted exact history keeps every impression,
  normalized to one row per contact and source chunk (earliest decision time
  and source order, or-combined positive flag), and projected to customer,
  interaction, action, `scope_by` values, rank, decision time, positive flag,
  deterministic local order, source chunk id, and logical shard. Daily history
  instead keeps one row per contact, canonical UTC decision day, positive flag,
  and source chunk. Report dimensions and outcome values are omitted from
  history. `shards` is an integer from `1`
  through `4096` and defaults to `64`; it controls a logical partition, not a
  physical file count.

  Choosing `shards` trades fixed per-query cost against SQL working-set size:
  each target day runs one normalization/window plan per staged shard, so many
  shards on a small daily volume spend most of their time on per-plan
  overhead, while few shards on a large volume materialize large per-shard
  intermediates. As a starting point, keep the default `64` for daily volumes
  in the tens of millions of impression rows, and reduce toward `8`–`16` when a
  day stays below roughly a million rows. Changing `shards` never republishes
  aggregates; the rolling state is rebuilt automatically at the same path on
  the next run.

All fields under `checkpoint` are execution/storage settings. They remain in
the full catalog hash for audit but are excluded from processor and source
computation hashes:

- `mode` selects the exact execution path;
- `shards` selects logical SQL partitioning within the same stable rolling
  database;
- `retention_days` selects bounded live-state policy and is not part of
  artifact identity;
- `threads` and `memory_limit` tune only the rolling DuckDB connection
  (`SET threads` / `SET memory_limit`); when unset, DuckDB defaults apply.
  They never trigger a state rebuild. `memory_limit` accepts a positive
  absolute DuckDB size such as `512MiB`, `4GB`, or `1TB`; percentages and zero
  limits are rejected before the writer opens.

Changing these fields does not schedule aggregate replay. Unchanged targets
remain skipped. After a shard change, valid incompatible state is replaced at
the same path and initialized from authoritative IH when next opened. The new
database is validated in a sibling temporary file before an atomic swap.
`--force` explicitly rebuilds both aggregates and rolling state. Window,
partition lag, columns, filters, outcome/contact rules, groups, and states
remain result semantics and therefore do change computation hashes.

`window_granularity` selects how the exposure window is evaluated and is
**result semantics** (part of the computation hash):

- `exact` (default): the strict `(decision_time − window_hours, decision_time]`
  timestamp interval at second precision.
- `daily`: the impression count for a target contact is the number of
  impressions of the same customer and action inside the scope over the last
  `window_hours / 24` calendar days — the previous `window_hours / 24 − 1`
  full days come from day-level history, and the focal day itself is
  sequenced exactly. Days use the canonical UTC calendar date of the decision
  time. `window_hours` must be divisible by 24 and `partition_lag_hours` must
  be `0`. Current-day sequencing is partitioned by the canonical decision day,
  so a physical source chunk that contains adjacent UTC decision days does not
  carry a same-day counter across midnight. Rolling state persists contact
  identity and response per calendar day (no time-of-day or source order), and
  the per-target SQL globally deduplicates that identity across retained
  source chunks before replacing timestamp windowing with per-day impression
  and positive counters. `ScopeRank` uses the target day's contacts only.
  The approximation error is bounded by one day at the old edge of the
  window; the `max_frequency` terminal bucket absorbs most of it.

`customer_sample` optionally evaluates the processor over a deterministic
customer-hash subsample with otherwise exact semantics. Every row of a sampled
customer is kept in both execution modes and in history. The engagement rate by
bucket remains an approximate ratio estimated from the sample; numerator and denominator
totals can each be estimated by scaling by `1 / fraction`, but their finite-
sample ratio is not generally unbiased. Sampling is result
semantics: changing the effective `fraction` republishes the processor's
aggregates. The fraction must be an exact multiple of `0.000001`, from that
minimum through `1.0`, so the configured fraction, hash threshold, and
`1 / fraction` scale always describe the same cohort. Membership hashes the
customer key after conversion to Polars `String`, under the single fixed seed
`0x452821E638D01377` and a fixed modulus. Text, integer, and dictionary-backed
IDs share membership when they
render to the same string. Distinct renderings such as integer `2` and float
`2.0` remain distinct IDs; normalize such source drift explicitly in
`pipelines.yaml`. The Polars version is pinned into the computation contract,
so a Polars upgrade recomputes sampled processors rather than silently changing
membership. Sampling contract revision 3 records the single seed and replaces
the previous four-seed contract, so existing sampled aggregates are recomputed
on the next ingestion run. `fraction: 1.0` retains the explicit author setting
in the catalog but is computation-equivalent to omitting `customer_sample`. Small segments
become noisy under sampling; prefer it for high-volume decision-support
analytics.

`retention_days` optionally sets the number of source-day journal entries
kept in each processor's rolling state. Its default is
`ceil((window_hours + partition_lag_hours) / 24)`, and an explicit value cannot
be smaller. The default 168-hour window with zero lag therefore retains only
the last seven calendar source days; missing dates can leave fewer stored chunk
entries. Retention pruning occurs in the rolling writer transaction after each
committed target. The writer retains at most this many calendar source days of
history and journal entries. Replaying an older correction
rebuilds the required state from IH and may evict it again after the bounded
replay.
Opening an existing store applies the current retention even when every target
is skipped. A forced run replaces configured rolling state even when discovery
returns no chunks.

The rolling journal records each retained/processed ISO-date chunk and its
authoritative raw fingerprint. Before each pending target, it is reconciled
with that target's expected ordered history closure. If the journal is an exact
prefix, missing intermediate chunks—including chunks skipped by aggregate-
ledger reuse—are prepared from IH in date order without publishing aggregates.
Expired-prefix and state-ahead-suffix rows outside the target closure are
removed first. A fingerprint or order/non-prefix mismatch resets the required
closure. Valid but incompatible schema, hashing, processor, shard, or
projection metadata reinitializes the stable database and rebuilds it from IH;
checkpoint schemas are not migrated. Corrupt, identity-invalid, or customer-
dtype-drifted state fails closed; `--force` replaces it and rebuilds from IH
oldest-to-newest. Normalize customer dtype in source transforms if exports
drift.

Adding history, journal fingerprint, and retention deletes is one transaction.
That acceleration-state commit may precede aggregate publication, but it never
creates a chunk-ledger `ok` row or authorizes query visibility. DuckDB deletion
is logical. Every 30 committed source days, `CHECKPOINT` runs on the same open
connection to fold the expected WAL and partially reclaim or reuse deleted-row
space. It does not close the writer, guarantee complete compaction, or guarantee
an immediate file-size reduction. The WAL is expected while the writer is
active or recovering from a crash and must not be removed independently.

Queries, reports, DuckDB views, API/MCP, and SQL export cannot read
`rolling.duckdb`. Missing state is initialized from authoritative IH. Corrupt
state fails closed and can be replaced with a forced rebuild.
Earlier per-day checkpoints are incompatible acceleration state and are
rebuilt, not migrated, into schema-revision-9 state. Legacy nested identity
layouts are likewise obsolete and may be vacuumed. A
persistent frequency source processes target chunks oldest-to-newest in one
process; a requested `--parallel` value is capped at one for that source while
other source/processor semantics remain unchanged.

Customer hashing determines which logical shard to query; it does not anonymize
the original customer key retained for exact comparison. Treat the checkpoint
as sensitive source-derived data, apply workspace access/encryption and
retention controls, and tokenize or HMAC identifiers upstream where required.
Sampling or sketches are not a transparent replacement because they cannot
preserve exact event order and contact identity.
The source's exact logical customer dtype governs hashing and drift checks;
DuckDB's learned physical storage dtype is validated separately. Consequently,
Polars `Categorical` and `Enum` keys may persist physically as `VARCHAR` without
silently becoming compatible with a later `String` or differently ordered
`Enum` source.

The SQL is internal ingestion implementation, not governed workspace SQL. It
is parameterized by the processor's typed semantic contract and cannot be
called by reports, API/MCP, DuckDB aggregate views, or SQL export. The complete
physical decision is recorded in
[ADR 0008](../concepts/adr/0008-bounded-rolling-duckdb-state.md).

A late positive outcome that arrives in a later chunk is not allowed to rewrite
an already materialized earlier-day contact; recompute the affected source
history when corrected source files replace the original export. Its changed raw
fingerprint invalidates the same bounded target set in both modes and forces
rolling-state reconciliation/rebuild in persistent mode.

An impression is only an exposure proxy unless the source explicitly guarantees
viewability. The processor does not infer dismisses, irritation, or a dismiss
rate from ordinary IH outcomes. Such a curve requires an explicit dismiss
event in the source and a separately defined state contract.

## 11. Putting it together — example workspace

Catalog excerpt (pruned for clarity; full example in design/replacement-design.md Appendix A):

```yaml
processors:
  - {id: engagement,       source: ih,         kind: binary_outcome,        ...}
  - {id: conversion,       source: ih,         kind: binary_outcome,        ...}
  - {id: experiment,       source: ih,         kind: binary_outcome,        ...}
  - {id: descriptive,      source: ih,         kind: numeric_distribution,  ...}
  - {id: model_ml_scores,  source: ih,         kind: score_distribution,    ...}
  - {id: action_funnel,    source: ih,         kind: funnel,                ...}
  - {id: clv,              source: holdings,   kind: entity_lifecycle,      ...}
  - {id: unique_users,     source: ih,         kind: entity_set,            ...}
  - {id: subscription_state, source: subscriptions, kind: snapshot,         ...}
```

A workspace can have any subset of these. The `ih` Source is shared across most of them; running `valuestream run --source ih` reads each chunk once and fans out to all 6 IH-bound processors in parallel.

---

## 12. Implementation checklist

For each processor, the implementer must deliver:

1. A YAML schema fragment (JSON Schema) under `schemas/processors/<kind>.json`.
2. A Python class implementing the `Processor` protocol.
3. Unit tests:
   - `test_chunk_aggregate_basic` — small synthetic frame, exact expected aggregate.
   - `test_merge_associativity` — `merge(A, merge(B, C)) == merge(merge(A, B), C)` for all state types.
   - `test_compact_idempotent` — `compact(compact(F)) == compact(F)` (already at the target grain).
   - `test_pooled_variance_correctness` — pooled var matches a brute-force computation on the un-grouped data, within `1e-9`.
   - `test_tdigest_curve_correctness` — ROC AUC reconstructed from digests is within `1e-2` of `sklearn.metrics.roc_auc_score` on the raw scores.
   - `test_cpc_distinct_correctness` — CPC distinct-count estimates and bounds cover deterministic fixtures for `n ∈ {1e2, 1e4, 1e6}`.
   - `test_hll_state_contract` — an explicitly configured HLL state builds, merges, and queries correctly.
4. A markdown reference page in `docs/processors/<id>.md` describing the canonical YAML, expected Source schema, and example output.
