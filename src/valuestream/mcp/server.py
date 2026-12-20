"""Value Stream aggregate tools with optional sample-backed catalog authoring."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
from collections.abc import Callable
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from typing import Annotated, Any, Literal, cast

import duckdb
import polars as pl
from pydantic import Field
from pydantic_core import to_jsonable_python

from valuestream.ai.chat import (
    catalog_chat_manifest,
    chart_intent_from_parameters,
    chart_spec_warnings,
    chart_tile_from_intent,
    deterministic_chat_starters,
    dimension_values,
    execute_chat_intent,
)
from valuestream.ai.sql_tool import list_sql_tables, run_sql_query
from valuestream.charts.recipes import chart_field_controls
from valuestream.config import model
from valuestream.config.watch import CatalogCache
from valuestream.mcp.contracts import (
    ChartPayload,
    KpiPayload,
    MetricListPayload,
    MetricPayload,
    MetricQuerySpec,
    TilePayload,
)
from valuestream.mcp.csv_export import export_csv, export_directory, read_export
from valuestream.mcp.discovery import FieldRole, discover_metric_fields
from valuestream.mcp.skill_files import ANALYTICS_SKILL, AUTHORING_SKILL
from valuestream.processors.grain_levels import TIME_COLUMN_CANDIDATES
from valuestream.query import (
    AggregateNotReadyError,
    metric_is_additive,
    metric_supports_total,
    query_metric_result,
    with_share_of_total,
)
from valuestream.reporting.kpi import kpi_bundle
from valuestream.reporting.manifest import dashboard_manifest, resolve_tile
from valuestream.reporting.render import (
    RENDER_MODES,
    RENDER_RETENTION_SECONDS,
    figure_for_tile,
    figure_html,
    figure_png,
    figure_spec,
    png_available,
    write_render,
)
from valuestream.reporting.status import workspace_status
from valuestream.reporting.tiles import (
    available_filter_columns_for_tile,
    grain_for_tile,
    query_tile,
    tile_to_dict,
)
from valuestream.ui.freshness import freshness_label, metric_freshness
from valuestream.utils.logger import get_logger

logger = get_logger(__name__)

_MISSING_SDK_HINT = (
    "The MCP server requires the optional `ai` dependencies. "
    "Install them with `uv sync --extra ai` or `uv sync --all-extras`."
)

_BACKFILL_REMEDIATION = (
    "Run ingestion for this workspace (`valuestream run <workspace>`), or backfill/reprocess "
    "the affected source if the catalog changed since the last run."
)


def _server_class() -> Any:
    """Return the MCP server class for the installed SDK.

    The Python MCP SDK renamed ``FastMCP`` to ``MCPServer`` in 2.0; both keep
    the ``name`` constructor, the ``@tool()`` decorator, and ``run()``, so the
    server body below is version-neutral. Import 2.x first, fall back to 1.x,
    and only claim the extra is missing when the SDK itself is absent.
    """

    try:
        return import_module("mcp.server.mcpserver").MCPServer
    except ImportError:
        pass
    try:
        return import_module("mcp.server.fastmcp").FastMCP
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        try:
            import_module("mcp")
        except ImportError:
            raise RuntimeError(_MISSING_SDK_HINT) from exc
        raise RuntimeError(
            f"The installed `mcp` SDK exposes neither MCPServer nor FastMCP: {exc}"
        ) from exc


QUERY_INSTRUCTIONS = (
    "Report only figures that a Value Stream tool returned for exactly the question asked. "
    "Metrics are derived on the server from aggregate states, and rates, distinct counts, "
    "quantiles and model-quality values cannot be combined from returned rows. For a total, "
    "a coarser breakdown or another period, call metric_query again with different group_by, "
    "grain, start/end or compare arguments in place of summing, averaging or dividing rows. "
    "metric_query with include_total=true returns a breakdown and its total together, and "
    "share_of_total=true adds shares for metrics that metric_list marks additive. "
    "For large tables use format=csv and deliver the exported artifact. For a follow-up chart "
    "reuse the returned query_spec. Use provenance for workspace identity. "
    "Use order_by, top_n, top_n_within and having for ranking and thresholds. For a question "
    "about a report, card or chart, call dashboard_list, then kpi_query or tile_query. "
    "Aggregate files in the workspace are storage, not an interface. "
    "The valuestream-analytics skill at skill://valuestream-analytics/SKILL.md has the full "
    "workflow."
)

_ROLLUP_NOTE = (
    "Each row is the final value for its group. Rates, distinct counts, quantiles and "
    "model-quality values are not additive, so do not sum, average or divide these rows. "
)
_NON_ADDITIVE_ROLLUP = (
    "Each row is the final value for its group. {metric} is not additive, so do not sum, "
    "average or divide these rows. For the overall value call metric_query with "
    "include_total=true, or with fewer group_by columns for a coarser breakdown; for period "
    'change use compare="prior_period" on a daily or monthly trend.'
)
_ADDITIVE_ROLLUP = (
    "{metric} is an additive count or sum, so its rows add up across these groups. "
    "Let the server do it: metric_query with include_total=true returns the total, and "
    "share_of_total=true adds each row's share."
)
_TILE_ROLLUP = _ROLLUP_NOTE + (
    "For a total or another breakdown of this tile's metric call metric_query with the "
    "group_by you need and the applied_filters shown here."
)

_SQL_TOOLS = frozenset({"sql_query", "sql_schema"})

_SQL_REMEDIATION = "Call sql_schema for the exact table names and the governed-SQL rules."
_METRIC_REMEDIATION = "Call metric_list to check the metric name, dimensions, and grains."
_AUTHORING_TOOLS = frozenset(
    {
        "catalog_authoring_help",
        "catalog_draft_apply_operations",
        "catalog_draft_apply_template",
        "sample_profile",
        "catalog_draft_create",
        "catalog_draft_open",
        "catalog_draft_update",
        "catalog_draft_validate",
        "catalog_draft_preview",
        "catalog_draft_apply",
        "catalog_draft_discard",
    }
)


def _image_class() -> Any:
    """Return the SDK's image-content helper, whichever major is installed."""

    try:
        return import_module("mcp.server.mcpserver").Image
    except ImportError:  # pragma: no cover - depends on the installed SDK major
        return import_module("mcp.server.fastmcp").Image


def _error_payload(tool: str, exc: Exception) -> dict[str, Any]:
    """Describe a governed-layer failure in terms the calling model can act on.

    The governed SQL layer rejects statements with a plain ValueError, so the
    remediation follows the tool that failed rather than the exception type.
    """

    kind = "invalid_request"
    remediation = _SQL_REMEDIATION if tool in _SQL_TOOLS else _METRIC_REMEDIATION
    if isinstance(exc, AggregateNotReadyError):
        kind = "aggregate_not_ready"
        remediation = _BACKFILL_REMEDIATION
    elif isinstance(exc, FileNotFoundError):
        kind = "aggregate_missing"
        remediation = _BACKFILL_REMEDIATION
    elif isinstance(exc, TimeoutError):
        kind = "timeout"
        remediation = (
            "Narrow the query with filters, a date range, or a coarser grain."
            if tool not in _SQL_TOOLS
            else "Narrow the SELECT, or add a WHERE clause; long queries are interrupted."
        )
    elif isinstance(exc, RuntimeError):
        kind = "dependency_missing"
        remediation = str(exc)
    elif isinstance(exc, duckdb.Error) or tool in _SQL_TOOLS:
        kind = "sql_rejected"
    if tool in _AUTHORING_TOOLS:
        from valuestream.ai.catalog_review import OpenSourceError  # noqa: PLC0415
        from valuestream.mcp.authoring_help import help_call  # noqa: PLC0415

        if isinstance(exc, OpenSourceError):
            return {
                "error": {
                    "kind": exc.kind,
                    "type": type(exc).__name__,
                    "message": str(exc),
                    "remediation": "For an existing source, follow next_call with the fields needed for your edit.",
                    "next_call": exc.next_call,
                    "help_call": {
                        "tool": "catalog_authoring_help",
                        "arguments": {"topic": "workflow"},
                    },
                }
            }
        error = {
            "kind": "authoring_rejected",
            "type": type(exc).__name__,
            "message": str(exc),
            "remediation": "Consult help_call for the catalog contract, correct the inputs and retry. Recreate expired drafts.",
        }
        reference = help_call(
            exc,
            fallback="operation" if tool == "catalog_draft_apply_operations" else "workflow",
        )
        return {"error": {**error, "help_call": reference}}
    return {
        "error": {
            "kind": kind,
            "type": type(exc).__name__,
            "message": str(exc),
            "remediation": remediation,
        }
    }


# Registered return annotations describe success schemas; the SDK also accepts
# explicit error results, which bypass success-schema validation. Cast at that boundary.
def _guarded(tool: str, call: Callable[[], Any]) -> Any:
    """Preserve actionable details and mark failures as MCP execution errors."""

    try:
        return call()
    except (
        ValueError,
        OSError,
        TimeoutError,
        RuntimeError,
        duckdb.Error,
        pl.exceptions.PolarsError,
    ) as exc:
        if tool in _AUTHORING_TOOLS:
            logger.warning("MCP %s failed: %s", tool, type(exc).__name__)
        else:
            logger.warning("MCP %s failed: %s: %s", tool, type(exc).__name__, exc)
        return _mcp_result(_error_payload(tool, exc), is_error=True)


def _mcp_result(payload: dict[str, Any], *, is_error: bool = False, image: Any = None) -> Any:
    """Build a protocol result lazily so importing the CLI needs no MCP extra."""

    types = import_module("mcp.types")
    data = to_jsonable_python(payload)
    content = [types.TextContent(type="text", text=json.dumps(data))]
    if image is not None:
        content.append(image.to_image_content())
    return types.CallToolResult(content=content, structuredContent=data, isError=is_error)


def create_server(  # noqa: PLR0915 - one function body per registered tool
    workspace_path: str | Path,
    *,
    enable_sql: bool = False,
    enable_authoring: bool = False,
    render_dir: str | Path | None = None,
) -> Any:
    """Build the shared MCP tool/resource/prompt surface for one workspace.

    ``render_dir`` is where interactive chart HTML is written. It defaults to a
    ``valuestream-renders`` folder under the system temp directory; the server
    writes configuration only when ``enable_authoring`` is explicitly enabled.
    """

    server_cls = _server_class()

    workspace = Path(workspace_path).resolve()
    renders = (
        Path(render_dir) if render_dir else Path(tempfile.gettempdir()) / "valuestream-renders"
    )
    catalog_cache = CatalogCache(workspace)
    if not enable_authoring or any((workspace / "catalog").glob("*.yaml")):
        catalog_cache.get()  # fail fast for partial/invalid catalogs
    instructions = QUERY_INSTRUCTIONS
    skills = [ANALYTICS_SKILL]
    if enable_authoring:
        from valuestream.mcp.authoring_help import AUTHORING_INSTRUCTIONS  # noqa: PLC0415

        instructions = f"{AUTHORING_INSTRUCTIONS} {QUERY_INSTRUCTIONS}"
        skills.append(AUTHORING_SKILL)
    try:
        from valuestream.mcp.catalog_skill import PackagedSkills  # noqa: PLC0415
    except ImportError:  # pragma: no cover - SDK 1.x has no extension API
        mcp = server_cls("Value Stream", instructions=instructions)
    else:
        mcp = server_cls(
            "Value Stream", instructions=instructions, extensions=[PackagedSkills(skills)]
        )
    annotations = import_module("mcp.types").ToolAnnotations
    read_only = annotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)
    rendering = annotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
    if enable_authoring:
        from valuestream.mcp.authoring import register_authoring_tools  # noqa: PLC0415

        register_authoring_tools(mcp, workspace, annotations, _guarded)
    logger.info(
        "Creating Value Stream MCP server: workspace=%s render_dir=%s png=%s",
        workspace,
        renders,
        png_available(),
    )

    @mcp.tool(annotations=read_only)
    def metric_list(
        search: str | None = None,
        processor: str | None = None,
        dashboard: str | None = None,
        detail: Literal["compact", "full"] = "compact",
        limit: Annotated[int, Field(ge=1, le=500)] = 60,
        *,
        offset: Annotated[int, Field(ge=0)] = 0,
        field: Annotated[str, Field(min_length=1)] | None = None,
        field_role: FieldRole = "any",
        required_filters: list[str] | None = None,
    ) -> MetricListPayload:
        """List metrics, dimensions, query time axes, and supported chart kinds.

        A large catalog has hundreds of metrics, so narrow the list: `search`
        matches metric names and descriptions, `processor` and `dashboard`
        restrict to one processor or to the metrics a dashboard actually uses.
        For a source field, use its exact catalog spelling, e.g. field="Name".
        field_role="values" finds metrics that can list observed groups or
        return ranked items. Choose "group_by", "ranked_item" or "distinct_key"
        to require that specific use. required_filters lists the dimension
        names every candidate must support. field_matches reports coverage
        for this metric's population; ranked_items gives the per-group limit.
        `detail="full"` adds each metric's prose and configuration block and is
        much larger — ask for it only for a named metric or two.
        """

        logger.info(
            "MCP metric_list: search=%s processor=%s dashboard=%s detail=%s limit=%s",
            search,
            processor,
            dashboard,
            detail,
            limit,
        )

        def run() -> dict[str, Any]:
            catalog = catalog_cache.get()
            names = _select_metric_names(
                catalog,
                search=search,
                processor=processor,
                dashboard=dashboard,
            )
            capabilities = discover_metric_fields(
                catalog,
                names,
                field=field,
                field_role=field_role,
                required_filters=required_filters,
            )
            names = list(capabilities)
            capped = names[offset : offset + max(1, min(int(limit), 500))]
            manifest = catalog_chat_manifest(
                catalog,
                detail=detail,
                metric_names=capped,
            )
            for entry in manifest["metrics"]:
                entry.update(capabilities[entry["name"]])
            manifest["matched_metrics"] = len(names)
            manifest["returned_metrics"] = len(capped)
            manifest["offset"] = offset
            manifest["truncated"] = offset + len(capped) < len(names)
            manifest["next_offset"] = offset + len(capped) if manifest["truncated"] else None
            return manifest

        return cast(MetricListPayload, _guarded("metric_list", run))

    @mcp.tool(annotations=rendering)
    def metric_query(
        metric: str,
        *,
        group_by: list[str] | None = None,
        filters: dict[str, Any] | None = None,
        grain: str = "summary",
        start: str | None = None,
        end: str | None = None,
        having: dict[str, Any] | None = None,
        order_by: list[str] | None = None,
        top_n: int | None = None,
        top_n_by: str | None = None,
        top_n_within: list[str] | None = None,
        compare: str | None = None,
        include_total: bool = False,
        share_of_total: bool = False,
        include_quantile_suite: bool = False,
        include_curves: bool = False,
        provenance: Literal["summary", "full"] = "summary",
        format: Literal["json", "csv"] = "json",
        limit: Annotated[int, Field(ge=1, le=500)] = 100,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> MetricPayload:
        """Return a metric computed by the server for the requested breakdown.

        Each row is final for its group, and rows cannot be re-aggregated by
        the caller: for an overall value omit `group_by`, for a coarser
        breakdown drop a column, for another period set `start`/`end`. `grain`
        is "summary" for all-time values, or "daily"/"monthly" for a trend
        grouped by Day/Month (see the metric's time_axes in metric_list).

        `include_total=true` adds `total`: the same metric for the same
        filters and dates without any breakdown, computed by the server, so a
        breakdown and its total take one call. `share_of_total=true` also
        adds a `<output>_share` column (row value over that total) and is
        accepted only for metrics that metric_list marks `additive`.

        For a large table use format="csv": export contains the full query result
        and rows contains a short preview. Read export.uri via resources/read.
        Pass query_spec directly to metric_chart_query to plot this breakdown.

        Filter values may be scalars, lists, or operator objects such as
        {"op": ">=", "value": 3} or {"op": "not_in", "values": [...]}.
        `having` applies the same operator objects to metric output columns
        after aggregation. `order_by` accepts column names with an optional
        "-" prefix for descending. `top_n` keeps the largest rows by
        `top_n_by`, per group of `top_n_within` columns when given.
        `compare="prior_period"` adds *_prev/*_delta/*_pct_change columns to
        a daily or monthly trend. Set `include_curves` only when you need
        the full roc/pr point arrays — they are large. Set
        `provenance="full"` to include every contributing chunk id. Use
        metric_chart_query for chart requests so chart parameters are explicit.
        """

        logger.info(
            "MCP metric_query: metric=%s grain=%s group_by=%s filters=%s start=%s end=%s "
            "having=%s order_by=%s top_n=%s compare=%s curves=%s limit=%s",
            metric,
            grain,
            group_by or [],
            list((filters or {}).keys()),
            start,
            end,
            list((having or {}).keys()),
            order_by or [],
            top_n,
            compare,
            include_curves,
            limit,
        )

        def run() -> dict[str, Any]:
            spec = MetricQuerySpec(
                metric=metric,
                group_by=group_by or [],
                grain=grain,
                filters=filters or {},
                start=start,
                end=end,
                having=having or {},
                order_by=order_by or [],
                top_n=top_n,
                top_n_by=top_n_by,
                top_n_within=top_n_within or [],
                compare=compare,
                include_quantile_suite=include_quantile_suite,
                include_curves=include_curves,
                include_total=include_total,
                share_of_total=share_of_total,
            )
            result = query_metric_result(
                workspace, metric, **spec.row_options(), include_curve_columns=include_curves
            )
            catalog = catalog_cache.get()
            additive = metric_is_additive(catalog, metric)
            frame, totals = _with_metric_total(workspace, catalog, spec, result.rows, additive)
            page_limit = min(limit, 10) if format == "csv" else limit
            clipped = frame.slice(offset, max(1, min(int(page_limit), 500)))
            logger.info(
                "MCP metric_query completed: metric=%s grain=%s rows=%s returned=%s columns=%s",
                metric,
                grain,
                frame.height,
                clipped.height,
                clipped.columns,
            )
            return {
                "metric": metric,
                "grain": grain,
                "group_by": group_by or [],
                "filters": filters or {},
                "having": having or {},
                "order_by": order_by or [],
                "top_n": top_n,
                "compare": compare,
                **_page_metadata(frame.height, clipped.height, offset),
                "columns": clipped.columns,
                "provenance": _provenance_payload(result.provenance, provenance),
                "rows": clipped.to_dicts(),
                "additive": additive,
                "query_spec": spec.model_dump(),
                **(
                    {"export": export_csv(frame, export_directory(renders, workspace))}
                    if format == "csv"
                    else {}
                ),
                **totals,
                **({} if totals else _metric_rollup(frame.height, metric, additive, catalog)),
            }

        return cast(MetricPayload, _guarded("metric_query", run))

    @mcp.tool(annotations=rendering)
    def metric_chart_query(
        metric: str | None = None,
        *,
        chart_kind: str,
        x: str,
        y: str,
        group_by: list[str] | None = None,
        query_spec: MetricQuerySpec | None = None,
        filters: dict[str, Any] | None = None,
        grain: str | None = None,
        start: str | None = None,
        end: str | None = None,
        color: str | None = None,
        facet_col: str | None = None,
        having: dict[str, Any] | None = None,
        order_by: list[str] | None = None,
        top_n: int | None = None,
        top_n_by: str | None = None,
        top_n_within: list[str] | None = None,
        compare: str | None = None,
        value_format: str | None = None,
        chart_fields: dict[str, Any] | None = None,
        render: Literal["none", "png", "html", "html_cdn", "spec"] = "none",
        limit: Annotated[int, Field(ge=1, le=500)] = 100,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> ChartPayload:
        """Query metric rows and return an explicit validated chart spec.

        Supply chart_kind, x and y. Pass query_spec from metric_query for a
        follow-up chart, or pass metric and group_by with explicit query options.
        A replay keeps the full grouping and requires its dimensions to be drawn.
        Use null for optional color/facet_col values. Filter and
        having values may be operator objects such as {"op": ">=", "value": 3}.
        chart_kind must be one of the metric's chart_kinds from metric_list,
        which is rejected with the available list rather than substituted;
        value_format may be percent/integer/number/currency. `top_n` keeps the
        largest rows by `top_n_by`, per group of `top_n_within` columns when
        given (for example the top 3 actions in each channel). When a valid kind
        needs an axis or colour adjusted, the change is reported in `warnings`
        — compare `chart` with `requested` before describing the result.

        Kinds beyond the plain x/y set take their extra inputs in
        `chart_fields`: funnel needs `stages`, combo needs `secondary_metric`
        (and optionally `primary_mark`, `shared_y_axis`), interval needs
        `lower_output` and `upper_output`, treemap and sankey need a `path` of
        at least two dimensions, boxplot and histogram need `property`,
        bar_polar needs `theta`. `facet_row`, `line_dash`, `goal_line`,
        `x_axis_title`, and `y_axis_title` work for any kind. Missing fields
        are named in the error.

        Set `render` to see the chart itself: "png" attaches the rendered
        image, "html" writes a self-contained interactive page and returns its
        path, "html_cdn" writes the lighter CDN-backed variant, "spec" returns
        the Plotly figure spec. The chart draws every row of the result;
        `limit` and `offset` only page the rows returned in the response.
        """

        logger.info(
            "MCP metric_chart_query: metric=%s kind=%s x=%s y=%s color=%s facet_col=%s grain=%s "
            "group_by=%s filters=%s having=%s order_by=%s top_n=%s compare=%s limit=%s",
            metric,
            chart_kind,
            x,
            y,
            color,
            facet_col,
            grain,
            group_by,
            list((filters or {}).keys()),
            list((having or {}).keys()),
            order_by or [],
            top_n,
            compare,
            limit,
        )

        def run() -> Any:
            catalog = catalog_cache.get()
            explicit = {
                "metric": metric,
                "group_by": group_by,
                "filters": filters,
                "grain": grain,
                "start": start,
                "end": end,
                "having": having,
                "order_by": order_by,
                "top_n": top_n,
                "top_n_by": top_n_by,
                "top_n_within": top_n_within,
                "compare": compare,
            }
            options = {key: value for key, value in explicit.items() if value is not None}
            if query_spec is not None and options:
                raise ValueError(
                    "Use query_spec alone with visual fields, or supply explicit query options."
                )
            spec = MetricQuerySpec.model_validate(query_spec if query_spec is not None else options)
            intent = chart_intent_from_parameters(
                catalog,
                metric=spec.metric,
                chart_kind=chart_kind,
                x=x,
                y=y,
                group_by=spec.group_by,
                grain=spec.grain,
                color=color,
                facet_col=facet_col,
                value_format=value_format,
                chart_fields=chart_fields,
                limit=limit,
                **({} if query_spec is not None else spec.selection_options()),
            )
            if query_spec is not None:
                # The chat planner normalizes dates, empty filters and rankings. Replay the
                # governed metric options exactly, including explicit calendar dimensions.
                intent = replace(
                    intent,
                    grain=spec.grain,
                    group_by=spec.group_by,
                    quantiles=spec.include_quantile_suite,
                    **spec.selection_options(),
                )
            records: list[dict[str, Any]] = []
            result = execute_chat_intent(
                workspace,
                catalog,
                intent,
                offset=offset,
                query_fn=_recording_query(records),
                include_curves=spec.include_curves,
            )
            chart = result.intent.chart
            additive = metric_is_additive(catalog, intent.metric)
            all_rows, totals = _with_metric_total(
                workspace,
                catalog,
                spec,
                result.chart_rows,
                additive,
            )
            # The planner knows catalog outputs. Shares and period comparisons are
            # additional numeric outputs of the governed query.
            if (
                query_spec is not None
                and chart is not None
                and chart.y != y
                and y.endswith(("_share", "_prev", "_delta", "_pct_change"))
                and y in all_rows.columns
                and all_rows.schema[y].is_numeric()
            ):
                chart = replace(chart, y=y)
                intent = replace(intent, chart=chart)
            tile = chart_tile_from_intent(intent)
            if query_spec is not None:
                _check_replay_dimensions(spec, tile, all_rows, catalog)
            warnings = chart_spec_warnings(
                intent,
                catalog,
                chart_kind=chart_kind,
                x=x,
                y=y,
                group_by=spec.group_by,
                color=color,
                facet_col=facet_col,
                value_format=value_format,
                grain=spec.grain,
                compare=spec.compare,
            )
            rows, masked = _without_state_blobs(all_rows.slice(offset, intent.limit))
            chart_spec: dict[str, Any] = {
                "kind": chart.kind if chart else chart_kind,
                "x": chart.x if chart else x,
                "y": chart.y if chart else y,
                "color": chart.color if chart else color,
                "facet_col": chart.facet_col if chart else facet_col,
                "value_format": chart.value_format if chart else value_format,
            }
            if chart is not None:
                chart_spec.update(_resolved_chart_fields(chart))
            logger.info(
                "MCP metric_chart_query completed: metric=%s grain=%s rows=%s chart=%s warnings=%s",
                result.intent.metric,
                result.intent.grain,
                result.rows.height,
                chart_spec,
                len(warnings),
            )
            payload = {
                "metric": result.intent.metric,
                "grain": result.intent.grain,
                "group_by": result.intent.group_by,
                "filters": result.intent.filters,
                **_page_metadata(result.row_count, rows.height, offset),
                "columns": rows.columns,
                "masked_columns": masked,
                "chart": chart_spec,
                "requested": {
                    "kind": chart_kind,
                    "x": x,
                    "y": y,
                    "color": color,
                    "facet_col": facet_col,
                    "value_format": value_format,
                    "chart_fields": chart_fields or {},
                },
                "warnings": warnings,
                "query": result.query_summary,
                "provenance": records[0],
                **({"secondary_provenance": records[1:]} if len(records) > 1 else {}),
                **totals,
                "freshness": result.freshness,
                "rows": rows.to_dicts(),
                **_metric_rollup(
                    result.row_count,
                    result.intent.metric,
                    additive,
                    catalog,
                ),
                "rendering_instruction": (
                    "Render using chart.x, chart.y, chart.color, and chart.facet_col exactly as "
                    "returned. When warnings is non-empty the spec differs from what was "
                    "requested; say so rather than describing the requested chart."
                ),
            }
            # Draw the whole result, as tile_query does: `limit`/`offset` bound
            # the rows in the response, not what the chart shows.
            return _with_render(
                payload,
                rows=all_rows,
                tile={**tile, "explicit_chart_kind": True},
                render=render,
                stem=f"{result.intent.metric}-{chart_spec['kind']}",
                renders=renders,
            )

        return cast(ChartPayload, _guarded("metric_chart_query", run))

    @mcp.tool(annotations=read_only)
    def dashboard_list(
        dashboard_id: str | None = None,
        include_tiles: bool = True,
    ) -> dict[str, Any]:
        """List authored dashboards, pages, page filters, and tiles.

        Use this before answering a question about "the report" or a named
        chart: it returns the tile ids that tile_query and kpi_query take,
        each tile's chart kind and chart fields, and the filter columns the
        page exposes. Pass dashboard_id to fetch one dashboard, or
        include_tiles=false for a compact index of pages only.
        """

        logger.info(
            "MCP dashboard_list: dashboard_id=%s include_tiles=%s", dashboard_id, include_tiles
        )
        return cast(
            dict[str, Any],
            _guarded(
                "dashboard_list",
                lambda: dashboard_manifest(
                    catalog_cache.get(),
                    dashboard_id=dashboard_id,
                    include_tiles=include_tiles,
                ),
            ),
        )

    @mcp.tool(annotations=rendering)
    def tile_query(
        dashboard_id: str,
        page_id: str,
        tile_id: str,
        *,
        filters: dict[str, Any] | None = None,
        start: str | None = None,
        end: str | None = None,
        render: Literal["none", "png", "html", "html_cdn", "spec"] = "none",
        limit: Annotated[int, Field(ge=1, le=500)] = 100,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> TilePayload:
        """Return the rows behind one authored dashboard tile.

        This runs the tile exactly as the report page runs it, including its
        authored filters, inferred grain and group-by, combo secondary metric
        and histogram property remap. Read the tile description and chart_fields.scale_mode.
        Rows contain the underlying values. For index_100 or percent_change read
        displayed values from render="spec" instead of recalculating the rows.
        Page filters are applied where the tile supports them and reported in
        `ignored_filters` where it does not. Get ids from dashboard_list.

        Set `render` to see the chart, not just its rows: "png" attaches the
        rendered image, "html" writes a self-contained interactive page and
        returns its path, "html_cdn" writes the same page with Plotly loaded
        from its CDN instead (about 13 KB rather than 4 MB, but it needs a
        network), "spec" returns the Plotly figure spec. PNG needs the optional
        `viz` extra; the error says so when it is missing.
        """

        logger.info(
            "MCP tile_query: dashboard=%s page=%s tile=%s filters=%s start=%s end=%s",
            dashboard_id,
            page_id,
            tile_id,
            list((filters or {}).keys()),
            start,
            end,
        )

        def run() -> Any:
            catalog = catalog_cache.get()
            _dashboard, _page, tile = resolve_tile(
                catalog,
                dashboard_id=dashboard_id,
                page_id=page_id,
                tile_id=tile_id,
            )
            applied, ignored, overridden = _partition_tile_filters(catalog, tile, filters)
            provenance_records: list[dict[str, Any]] = []
            rows = query_tile(
                workspace,
                catalog,
                tile,
                filters=applied,
                start=_as_date(start, "start"),
                end=_as_date(end, "end"),
                query_fn=_recording_query(provenance_records),
            )
            clipped, masked = _without_state_blobs(rows.slice(offset, max(1, min(int(limit), 500))))
            tile_dict = tile_to_dict(tile)
            payload = {
                "dashboard_id": dashboard_id,
                "page_id": page_id,
                "tile_id": tile_id,
                "title": tile.title,
                "description": tile.description,
                "metric": tile.metric,
                "chart": tile.chart,
                "chart_fields": {
                    key: value
                    for key, value in tile_dict.items()
                    if key
                    in {
                        "x",
                        "y",
                        "color",
                        "facet_col",
                        "facet_row",
                        "line_dash",
                        "stages",
                        "secondary_metric",
                        "metric_output",
                        "scale_mode",
                        "lower_output",
                        "upper_output",
                        "value_format",
                        "goal_line",
                    }
                },
                "grain": grain_for_tile(tile_dict),
                "applied_filters": applied,
                "ignored_filters": list(ignored),
                "overridden_filters": overridden,
                **_page_metadata(rows.height, clipped.height, offset),
                "provenance": provenance_records,
                "columns": clipped.columns,
                "masked_columns": masked,
                "rows": clipped.to_dicts(),
                **_rollup(rows.height, _TILE_ROLLUP),
                "freshness": freshness_label(
                    metric_freshness(
                        workspace, catalog, tile.metric, grain=grain_for_tile(tile_dict)
                    )
                ),
            }
            return _with_render(
                payload,
                rows=rows,
                tile=tile_dict,
                render=render,
                stem=f"{dashboard_id}-{tile_id}",
                renders=renders,
            )

        return cast(TilePayload, _guarded("tile_query", run))

    @mcp.tool(annotations=read_only)
    def kpi_query(
        dashboard_id: str,
        page_id: str,
        tile_id: str,
        *,
        filters: dict[str, Any] | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> KpiPayload:
        """Return a KPI card's value, comparison delta, and sparkline.

        A KPI tile is more than a metric query: it resolves the tile's output
        column and derives the comparison window from the authored kpi spec.
        Use this instead of metric_query when a user asks what a KPI card
        shows, so the period and delta match the report.
        """

        logger.info("MCP kpi_query: dashboard=%s page=%s tile=%s", dashboard_id, page_id, tile_id)

        def run() -> dict[str, Any]:
            catalog = catalog_cache.get()
            _dashboard, _page, tile = resolve_tile(
                catalog,
                dashboard_id=dashboard_id,
                page_id=page_id,
                tile_id=tile_id,
            )
            applied, ignored, overridden = _partition_tile_filters(catalog, tile, filters)
            provenance_records: list[dict[str, Any]] = []
            bundle = kpi_bundle(
                workspace,
                catalog,
                tile,
                filters=applied,
                start=_as_date(start, "start"),
                end=_as_date(end, "end"),
                query_fn=_recording_query(provenance_records),
            )
            return {
                "dashboard_id": dashboard_id,
                "page_id": page_id,
                "tile_id": tile_id,
                "title": tile.title,
                "description": tile.description,
                "metric": tile.metric,
                "provenance": provenance_records,
                "freshness": freshness_label(
                    metric_freshness(workspace, catalog, tile.metric, grain="summary")
                ),
                "value_column": bundle.value_column,
                "value": bundle.value,
                "delta": bundle.delta,
                "delta_description": bundle.delta_description,
                "period": bundle.period_description,
                "sparkline": list(bundle.sparkline) if bundle.sparkline else None,
                "applied_filters": applied,
                "ignored_filters": list(ignored),
                "overridden_filters": overridden,
            }

        return cast(KpiPayload, _guarded("kpi_query", run))

    @mcp.tool(annotations=read_only)
    def dimension_values_tool(
        metric: str,
        column: str,
        grain: str = "summary",
        limit: int = 50,
    ) -> dict[str, Any]:
        """Return aggregate-backed distinct values for one metric dimension."""

        logger.info(
            "MCP dimension_values_tool: metric=%s column=%s grain=%s limit=%s",
            metric,
            column,
            grain,
            limit,
        )
        return cast(
            dict[str, Any],
            _guarded(
                "dimension_values_tool",
                lambda: {
                    "metric": metric,
                    "column": column,
                    "values": dimension_values(
                        workspace,
                        catalog_cache.get(),
                        metric,
                        column,
                        grain=grain,
                        limit=limit,
                    ),
                },
            ),
        )

    if enable_sql:

        @mcp.tool(annotations=read_only)
        def sql_schema() -> dict[str, Any]:
            """List governed DuckDB tables/views available to sql_query.

            Names are fully qualified; sketch/state blob columns are hidden.
            """

            logger.info("MCP sql_schema: workspace=%s", workspace)

            def run() -> dict[str, Any]:
                tables = list_sql_tables(workspace, catalog_cache.get())
                return {
                    "tables": [
                        {
                            "name": table.name,
                            "kind": table.kind,
                            "columns": [
                                {"name": name, "type": dtype} for name, dtype in table.columns
                            ],
                        }
                        for table in tables
                    ],
                    "notes": [
                        "Only single read-only SELECT (or WITH ... SELECT) statements are "
                        "accepted.",
                        "Use the fully qualified table names exactly as listed.",
                        "Row counts are capped; sketch state columns are masked from results.",
                    ],
                }

            return cast(dict[str, Any], _guarded("sql_schema", run))

        @mcp.tool(annotations=read_only)
        def sql_query(sql: str, limit: int = 200) -> dict[str, Any]:
            """Run one governed read-only SELECT over the aggregate DuckDB views.

            Prefer metric_query, tile_query and kpi_query: they return the
            catalog's metric definitions, while SQL over aggregate tables
            bypasses them and cannot merge sketch or digest states. Use SQL
            only for a question those tools cannot express, and say so in the
            answer. Use sql_schema first to discover table names and columns. DDL/DML,
            multiple statements, comments, and file/catalog functions are rejected.
            """

            logger.info("MCP sql_query: workspace=%s limit=%s", workspace, limit)

            def run() -> dict[str, Any]:
                result = run_sql_query(workspace, sql, catalog=catalog_cache.get(), limit=limit)
                return {
                    "sql": result.sql,
                    "row_count": result.row_count,
                    "truncated": result.truncated,
                    "masked_columns": result.masked_columns,
                    "columns": result.rows.columns,
                    "rows": result.rows.to_dicts(),
                }

            return cast(dict[str, Any], _guarded("sql_query", run))

    @mcp.tool(annotations=read_only)
    def workspace_status_tool(run_limit: int = 5) -> dict[str, Any]:
        """Report which processors can answer a query, and why others cannot.

        Call this first when a metric or tile fails with an aggregate error,
        or before trusting a whole workspace: it reports per-processor
        readiness (ready / stale / unpublished / missing), recent pipeline
        runs, and runs that never finished. Readiness comes from the same load
        a query performs, so it agrees with what the other tools will do.
        """

        logger.info("MCP workspace_status: workspace=%s run_limit=%s", workspace, run_limit)
        return cast(
            dict[str, Any],
            _guarded(
                "workspace_status",
                lambda: workspace_status(
                    workspace,
                    catalog_cache.get(),
                    run_limit=max(1, min(int(run_limit), 50)),
                ),
            ),
        )

    @mcp.tool(annotations=read_only)
    def freshness_get(metric: str, grain: str = "summary") -> dict[str, Any]:
        """Return freshness metadata for a metric and grain."""

        logger.info("MCP freshness_get: metric=%s grain=%s", metric, grain)

        def run() -> dict[str, Any]:
            fresh = metric_freshness(workspace, catalog_cache.get(), metric, grain=grain)
            return {
                "metric": metric,
                "grain": grain,
                "latest_period": fresh.latest_period,
                "last_created_at": fresh.last_created_at.isoformat()
                if fresh.last_created_at
                else None,
                "last_run_finished_at": fresh.last_run_finished_at.isoformat()
                if fresh.last_run_finished_at
                else None,
                "status": fresh.status,
                "label": freshness_label(fresh),
            }

        return cast(dict[str, Any], _guarded("freshness_get", run))

    @mcp.resource(
        "valuestream://exports/{filename}",
        name="Metric CSV export",
        mime_type="text/csv",
    )
    def metric_csv_resource(filename: str) -> str:
        """Read a complete CSV generated by metric_query for this workspace."""

        return read_export(export_directory(renders, workspace), filename)

    @mcp.resource(
        "valuestream://catalog",
        name="Workspace catalog",
        description="The workspace's pipelines, processors, metrics, and dashboards as YAML.",
        mime_type="text/yaml",
    )
    def catalog_resource() -> str:
        """Return the catalog YAML files concatenated, newest read from disk."""

        parts: list[str] = []
        for name in ("pipelines", "processors", "metrics", "dashboards"):
            path = workspace / "catalog" / f"{name}.yaml"
            if path.exists():
                parts.append(f"# ---- {name}.yaml ----\n{path.read_text()}")
        return "\n\n".join(parts)

    @mcp.resource(
        "valuestream://dashboards",
        name="Dashboards",
        description="Authored dashboards, pages, and tiles with their chart specs.",
        mime_type="application/json",
    )
    def dashboards_resource() -> str:
        """Return the dashboard manifest as JSON."""

        return json.dumps(dashboard_manifest(catalog_cache.get()), indent=1, default=str)

    @mcp.prompt(
        name="explore_workspace",
        description="Open-ended starting point for exploring what this workspace measures.",
    )
    def explore_workspace_prompt() -> str:
        """Return an orientation prompt grounded in this workspace's catalog."""

        catalog = catalog_cache.get()
        dashboards = ", ".join(item.id for item in catalog.dashboards.dashboards) or "none"
        return (
            f"This Value Stream workspace has {len(catalog.metrics.metrics)} metrics across "
            f"these dashboards: {dashboards}. Start with dashboard_list to see the authored "
            "pages and tiles, then use tile_query or kpi_query to read a specific chart, or "
            "metric_list(search=...) to find a metric by name. Report the freshness that comes "
            "back with the numbers. " + QUERY_INSTRUCTIONS
        )

    @mcp.prompt(
        name="starter_questions",
        description="Catalog-grounded questions this workspace can answer without an LLM plan.",
    )
    def starter_questions_prompt() -> str:
        """Return deterministic starter questions with the tool call for each."""

        catalog = catalog_cache.get()
        lines = ["Questions this workspace can answer, with the call that answers each:"]
        for starter in deterministic_chat_starters(catalog):
            lines.append(
                f"- {starter.question}  ->  metric_query(metric={starter.intent.metric!r}, "
                f"grain={starter.intent.grain!r})"
            )
        return "\n".join(lines)

    return mcp


def run_stdio(
    workspace_path: str | Path,
    *,
    enable_sql: bool = False,
    enable_authoring: bool = False,
    render_dir: str | Path | None = None,
) -> None:
    """Run the shared MCP surface over the SDK's default stdio transport."""

    create_server(
        workspace_path,
        enable_sql=enable_sql,
        enable_authoring=enable_authoring,
        render_dir=render_dir,
    ).run()


_EXTENDED_CHART_FIELDS = (
    "facet_row",
    "line_dash",
    "stages",
    "path",
    "secondary_metric",
    "primary_mark",
    "shared_y_axis",
    "lower_output",
    "upper_output",
    "property_name",
    "theta",
    "goal_line",
    "x_axis_title",
    "y_axis_title",
)


def _with_render(
    payload: dict[str, Any],
    *,
    rows: pl.DataFrame,
    tile: dict[str, Any],
    render: str,
    stem: str,
    renders: Path,
) -> Any:
    """Attach a rendered chart to a tool payload, in the form asked for.

    A PNG comes back as an image block the caller can actually look at. HTML is
    written to a file and referenced by path instead: it is interactive, which
    only helps in a browser, and inlining the markup would spend the response
    on something the model cannot render.
    """

    mode = str(render or "none").strip().lower()
    if mode in ("", "none"):
        return payload
    if mode not in RENDER_MODES:
        raise ValueError(f"render must be one of {', '.join(RENDER_MODES)}, got {render!r}")
    if rows.is_empty():
        payload["render"] = {"mode": mode, "skipped": "the query returned no rows to plot"}
        return payload

    figure = figure_for_tile(rows, tile)
    if mode == "spec":
        payload["render"] = {"mode": "spec", "spec": figure_spec(figure)}
        return payload
    if mode in {"html", "html_cdn"}:
        embed = mode == "html"
        path = write_render(
            figure_html(figure, title=str(tile.get("title") or stem), embed_plotlyjs=embed),
            directory=renders,
            stem=stem,
            suffix="html",
        )
        payload["render"] = {
            "mode": mode,
            "path": str(path),
            "bytes": path.stat().st_size,
            "self_contained": embed,
            "expires_at": dt.datetime.fromtimestamp(
                path.stat().st_mtime + RENDER_RETENTION_SECONDS, tz=dt.UTC
            ).isoformat(),
            "note": (
                "Open this file in a browser. Plotly's JavaScript is embedded, so it works offline."
                if embed
                else "Open this file in a browser; Plotly's JavaScript loads from its CDN, so "
                "it needs a network connection."
            ),
        }
        return payload

    image = figure_png(figure)
    payload["render"] = {"mode": "png", "bytes": len(image), "attached": True}
    return _mcp_result(payload, image=_image_class()(data=image, format="png"))


def _resolved_chart_fields(chart: Any) -> dict[str, Any]:
    """Echo the kind-specific fields the validated chart actually kept."""

    resolved: dict[str, Any] = {}
    for name in _EXTENDED_CHART_FIELDS:
        value = getattr(chart, name, None)
        if value is None or value in ("", (), []):
            continue
        resolved["property" if name == "property_name" else name] = (
            list(value) if isinstance(value, tuple) else value
        )
    return resolved


def _select_metric_names(
    catalog: Any,
    *,
    search: str | None,
    processor: str | None,
    dashboard: str | None,
) -> list[str]:
    """Return catalog metric names narrowed by the metric_list filters."""

    names = sorted(catalog.metrics.metrics)
    if dashboard is not None:
        matched = next(
            (item for item in catalog.dashboards.dashboards if item.id == dashboard), None
        )
        if matched is None:
            known = ", ".join(item.id for item in catalog.dashboards.dashboards)
            raise ValueError(f"unknown dashboard {dashboard!r}; available: {known}")
        used = {tile.metric for page in matched.pages for tile in page.tiles}
        names = [name for name in names if name in used]
    if processor is not None:
        names = [name for name in names if catalog.metrics.metrics[name].processor == processor]
    if search:
        needle = search.casefold()
        names = [
            name
            for name in names
            if needle in name.casefold()
            or needle in str(catalog.metrics.metrics[name].description or "").casefold()
        ]
    return names


def _without_state_blobs(rows: pl.DataFrame) -> tuple[pl.DataFrame, list[str]]:
    """Drop sketch/state blob columns before a tile's rows are serialized.

    Stateful charts (funnel, boxplot, histogram, descriptive) ask the query
    layer for state columns so the UI can render from the sketches. Those are
    raw binary and must not cross the tool boundary — the governed SQL path
    masks them for the same reason, and JSON cannot carry them regardless.
    """

    masked = [
        name for name, dtype in zip(rows.columns, rows.dtypes, strict=True) if dtype == pl.Binary
    ]
    # config_hash is lineage bookkeeping, already reported in provenance.
    internal = [name for name in ("config_hash",) if name in rows.columns]
    dropped = [*masked, *internal]
    return (rows.drop(dropped) if dropped else rows), masked


def _as_date(value: str | None, label: str) -> dt.date | None:
    """Parse an ISO date bound, naming the field when it is malformed."""

    if value in (None, ""):
        return None
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO date (YYYY-MM-DD), got {value!r}") from exc


def _partition_tile_filters(
    catalog: Any,
    tile: Any,
    filters: dict[str, Any] | None,
) -> tuple[dict[str, Any], tuple[str, ...], dict[str, Any]]:
    """Split requested filters into ones this tile supports and ones it cannot."""

    supported = available_filter_columns_for_tile(catalog, tile)
    applied: dict[str, Any] = {}
    ignored: list[str] = []
    for key, value in (filters or {}).items():
        if str(key) not in supported:
            ignored.append(str(key))
        elif value not in (None, "", []):
            applied[str(key)] = value
    authored = dict(tile.filters or {})
    overridden = {
        key: value for key, value in applied.items() if key in authored and value != authored[key]
    }
    return {**applied, **authored}, tuple(ignored), overridden


def _check_replay_dimensions(
    spec: MetricQuerySpec,
    tile: dict[str, Any],
    rows: pl.DataFrame,
    catalog: model.Catalog,
) -> None:
    """Check the actual tile bindings against all effective grouping columns."""
    groups = list(spec.group_by)
    for name in TIME_COLUMN_CANDIDATES.get(model.normalize_grain_name(spec.grain), ()):
        if name in rows.columns:
            groups.append(name)
            break
    metric = catalog.metrics.metrics[spec.metric]
    if isinstance(metric, model.LifecycleSummaryMetric):
        groups.append(metric.entity_column)
    if tile["chart"] == "table":
        tile["columns"] = list(dict.fromkeys([*groups, *tile["columns"]]))
        return
    dimension_roles = {
        "x",
        "y",
        "names",
        "color",
        "facet_col",
        "facet_row",
        "line_dash",
        "theta",
        "path",
    }
    encoded = set()
    for role in dimension_roles.intersection(chart_field_controls(tile["chart"])):
        value = tile.get(role)
        if value:
            encoded.update(value if isinstance(value, list) else [value])
    missing = sorted(set(groups) - encoded)
    if missing:
        raise ValueError(
            f"Chart does not display query_spec dimensions: {', '.join(missing)}. "
            "Use facets, series, or a table, or request a coarser metric query."
        )
    unknown = sorted(encoded.difference(rows.columns))
    if unknown:
        raise ValueError(f"Chart bindings absent from query_spec result: {', '.join(unknown)}")


def _with_metric_total(
    workspace: Path,
    catalog: model.Catalog,
    spec: MetricQuerySpec,
    frame: pl.DataFrame,
    additive: bool,
) -> tuple[pl.DataFrame, dict[str, Any]]:
    if not spec.include_total and not spec.share_of_total:
        return frame, {}
    if not metric_supports_total(catalog.metrics.metrics[spec.metric]):
        raise ValueError(f"{spec.metric!r} returns one row per entity and has no scalar total.")
    if spec.share_of_total and not additive:
        raise ValueError(
            f"share_of_total needs an additive count or sum. Use include_total=true for {spec.metric!r}."
        )
    summary = query_metric_result(
        workspace,
        spec.metric,
        group_by=[],
        grain="summary",
        filters=spec.filters,
        start=spec.start,
        end=spec.end,
        include_quantile_suite=spec.include_quantile_suite,
        include_curve_columns=spec.include_curves,
    ).rows
    if summary.height > 1:
        raise ValueError(f"{spec.metric!r} has no scalar total for this query.")
    total = summary.row(0, named=True) if summary.height else None
    if spec.share_of_total:
        frame = with_share_of_total(frame, total or {}, [spec.metric])
    return frame, {
        "total": total,
        "total_scope": "Same metric, filters and dates with no group_by. having, top_n and paging do not change it.",
    }


def _metric_rollup(
    total: int, metric: str, additive: bool, catalog: model.Catalog
) -> dict[str, str]:
    """Say how this metric rolls up, and which call returns the total."""

    if not metric_supports_total(catalog.metrics.metrics[metric]):
        return _rollup(total, f"{metric} returns a row per entity and has no scalar total.")
    note = _ADDITIVE_ROLLUP if additive else _NON_ADDITIVE_ROLLUP
    return _rollup(total, note.format(metric=metric))


def _rollup(total: int, note: str) -> dict[str, str]:
    """Tell the caller how to get totals from the server when rows could be combined."""

    return {"rollup": note} if total > 1 else {}


def _page_metadata(total: int, returned: int, offset: int) -> dict[str, Any]:
    """Describe a bounded slice without presenting it as the complete result."""

    more = offset + returned < total
    return {
        "row_count": total,
        "returned_rows": returned,
        "offset": offset,
        "truncated": more,
        "next_offset": offset + returned if more else None,
    }


def _recording_query(records: list[dict[str, Any]]) -> Callable[..., pl.DataFrame]:
    """Capture provenance from each actual tile/KPI query without querying twice."""

    def query(workspace: str | Path, metric: str, **options: Any) -> pl.DataFrame:
        result = query_metric_result(workspace, metric, **options)
        records.append(
            {
                "query": to_jsonable_python(options),
                **_provenance_payload(result.provenance, "summary"),
            }
        )
        return result.rows

    return query


def _provenance_payload(provenance: Any, mode: str) -> dict[str, Any]:
    """Return the provenance envelope, dropping chunk ids unless asked for.

    A workspace contributes hundreds of chunk ids to every query, which costs
    more response budget than the rows for a one-row answer, so the id lists
    are opt-in.
    """

    payload = dict(provenance.to_dict())
    if str(mode).strip().lower() == "full":
        return payload
    for key in ("chunk_ids", "pipeline_run_ids"):
        ids = payload.pop(key, None) or []
        payload[f"{key}_count"] = len(ids)
    return payload


__all__ = ["create_server", "run_stdio"]
