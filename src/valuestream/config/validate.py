"""Catalog-level validation.

Stitches the structural loader (``valuestream.config.loader``) and the
expression validator (``valuestream.expr.validator``) into a single pass:

1. Every Source referenced by a Processor exists.
2. Every Processor referenced by a Metric exists.
3. Every Metric referenced by a Tile exists.
4. Every metric ``formula`` expression type-checks against the processor's
   state columns (plus dependency metrics).
5. Per-source expression contexts (transform filters, processor filters)
   structurally parse — Pydantic already ensures that — and we sanity-check
   their column references against a best-effort "discovered" schema
   built from the source's transforms.

Per-state dtype inference (count → Int64, value_sum → Float64, …) is
documented inline. Sketch-typed states (cpc, hll, theta, tdigest, kll, topk)
have no public dtype — they're modeled as ``String`` placeholders so
column-existence checks succeed but type-checking on them is permissive.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from valuestream.charts.recipes import (
    HEATMAP_CHARTS,
    RECIPES,
    SUPPORTED_TILE_FIELDS,
    TILE_REQUIRED_ALTERNATIVES,
)
from valuestream.config import model
from valuestream.config.report_fields import (
    histogram_digest_state,
    metric_output_columns,
    report_axis_options,
    report_field_options,
)
from valuestream.expr import ast as expr_ast
from valuestream.expr.validator import (
    Issue,
    ValidationError,
)
from valuestream.expr.validator import (
    validate as validate_expr,
)
from valuestream.utils.names import capitalize_fields
from valuestream.utils.timer import timed

# State-type → public Dtype. Sketches surface as ``String`` (Phase-0
# placeholder) since the validator's Dtype enum has no Bytes/Sketch.
_STATE_TYPE_DTYPE: Mapping[str, expr_ast.Dtype] = {
    "count": "Int64",
    "value_sum": "Float64",
    "min": "Float64",
    "max": "Float64",
    "pooled_mean": "Float64",
    "pooled_variance": "Float64",
    "tdigest": "String",
    "kll": "String",
    "cpc": "String",
    "hll": "String",
    "theta": "String",
    "topk": "String",
}


@dataclass(frozen=True)
class CatalogIssue:
    """One catalog-level validation finding."""

    location: str
    message: str
    severity: str = "error"


@dataclass
class CatalogValidationResult:
    """Outcome of :func:`validate_catalog`.

    ``ok`` is true iff there are no error-severity issues. Warnings (e.g.
    ``now()`` usage in an expression) do not flip ``ok``.
    """

    ok: bool
    issues: list[CatalogIssue] = field(default_factory=list)


@timed
def validate_catalog(  # noqa: PLR0915
    catalog: model.Catalog,
    *,
    source_columns_by_id: Mapping[str, Iterable[str]] | None = None,
    defer_unobserved_source_expressions: bool = False,
) -> CatalogValidationResult:
    """Run all cross-reference and per-expression checks on ``catalog``.

    ``source_columns_by_id`` supplies optional physical, pre-transform columns when a
    caller has inspected the active source. Catalog-only validation remains conservative;
    sample-backed authoring can additionally evolve the observed schema through the
    configured transform order, including ``rename_capitalize``. Runtime ingestion may
    set ``defer_unobserved_source_expressions`` because the reader and transform executor
    validate those physical references against each real chunk.
    """
    issues: list[CatalogIssue] = []

    _validate_unique_ids(catalog, issues)

    source_by_id = {s.id: s for s in catalog.pipelines.sources}
    source_ids = {s.id for s in catalog.pipelines.sources}
    processor_by_id = {p.id: p for p in catalog.processors.processors}
    processor_ids = {p.id for p in catalog.processors.processors}
    metric_names = set(catalog.metrics.metrics.keys())
    metric_processor_kinds = {
        name: processor_by_id[metric.processor].kind
        for name, metric in catalog.metrics.metrics.items()
        if metric.processor in processor_by_id
    }
    report_fields_by_metric = {
        name: frozenset(report_field_options(catalog, name)) for name in catalog.metrics.metrics
    }
    report_axes_by_metric = {
        name: frozenset(report_axis_options(catalog, name)) for name in catalog.metrics.metrics
    }

    seed_columns_by_source: dict[str, set[str]] = {}
    for processor in catalog.processors.processors:
        seed_columns_by_source.setdefault(processor.source, set()).update(
            _processor_source_columns(processor)
        )
    observed_source_ids: set[str] = set()
    for source_id, columns in (source_columns_by_id or {}).items():
        if source_id not in source_ids:
            continue
        observed_source_ids.add(source_id)
        seed_columns_by_source.setdefault(source_id, set()).update(
            str(column) for column in columns if str(column).strip()
        )

    # Build per-source row schemas and validate source-level expressions.
    source_schemas: dict[str, dict[str, expr_ast.Dtype]] = {}
    for source in catalog.pipelines.sources:
        source_schemas[source.id] = _validate_source_expressions(
            source,
            issues,
            seed_columns=seed_columns_by_source.get(source.id, set()),
            validate_physical_expressions=(
                not defer_unobserved_source_expressions or source.id in observed_source_ids
            ),
        )

    # 1. processor.source must resolve to a Source.
    for processor in catalog.processors.processors:
        if processor.source not in source_ids:
            issues.append(
                CatalogIssue(
                    location=f"processors[{processor.id}].source",
                    message=f"unknown source {processor.source!r}",
                )
            )
        _validate_processor_config(
            processor,
            source_schemas.get(processor.source, {}),
            issues,
        )

    # 2. metric.processor must resolve to a Processor.
    for name, metric in catalog.metrics.metrics.items():
        if metric.processor not in processor_ids:
            issues.append(
                CatalogIssue(
                    location=f"metrics.{name}.processor",
                    message=f"unknown processor {metric.processor!r}",
                )
            )
        for dep in metric.depends_on:
            if dep not in metric_names:
                issues.append(
                    CatalogIssue(
                        location=f"metrics.{name}.depends_on",
                        message=f"unknown metric {dep!r}",
                    )
                )
        bound = processor_by_id.get(metric.processor)
        if bound is not None:
            _validate_metric_state_references(name, metric, bound, issues)
            _validate_metric_dimensions(name, metric, bound, issues)

    _validate_metric_dependencies(catalog.metrics.metrics, issues)

    # 3. tile.metric must resolve to a Metric.
    metric_kinds = {name: metric.kind for name, metric in catalog.metrics.metrics.items()}
    for dashboard in catalog.dashboards.dashboards:
        for page in dashboard.pages:
            for tile in page.tiles:
                if tile.metric not in metric_names:
                    issues.append(
                        CatalogIssue(
                            location=(
                                f"dashboards[{dashboard.id}]"
                                f".pages[{page.id}].tiles[{tile.id}].metric"
                            ),
                            message=f"unknown metric {tile.metric!r}",
                        )
                    )
                if (
                    isinstance(tile, model.HistogramTile)
                    and tile.quantile_lines
                    and not histogram_digest_state(catalog, tile.metric, tile.property)
                ):
                    issues.append(
                        CatalogIssue(
                            location=f"dashboards[{dashboard.id}].pages[{page.id}].tiles[{tile.id}].quantile_lines",
                            message="Percentile lines require a t-digest for the selected histogram property.",
                        )
                    )
                _validate_tile_config(
                    dashboard.id,
                    page.id,
                    tile,
                    issues,
                    metric_kinds=metric_kinds,
                    metric_processor_kinds=metric_processor_kinds,
                    report_fields=report_fields_by_metric.get(tile.metric),
                    report_axes=report_axes_by_metric.get(tile.metric),
                    metrics=catalog.metrics.metrics,
                )
            _validate_page_filters(
                dashboard.id,
                page,
                catalog.metrics.metrics,
                processor_by_id,
                issues,
            )

    _validate_dashboard_theme(catalog.dashboards.theme, issues)

    # 4. Type-check every metric formula against its processor's state schema.
    for processor in catalog.processors.processors:
        if processor.filter is None:
            continue
        bound_source = source_by_id.get(processor.source)
        if bound_source is None:
            continue
        if defer_unobserved_source_expressions and bound_source.id not in observed_source_ids:
            continue
        schema = dict(source_schemas.get(bound_source.id, {}))
        for column in processor.group_by:
            schema.setdefault(column, "String")
        _validate_expr_collect(
            processor.filter,
            schema,
            issues,
            prefix=f"processors[{processor.id}].filter",
        )

    for name, metric in catalog.metrics.metrics.items():
        if isinstance(metric, model.FrequencyThresholdShareMetric) and metric.depends_on:
            issues.append(
                CatalogIssue(
                    location=f"metrics.{name}.depends_on",
                    message="frequency_threshold_share cannot depend on other metrics",
                )
            )
        for dependency in metric.depends_on:
            if isinstance(
                catalog.metrics.metrics.get(dependency), model.FrequencyThresholdShareMetric
            ):
                issues.append(
                    CatalogIssue(
                        location=f"metrics.{name}.depends_on",
                        message="frequency_threshold_share cannot be used as a metric dependency",
                    )
                )
        if not isinstance(metric, model.FormulaMetric):
            continue
        bound = processor_by_id.get(metric.processor)
        if bound is None:
            continue  # missing-source error already reported above
        schema = _state_schema(bound)
        # Allow dependency metrics to appear as columns in the formula —
        # the query layer evaluates them in dependency order.
        for dep in metric.depends_on:
            schema.setdefault(dep, "Float64")
        _validate_expr_collect(
            metric.expression,
            schema,
            issues,
            prefix=f"metrics.{name}.expression",
        )

    errors = any(i.severity == "error" for i in issues)
    return CatalogValidationResult(ok=not errors, issues=issues)


def _validate_unique_ids(
    catalog: model.Catalog,
    issues: list[CatalogIssue],
) -> None:
    _append_duplicate_ids(
        [source.id for source in catalog.pipelines.sources],
        "pipelines.sources",
        issues,
    )
    _append_duplicate_ids(
        [processor.id for processor in catalog.processors.processors],
        "processors.processors",
        issues,
    )
    _append_duplicate_ids(
        [dashboard.id for dashboard in catalog.dashboards.dashboards],
        "dashboards.dashboards",
        issues,
    )
    issues.extend(report_identity_warnings(catalog.dashboards))
    for dashboard in catalog.dashboards.dashboards:
        _append_duplicate_ids(
            [page.id for page in dashboard.pages],
            f"dashboards[{dashboard.id}].pages",
            issues,
        )
        for page in dashboard.pages:
            _append_duplicate_ids(
                [tile.id for tile in page.tiles],
                f"dashboards[{dashboard.id}].pages[{page.id}].tiles",
                issues,
            )


def tile_locations(dashboards: model.Dashboards) -> dict[str, set[tuple[str, str, str]]]:
    locations: dict[str, set[tuple[str, str, str]]] = {}
    for dashboard in dashboards.dashboards:
        for page in dashboard.pages:
            for tile in page.tiles:
                locations.setdefault(tile.id, set()).add((dashboard.id, page.id, tile.id))
    return locations


def _title_warnings(
    items: Iterable[model.Dashboard | model.DashboardPage], location: str
) -> list[CatalogIssue]:
    ids_by_title: dict[str, list[str]] = {}
    for item in items:
        ids_by_title.setdefault(item.title.strip().casefold(), []).append(item.id)
    return [
        CatalogIssue(location, f"Duplicate title {title!r} used by {', '.join(ids)}.", "warning")
        for title, ids in ids_by_title.items()
        if len(ids) > 1
    ]


def report_identity_warnings(dashboards: model.Dashboards) -> list[CatalogIssue]:
    issues = _title_warnings(dashboards.dashboards, "dashboards")
    for dashboard in dashboards.dashboards:
        issues.extend(_title_warnings(dashboard.pages, f"dashboards[{dashboard.id}].pages"))
    for tile_id, paths in tile_locations(dashboards).items():
        if len(paths) > 1:
            locations = ", ".join("/".join(path) for path in sorted(paths))
            issues.append(
                CatalogIssue(
                    "dashboards", f"Tile ID {tile_id!r} is shared by {locations}.", "warning"
                )
            )
    return issues


def new_tile_collision_errors(before: model.Dashboards, after: model.Dashboards) -> list[str]:
    errors = []
    existing = tile_locations(before)
    for tile_id, paths in tile_locations(after).items():
        if len(paths) > 1 and paths.difference(existing.get(tile_id, set())):
            locations = ", ".join("/".join(path) for path in sorted(paths))
            errors.append(f"Tile ID {tile_id!r} conflicts at {locations}. Choose a unique ID.")
    return errors


def _append_duplicate_ids(
    values: list[str],
    location: str,
    issues: list[CatalogIssue],
) -> None:
    seen: set[str] = set()
    reported: set[str] = set()
    for value in values:
        if value in seen and value not in reported:
            issues.append(
                CatalogIssue(
                    location=location,
                    message=f"duplicate id {value!r}",
                )
            )
            reported.add(value)
        seen.add(value)


def _validate_tile_config(  # noqa: PLR0915
    dashboard_id: str,
    page_id: str,
    tile: model.Tile,
    issues: list[CatalogIssue],
    *,
    metric_kinds: Mapping[str, str] | None = None,
    metric_processor_kinds: Mapping[str, str] | None = None,
    report_fields: frozenset[str] | None = None,
    report_axes: frozenset[str] | None = None,
    metrics: Mapping[str, model.Metric] | None = None,
) -> None:
    values = tile.model_dump(by_alias=True, exclude_none=True)
    location = f"dashboards[{dashboard_id}].pages[{page_id}].tiles[{tile.id}]"
    unknown_fields = sorted(set(values) - SUPPORTED_TILE_FIELDS)
    for field_name in unknown_fields:
        issues.append(
            CatalogIssue(
                location=f"{location}.{field_name}",
                message=f"unsupported tile field {field_name!r}",
            )
        )

    recipe = RECIPES.get(tile.chart)
    processor_kind = (metric_processor_kinds or {}).get(tile.metric)
    if (
        recipe is not None
        and processor_kind
        and processor_kind not in recipe.allowed_processor_kinds
    ):
        issues.append(
            CatalogIssue(
                location=f"{location}.chart",
                message=(
                    f"chart {tile.chart!r} is not compatible with processor kind {processor_kind!r}"
                ),
            )
        )

    metric_kind = (metric_kinds or {}).get(tile.metric)
    required_metric_kinds = {
        "calibration_curve": {"calibration_from_digests"},
        "roc_curve": {"curve_from_digests"},
        "precision_recall_curve": {"curve_from_digests"},
        "gain_curve": {"curve_from_digests"},
        "lift_curve": {"curve_from_digests"},
        "boxplot": {"distribution"},
    }
    allowed_metric_kinds = required_metric_kinds.get(tile.chart)
    if metric_kind and allowed_metric_kinds and metric_kind not in allowed_metric_kinds:
        issues.append(
            CatalogIssue(
                location=f"{location}.metric",
                message=(
                    f"chart {tile.chart!r} requires metric kind "
                    + " or ".join(repr(value) for value in sorted(allowed_metric_kinds))
                ),
            )
        )

    for alternatives in TILE_REQUIRED_ALTERNATIVES.get(tile.chart, ()):
        if any(_configured_tile_value(values.get(field)) for field in alternatives):
            continue
        choices = " or ".join(repr(field) for field in alternatives)
        issues.append(
            CatalogIssue(
                location=(
                    f"dashboards[{dashboard_id}].pages[{page_id}]"
                    f".tiles[{tile.id}].{alternatives[0]}"
                ),
                message=f"chart {tile.chart!r} requires {choices}",
            )
        )
    _validate_tile_field_shapes(values, location, issues)
    if tile.chart == "sankey":
        raw_path = values.get("path")
        if isinstance(raw_path, list) and len(raw_path) < 2:
            issues.append(
                CatalogIssue(
                    location=f"{location}.path",
                    message="sankey path must contain at least two ordered dimensions",
                )
            )
        flow_fields = raw_path if isinstance(raw_path, list) else []
        if report_axes is not None:
            for selected in flow_fields:
                if not isinstance(selected, str) or not selected or selected in report_axes:
                    continue
                issues.append(
                    CatalogIssue(
                        location=f"{location}.path",
                        message=(
                            "sankey path steps must reference configured time grains "
                            f"or processor dimensions, got {selected!r}"
                        ),
                    )
                )
    field_references = dict(values)
    if tile.chart == "combo":
        # Combo Y is metric-owned and Y2 is a metric reference, not a column
        # reference in the primary metric result.
        for field_name in ("y", "secondary_metric"):
            field_references.pop(field_name, None)
    _validate_tile_field_references(
        field_references,
        location,
        tile.metric,
        report_fields,
        issues,
    )
    if tile.chart in HEATMAP_CHARTS and report_axes is not None:
        for field_name in ("x", "y"):
            selected = values.get(field_name)
            if not isinstance(selected, str) or not selected or selected in report_axes:
                continue
            issues.append(
                CatalogIssue(
                    location=f"{location}.{field_name}",
                    message=(
                        f"heatmap {field_name} must reference a configured time grain "
                        f"or processor dimension, got {selected!r}"
                    ),
                )
            )
    if tile.placement == "kpi_strip" and tile.chart != "kpi_card":
        issues.append(
            CatalogIssue(
                location=f"{location}.placement",
                message="placement 'kpi_strip' requires chart 'kpi_card'",
            )
        )
    if tile.kpi is not None and tile.chart != "kpi_card":
        issues.append(
            CatalogIssue(
                location=f"{location}.kpi",
                message="kpi settings require chart 'kpi_card'",
            )
        )
    if tile.chart == "kpi_card" and _configured_tile_value(values.get("group_by")):
        issues.append(
            CatalogIssue(
                location=f"{location}.group_by",
                message="kpi_card must be scalar and cannot define group_by",
            )
        )
    if isinstance(tile, model.ComboTile):
        _validate_combo_metrics(tile, values, location, metrics or {}, issues)
    metric = (metrics or {}).get(tile.metric)
    if metric is not None:
        outputs = set(metric_output_columns(tile.metric, metric))
        for field_name in ("metric_output", "lower_output", "upper_output"):
            selected_output = values.get(field_name)
            if selected_output is None:
                continue
            if str(selected_output) not in outputs:
                issues.append(
                    CatalogIssue(
                        location=f"{location}.{field_name}",
                        message=(
                            f"selected metric output {selected_output!r} does not exist; "
                            f"expected one of {sorted(outputs)!r}"
                        ),
                    )
                )
    if tile.scale_mode != "absolute" and tile.chart not in {"line", "stacked_area"}:
        issues.append(
            CatalogIssue(
                location=f"{location}.scale_mode",
                message="index_100 and percent_change scale modes require a time-series chart",
            )
        )


def _validate_combo_metrics(
    tile: model.ComboTile,
    values: Mapping[str, Any],
    location: str,
    metrics: Mapping[str, model.Metric],
    issues: list[CatalogIssue],
) -> None:
    primary = metrics.get(tile.metric)
    secondary_name = str(tile.secondary_metric or "")
    secondary = metrics.get(secondary_name)
    if not secondary_name:
        return
    if secondary is None:
        issues.append(
            CatalogIssue(
                location=f"{location}.secondary_metric",
                message=f"unknown secondary metric {secondary_name!r}",
            )
        )
        return
    if secondary_name == tile.metric:
        issues.append(
            CatalogIssue(
                location=f"{location}.secondary_metric",
                message="combo secondary_metric must reference a different metric",
            )
        )
    if primary is None:
        return
    if secondary.kind != primary.kind:
        issues.append(
            CatalogIssue(
                location=f"{location}.secondary_metric",
                message=(
                    f"combo secondary metric kind {secondary.kind!r} must match primary "
                    f"metric kind {primary.kind!r}"
                ),
            )
        )
    if secondary.processor != primary.processor:
        issues.append(
            CatalogIssue(
                location=f"{location}.secondary_metric",
                message="combo secondary metric must use the same backing processor",
            )
        )
    if metric_output_columns(tile.metric, primary) != [tile.metric]:
        issues.append(
            CatalogIssue(
                location=f"{location}.metric",
                message="combo primary metric must expose one scalar output",
            )
        )
    if metric_output_columns(secondary_name, secondary) != [secondary_name]:
        issues.append(
            CatalogIssue(
                location=f"{location}.secondary_metric",
                message="combo secondary metric must expose one scalar output",
            )
        )


def _validate_tile_field_shapes(
    values: Mapping[str, Any],
    location: str,
    issues: list[CatalogIssue],
) -> None:
    """Validate permissive chart extras before they reach the query/render paths."""

    for field_name in ("path", "columns", "group_by", "stages"):
        value = values.get(field_name)
        if value is None:
            continue
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() for item in value
        ):
            issues.append(
                CatalogIssue(
                    location=f"{location}.{field_name}",
                    message=f"{field_name} must be a list of non-empty strings",
                )
            )
    for field_name in ("filters", "labels", "theme", "references"):
        value = values.get(field_name)
        if value is not None and not isinstance(value, Mapping):
            issues.append(
                CatalogIssue(
                    location=f"{location}.{field_name}",
                    message=f"{field_name} must be a mapping",
                )
            )
    for field_name in ("showlegend", "log_x", "log_y", "show_trend_delta"):
        value = values.get(field_name)
        if value is not None and not isinstance(value, bool):
            issues.append(
                CatalogIssue(
                    location=f"{location}.{field_name}",
                    message=f"{field_name} must be a boolean",
                )
            )
    conditional_formatting = values.get("conditional_formatting")
    if conditional_formatting is not None and not isinstance(conditional_formatting, list):
        issues.append(
            CatalogIssue(
                location=f"{location}.conditional_formatting",
                message="conditional_formatting must be a list",
            )
        )


_TILE_COLUMN_FIELDS = (
    "animation_frame",
    "animation_group",
    "color",
    "columns",
    "facet_col",
    "facet_row",
    "group_by",
    "lat",
    "locations",
    "lower_output",
    "lon",
    "metric_output",
    "names",
    "path",
    "property",
    "size",
    "sort_by",
    "theta",
    "upper_output",
    "x",
    "y",
)


def _validate_tile_field_references(
    values: Mapping[str, Any],
    location: str,
    metric_name: str,
    report_fields: frozenset[str] | None,
    issues: list[CatalogIssue],
) -> None:
    """Reject field mappings that the selected metric cannot expose."""

    if report_fields is None:
        return
    for field_name in _TILE_COLUMN_FIELDS:
        raw = values.get(field_name)
        configured = raw if isinstance(raw, list) else [raw]
        for selected_field in configured:
            if (
                not isinstance(selected_field, str)
                or not selected_field
                or selected_field in report_fields
            ):
                continue
            issues.append(
                CatalogIssue(
                    location=f"{location}.{field_name}",
                    message=(f"field {selected_field!r} is not exposed by metric {metric_name!r}"),
                )
            )
    filters = values.get("filters")
    if isinstance(filters, Mapping):
        for selected_field in filters:
            if (
                isinstance(selected_field, str)
                and selected_field
                and selected_field not in report_fields
            ):
                issues.append(
                    CatalogIssue(
                        location=f"{location}.filters.{selected_field}",
                        message=(
                            f"field {selected_field!r} is not exposed by metric {metric_name!r}"
                        ),
                    )
                )


def _validate_page_filters(
    dashboard_id: str,
    page: model.DashboardPage,
    metrics: Mapping[str, model.Metric],
    processors: Mapping[str, model.Processor],
    issues: list[CatalogIssue],
) -> None:
    """Ensure authored page filters are backed by persisted aggregate dimensions."""

    seen: set[str] = set()
    for index, filter_spec in enumerate(page.filters):
        location = f"dashboards[{dashboard_id}].pages[{page.id}].filters[{index}]"
        field = filter_spec.field.strip()
        if not field:
            issues.append(CatalogIssue(location=f"{location}.field", message="field is required"))
            continue
        if field in seen:
            issues.append(
                CatalogIssue(
                    location=f"{location}.field",
                    message=f"duplicate page filter field {filter_spec.field!r}",
                )
            )
            continue
        seen.add(field)

        supported: list[str] = []
        for tile in page.tiles:
            metric = metrics.get(tile.metric)
            processor = processors.get(metric.processor) if metric is not None else None
            if processor is not None and _dimension_matches(filter_spec.field, processor.group_by):
                supported.append(tile.id)

        if not supported:
            issues.append(
                CatalogIssue(
                    location=f"{location}.field",
                    message=(
                        f"filter field {filter_spec.field!r} is not persisted by any tile processor"
                    ),
                )
            )
        elif filter_spec.scope == "all_tiles" and len(supported) != len(page.tiles):
            unsupported = [tile.id for tile in page.tiles if tile.id not in supported]
            issues.append(
                CatalogIssue(
                    location=f"{location}.scope",
                    message=(
                        f"all_tiles filter {filter_spec.field!r} is unsupported by tiles: "
                        f"{', '.join(unsupported)}"
                    ),
                )
            )


def _validate_dashboard_theme(theme: Mapping[str, Any], issues: list[CatalogIssue]) -> None:
    for key in ("category_colors", "category_colors_light", "category_colors_dark"):
        raw = theme.get(key)
        if raw is not None:
            _validate_category_colors(key, raw, issues)


def _validate_category_colors(
    key: str,
    raw: object,
    issues: list[CatalogIssue],
) -> None:
    if not isinstance(raw, Mapping):
        issues.append(
            CatalogIssue(
                location=f"dashboards.theme.{key}",
                message=f"{key} must map dimension names to category/color mappings",
            )
        )
        return
    for dimension, category_map in raw.items():
        if not isinstance(category_map, Mapping) or not category_map:
            issues.append(
                CatalogIssue(
                    location=f"dashboards.theme.{key}.{dimension}",
                    message="category color entry must be a non-empty mapping",
                )
            )
            continue
        for category, color in category_map.items():
            if not isinstance(color, str) or not color.strip():
                issues.append(
                    CatalogIssue(
                        location=f"dashboards.theme.{key}.{dimension}.{category}",
                        message="category color must be a non-empty color string",
                    )
                )


def _dimension_matches(field: str, columns: list[str]) -> bool:
    return field in columns


def _configured_tile_value(value: object) -> bool:
    return value not in (None, "", "---", [], ())


def _validate_metric_dependencies(
    metrics: Mapping[str, model.Metric],
    issues: list[CatalogIssue],
) -> None:
    """Reject dependency cycles and dependencies bound to another processor."""

    for name, metric in metrics.items():
        for dependency in metric.depends_on:
            bound = metrics.get(dependency)
            if bound is not None and bound.processor != metric.processor:
                issues.append(
                    CatalogIssue(
                        location=f"metrics.{name}.depends_on",
                        message=(
                            f"metric dependency {dependency!r} uses processor "
                            f"{bound.processor!r}; "
                            f"expected {metric.processor!r}"
                        ),
                    )
                )

    visiting: list[str] = []
    visited: set[str] = set()
    reported_cycles: set[tuple[str, ...]] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            start = visiting.index(name)
            cycle = (*visiting[start:], name)
            if cycle not in reported_cycles:
                issues.append(
                    CatalogIssue(
                        location=f"metrics.{name}.depends_on",
                        message=f"metric dependency cycle: {' -> '.join(cycle)}",
                    )
                )
                reported_cycles.add(cycle)
            return
        visiting.append(name)
        metric = metrics.get(name)
        if metric is not None:
            for dependency in metric.depends_on:
                if dependency in metrics:
                    visit(dependency)
        visiting.pop()
        visited.add(name)

    for name in metrics:
        visit(name)


def _validate_metric_dimensions(
    metric_name: str,
    metric: model.Metric,
    processor: model.Processor,
    issues: list[CatalogIssue],
) -> None:
    if not isinstance(
        metric,
        model.VariantCompareMetric | model.ContingencyTestMetric | model.ProportionTestMetric,
    ):
        return
    dimensions = set(processor.group_by)
    if metric.variant_column not in dimensions:
        issues.append(
            CatalogIssue(
                location=f"metrics.{metric_name}.variant_column",
                message=(
                    f"variant column {metric.variant_column!r} is not persisted by processor "
                    f"{processor.id!r}; add it to processor group_by"
                ),
            )
        )


def _validate_source_expressions(
    source: model.Source,
    issues: list[CatalogIssue],
    *,
    seed_columns: set[str],
    validate_physical_expressions: bool,
) -> dict[str, expr_ast.Dtype]:
    """Validate transform expressions while evolving a best-effort row schema.

    Catalog-only authoring and CLI validation infer a conservative source schema
    from declarations. Runtime ingestion can defer expression checks when no
    physical schema was observed because the transform executor evaluates them
    against each real chunk. Derived outputs remain in the evolving schema for
    downstream processor validation.
    """
    schema = _initial_source_schema(source)
    for column in seed_columns:
        schema.setdefault(column, "String")
    _seed_transform_columns(source, schema)

    for index, transform in enumerate(source.transforms):
        prefix = f"sources[{source.id}].transforms[{index}]"
        if isinstance(transform, model.RenameCapitalize):
            schema = _capitalize_schema(schema)
        elif isinstance(transform, model.ParseDatetime):
            for column in transform.columns:
                schema[column] = "Datetime"
        elif isinstance(transform, model.DeriveCalendar):
            schema.setdefault(transform.from_, "Datetime")
            for output in transform.outputs:
                schema[output] = _calendar_output_dtype(output)
        elif isinstance(transform, model.DeriveActionId):
            for part in transform.parts:
                schema.setdefault(part, "String")
            schema.setdefault("ActionID", "String")
        elif isinstance(transform, model.DeriveColumn):
            if validate_physical_expressions:
                dtype = _validate_expr_collect(
                    transform.expression,
                    schema,
                    issues,
                    prefix=f"{prefix}.expression",
                )
                if dtype is not None:
                    schema[transform.output] = dtype
            else:
                schema.setdefault(transform.output, "String")
        elif isinstance(transform, model.FilterTransform) and validate_physical_expressions:
            _validate_expr_collect(
                transform.expression,
                schema,
                issues,
                prefix=f"{prefix}.expression",
            )
        elif isinstance(transform, model.Defaults):
            for column, value in transform.values.items():
                schema[column] = _infer_literal_dtype(value)
        elif isinstance(transform, model.Cast):
            schema.update(transform.columns)
        elif isinstance(transform, model.DropColumns):
            for column in transform.columns:
                schema.pop(column, None)
        elif isinstance(transform, model.Coalesce):
            for column in transform.columns:
                schema.setdefault(column, "String")
            schema[transform.output] = "String"
        elif isinstance(transform, model.Dedup):
            for key in transform.keys:
                schema.setdefault(key, "String")

    return schema


def _processor_source_columns(processor: model.Processor) -> set[str]:
    """Return source fields declared outside expressions on one processor."""

    derived_group_columns: set[str] = set()
    if isinstance(processor, model.FrequencyResponseProcessor):
        derived_group_columns = set(processor.derived_columns)
    columns = {
        str(column)
        for column in processor.group_by
        if str(column).strip() and str(column) not in derived_group_columns
    }
    if processor.time.column:
        columns.add(processor.time.column)
    if isinstance(processor, model.FrequencyResponseProcessor):
        columns.update(processor.columns.model_dump(exclude_none=True).values())
        columns.add(processor.outcome.column)
        columns.update(processor.scope_by)
    if isinstance(processor, model.BinaryOutcomeProcessor | model.ScoreDistributionProcessor):
        columns.add(processor.outcome.column)
        columns.update(processor.dedup_keys)
    if isinstance(processor, model.BinaryOutcomeProcessor) and processor.variant_column:
        columns.add(processor.variant_column)
    if isinstance(processor, model.NumericDistributionProcessor):
        columns.update(processor.properties)
    if isinstance(processor, model.ScoreDistributionProcessor):
        columns.update(item.column for item in processor.score_properties)
    if isinstance(processor, model.EntityLifecycleProcessor):
        columns.update(processor.keys.model_dump().values())
    if isinstance(processor, model.EntitySetProcessor):
        columns.add(processor.entity)
    if isinstance(processor, model.FunnelProcessor) and processor.entity:
        columns.add(processor.entity)
    if isinstance(processor, model.SnapshotProcessor):
        columns.add(processor.entity)
        if processor.as_of_property:
            columns.add(processor.as_of_property)
        columns.update(item.property for item in processor.milestones)
    for state in processor.states.values():
        source_column = state.model_dump().get("source_column")
        if not source_column:
            continue
        columns.add(source_column)
    return columns


def _capitalize_schema(schema: Mapping[str, expr_ast.Dtype]) -> dict[str, expr_ast.Dtype]:
    names = list(schema)
    renamed = capitalize_fields(names)
    return {new: schema[old] for old, new in zip(names, renamed, strict=False)}


def _initial_source_schema(source: model.Source) -> dict[str, expr_ast.Dtype]:
    schema: dict[str, expr_ast.Dtype] = {}
    if source.schema_.timestamp_column is not None:
        schema[source.schema_.timestamp_column] = "Datetime"
    for key in source.schema_.natural_key:
        schema.setdefault(key, "String")
    for column in source.schema_.drop_columns:
        schema.setdefault(column, "String")
    for column, value in source.defaults.items():
        schema[column] = _infer_literal_dtype(value)
    return schema


def _seed_transform_columns(
    source: model.Source,
    schema: dict[str, expr_ast.Dtype],
) -> None:
    """Seed schema with direct column references from non-expression transforms."""
    for transform in source.transforms:
        if isinstance(transform, model.ParseDatetime):
            for column in transform.columns:
                schema.setdefault(column, "Datetime")
        elif isinstance(transform, model.DeriveCalendar):
            schema.setdefault(transform.from_, "Datetime")
        elif isinstance(transform, model.DeriveActionId):
            for part in transform.parts:
                schema.setdefault(part, "String")
        elif isinstance(transform, model.Dedup):
            for key in transform.keys:
                schema.setdefault(key, "String")
        elif isinstance(transform, model.Cast):
            for column, dtype in transform.columns.items():
                schema.setdefault(column, dtype)
        elif isinstance(transform, model.Coalesce):
            for column in transform.columns:
                schema.setdefault(column, "String")


def _validate_expr_collect(
    expression: expr_ast.Expr,
    schema: Mapping[str, expr_ast.Dtype],
    issues: list[CatalogIssue],
    *,
    prefix: str,
) -> expr_ast.Dtype | None:
    """Validate one expression and append errors/warnings with ``prefix``."""
    try:
        result = validate_expr(expression, schema)
    except ValidationError as exc:
        for ev in exc.issues:
            issues.append(_to_catalog_issue(ev, prefix=prefix))
        return None

    for warning in result.warnings:
        issues.append(_to_catalog_issue(warning, prefix=prefix))
    return result.dtype


def _infer_literal_dtype(value: Any) -> expr_ast.Dtype:
    if isinstance(value, bool):
        return "Boolean"
    if isinstance(value, int):
        return "Int64"
    if isinstance(value, float):
        return "Float64"
    return "String"


def _calendar_output_dtype(output: str) -> expr_ast.Dtype:
    normalized = output.lower()
    if normalized == "day":
        return "Date"
    if normalized == "year":
        return "Int16"
    return "String"


def _state_schema(processor: model.Processor) -> dict[str, expr_ast.Dtype]:
    """Map a processor's state columns to public dtypes for the validator."""
    return {
        name: _STATE_TYPE_DTYPE[spec.type]
        for name, spec in model.effective_processor_states(processor).items()
    }


def _validate_metric_state_references(  # noqa: PLR0911
    metric_name: str,
    metric: model.Metric,
    processor: model.Processor,
    issues: list[CatalogIssue],
) -> None:
    if isinstance(metric, model.FrequencyThresholdShareMetric):
        if not isinstance(processor, model.FrequencyResponseProcessor):
            issues.append(
                CatalogIssue(
                    location=f"metrics.{metric_name}.processor",
                    message="frequency_threshold_share requires a frequency_response processor",
                )
            )
            return
        if metric.threshold >= processor.max_frequency:
            issues.append(
                CatalogIssue(
                    location=f"metrics.{metric_name}.threshold",
                    message=(
                        f"threshold must be below max_frequency={processor.max_frequency}; "
                        "the terminal bucket cannot distinguish later impressions"
                    ),
                )
            )
        if metric.frequency_column != processor.frequency_column:
            issues.append(
                CatalogIssue(
                    location=f"metrics.{metric_name}.frequency_column",
                    message=f"must match processor frequency_column {processor.frequency_column!r}",
                )
            )
        frequency_states = model.effective_processor_states(processor)
        for field_name, outcome in (("positive_state", "positive"), ("negative_state", "negative")):
            state_name = getattr(metric, field_name)
            state = frequency_states.get(state_name)
            if not isinstance(state, model.CountState) or state.outcome != outcome:
                issues.append(
                    CatalogIssue(
                        location=f"metrics.{metric_name}.{field_name}",
                        message=f"requires a configured {outcome} count state",
                    )
                )
        return
    if isinstance(metric, model.FunnelDropoffMetric):
        states = {
            name
            for name, state in processor.states.items()
            if isinstance(state, model.CountState) and state.stage
        }
        for field_name in ("from_state", "to_state"):
            state_name = getattr(metric, field_name)
            if state_name not in states:
                issues.append(
                    CatalogIssue(
                        location=f"metrics.{metric_name}.{field_name}",
                        message=(
                            f"unknown funnel stage-count state {state_name!r} "
                            f"on processor {processor.id!r}"
                        ),
                    )
                )
        return
    if isinstance(metric, model.ApproxDistinctCountMetric):
        _require_state_type(
            metric_name,
            processor,
            field_name="state",
            state_name=metric.state,
            allowed_types={"cpc", "hll", "theta"},
            issues=issues,
        )
        return
    if isinstance(metric, model.TopKItemsMetric):
        _require_state_type(
            metric_name,
            processor,
            field_name="state",
            state_name=metric.state,
            allowed_types={"topk"},
            issues=issues,
        )
        return
    if isinstance(metric, model.DistributionMetric | model.QuantileMetric):
        _require_state_type(
            metric_name,
            processor,
            field_name="state",
            state_name=metric.state,
            allowed_types={"tdigest", "kll"},
            issues=issues,
        )
        return
    if isinstance(metric, model.SetOpMetric):
        _validate_set_op_metric(metric_name, metric, processor, issues)
        return
    if isinstance(metric, model.LifecycleSummaryMetric):
        for field_name, allowed_types in (
            ("holdings_state", {"count"}),
            ("monetary_state", {"value_sum"}),
            ("first_purchase_state", {"min"}),
            ("last_purchase_state", {"max"}),
        ):
            _require_state_type(
                metric_name,
                processor,
                field_name=field_name,
                state_name=getattr(metric, field_name),
                allowed_types=allowed_types,
                issues=issues,
            )
        if isinstance(processor, model.EntityLifecycleProcessor):
            if metric.entity_column != processor.keys.customer_id:
                issues.append(
                    CatalogIssue(
                        location=f"metrics.{metric_name}.entity_column",
                        message=(
                            f"must match entity lifecycle customer key "
                            f"{processor.keys.customer_id!r}"
                        ),
                    )
                )
            expected = (
                (
                    "holdings_state",
                    processor.keys.order_id,
                    lambda state: isinstance(state, model.CountState) and state.distinct,
                    "a distinct count",
                ),
                (
                    "monetary_state",
                    processor.keys.monetary,
                    lambda state: isinstance(state, model.ValueSumState),
                    "a value sum",
                ),
                (
                    "first_purchase_state",
                    processor.keys.purchase_date,
                    lambda state: isinstance(state, model.MinState),
                    "a minimum",
                ),
                (
                    "last_purchase_state",
                    processor.keys.purchase_date,
                    lambda state: isinstance(state, model.MaxState),
                    "a maximum",
                ),
            )
            for field_name, source_column, predicate, label in expected:
                state_name = getattr(metric, field_name)
                state = processor.states.get(state_name)
                if state is not None and (
                    not predicate(state) or getattr(state, "source_column", None) != source_column
                ):
                    issues.append(
                        CatalogIssue(
                            location=f"metrics.{metric_name}.{field_name}",
                            message=(
                                f"must reference {label} state sourced from {source_column!r}"
                            ),
                        )
                    )
        return
    if not isinstance(metric, model.CurveFromDigestsMetric | model.CalibrationFromDigestsMetric):
        return
    for field_name in ("positive_state", "negative_state"):
        _require_state_type(
            metric_name,
            processor,
            field_name=field_name,
            state_name=getattr(metric, field_name),
            allowed_types={"tdigest"},
            issues=issues,
        )


def _validate_set_op_metric(
    metric_name: str,
    metric: model.SetOpMetric,
    processor: model.Processor,
    issues: list[CatalogIssue],
) -> None:
    states = [operand.state for operand in metric.operands]
    if metric.operation == "minus" and len(states) != 2:
        issues.append(
            CatalogIssue(
                location=f"metrics.{metric_name}",
                message="set_op minus requires exactly two operands",
            )
        )
    for index, state in enumerate(states):
        _require_state_type(
            metric_name,
            processor,
            field_name=f"operands[{index}].state",
            state_name=state,
            allowed_types={"theta"},
            issues=issues,
        )
    for index, operand in enumerate(metric.operands):
        _validate_set_time_window(metric_name, index, operand.time_window, issues)


def _validate_set_time_window(
    metric_name: str,
    operand_index: int,
    window: model.SetOpTimeWindow | None,
    issues: list[CatalogIssue],
) -> None:
    if window is None:
        return
    location = f"metrics.{metric_name}.operands[{operand_index}].time_window"
    if window.last is not None and _is_duration(window.last, positive=True):
        return
    between = window.between
    if between is not None and all(_is_duration(value, positive=False) for value in between):
        return
    issues.append(
        CatalogIssue(
            location=location,
            message=(
                "time_window must be {'last': '<positive Nd/Nw>'} or "
                "{'between': ['<offset>', '<offset>']}"
            ),
        )
    )


def _is_duration(value: object, *, positive: bool) -> bool:
    match = re.fullmatch(r"([+-]?)(\d+)([dDwW])", str(value).strip())
    if match is None:
        return False
    sign, amount, _ = match.groups()
    return not positive or (sign != "-" and int(amount) > 0)


def _require_state_type(
    metric_name: str,
    processor: model.Processor,
    *,
    field_name: str,
    state_name: str,
    allowed_types: set[str],
    issues: list[CatalogIssue],
) -> None:
    states = model.effective_processor_states(processor)
    state = states.get(state_name)
    location = f"metrics.{metric_name}.{field_name}"
    if state is None:
        issues.append(
            CatalogIssue(
                location=location,
                message=f"unknown state {state_name!r} on processor {processor.id!r}",
            )
        )
        return
    if state.type not in allowed_types:
        expected = ", ".join(repr(kind) for kind in sorted(allowed_types))
        issues.append(
            CatalogIssue(
                location=location,
                message=f"state {state_name!r} must have type {expected}, got {state.type!r}",
            )
        )


def _validate_processor_config(
    processor: model.Processor,
    source_schema: Mapping[str, expr_ast.Dtype],
    issues: list[CatalogIssue],
) -> None:
    state_names = set(processor.states)
    for state_name, state in processor.states.items():
        location = f"processors[{processor.id}].states[{state_name}]"
        if isinstance(state, model.PooledMeanState) and state.weight not in state_names:
            issues.append(
                CatalogIssue(
                    location=f"{location}.weight",
                    message=f"weight state {state.weight!r} does not exist",
                )
            )
        if isinstance(state, model.PooledVarianceState):
            for field_name, referenced in (("mean", state.mean), ("weight", state.weight)):
                if referenced not in state_names:
                    issues.append(
                        CatalogIssue(
                            location=f"{location}.{field_name}",
                            message=f"{field_name} state {referenced!r} does not exist",
                        )
                    )
        if (
            isinstance(state, model.CountState)
            and state.outcome is not None
            and not isinstance(
                processor,
                model.BinaryOutcomeProcessor
                | model.ScoreDistributionProcessor
                | model.FrequencyResponseProcessor,
            )
        ):
            issues.append(
                CatalogIssue(
                    location=f"{location}.outcome",
                    message="outcome count selectors require an outcome processor",
                )
            )
        stage = getattr(state, "stage", None)
        if stage is not None and not isinstance(processor, model.FunnelProcessor):
            issues.append(
                CatalogIssue(
                    location=f"{location}.stage",
                    message="stage selectors require a funnel processor",
                )
            )

    variant_column = (
        processor.variant_column if isinstance(processor, model.BinaryOutcomeProcessor) else None
    )
    if variant_column and variant_column not in processor.group_by:
        issues.append(
            CatalogIssue(
                location=f"processors[{processor.id}].variant_column",
                message=(
                    f"variant column {variant_column!r} must also be present in group_by "
                    "because catalog v2 persists no implicit dimensions"
                ),
            )
        )

    if isinstance(processor, model.EntityLifecycleProcessor):
        purchase_date = processor.keys.purchase_date
        has_latest_purchase = any(
            isinstance(state, model.MaxState) and state.source_column == purchase_date
            for state in processor.states.values()
        )
        if not has_latest_purchase:
            issues.append(
                CatalogIssue(
                    location=f"processors[{processor.id}].states",
                    message=(
                        "entity_lifecycle requires a max state sourced from purchase date "
                        f"{purchase_date!r}"
                    ),
                )
            )

    if not isinstance(processor, model.FunnelProcessor):
        return
    configured_stages = {stage.name for stage in processor.stages}
    for state_name, state in processor.states.items():
        stage = getattr(state, "stage", None)
        if stage is not None and stage not in configured_stages:
            issues.append(
                CatalogIssue(
                    location=f"processors[{processor.id}].states[{state_name}].stage",
                    message=f"unknown funnel stage {stage!r}",
                )
            )
    for index, stage_spec in enumerate(processor.stages):
        location = f"processors[{processor.id}].stages[{index}]"
        when = stage_spec.when
        dtype = _validate_expr_collect(
            when,
            source_schema,
            issues,
            prefix=f"{location}.when",
        )
        if dtype is not None and dtype != "Boolean":
            issues.append(
                CatalogIssue(
                    location=f"{location}.when",
                    message=f"funnel stage condition must be Boolean, got {dtype}",
                )
            )


def _to_catalog_issue(ev: Issue, prefix: str) -> CatalogIssue:
    location = f"{prefix}.{ev.path}" if ev.path and ev.path != "<root>" else prefix
    return CatalogIssue(
        location=location,
        message=ev.message,
        severity=ev.severity,
    )


__all__ = ["CatalogIssue", "CatalogValidationResult", "validate_catalog"]
