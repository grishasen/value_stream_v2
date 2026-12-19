"""Tool-surface tests that build the real MCP server object.

``tests/unit/test_cli_serve.py`` mocks ``run_stdio`` wholesale, so it never
touches the SDK. These tests construct the server the CLI would construct,
which is what caught the FastMCP/MCPServer rename going unnoticed.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path
from typing import Any, cast

import polars as pl
import pytest

from valuestream.ai.chat import TOOL_CHART_KINDS
from valuestream.mcp import server as mcp_server
from valuestream.mcp import skill_files
from valuestream.query import AggregateNotReadyError
from valuestream.reporting import render as render_module

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_WS = REPO_ROOT / "examples" / "demo"

BASE_TOOLS = {
    "metric_list",
    "metric_query",
    "metric_chart_query",
    "dashboard_list",
    "tile_query",
    "kpi_query",
    "workspace_status_tool",
    "dimension_values_tool",
    "freshness_get",
}
SQL_TOOLS = {"sql_schema", "sql_query"}


def _build(workspace: Path, *, enable_sql: bool = False, render_dir: Path | None = None) -> Any:
    """Run the server builder, capturing the instance instead of serving it."""

    captured: dict[str, Any] = {}
    server_cls = mcp_server._server_class()

    class Captured(server_cls):  # type: ignore[misc, valid-type]
        def run(self, *args: Any, **kwargs: Any) -> None:
            captured["server"] = self

    original = mcp_server._server_class
    mcp_server._server_class = lambda: Captured
    try:
        mcp_server.run_stdio(workspace, enable_sql=enable_sql, render_dir=render_dir)
    finally:
        mcp_server._server_class = original
    return captured["server"]


def _a_metric_with_a_dimension(workspace: Path) -> dict[str, str]:
    """Pick a demo metric that has several values of a business dimension."""

    server = _build(workspace)
    time_axes = {"Day", "Week", "Month", "Quarter", "Year"}
    for entry in server._tool_manager.get_tool("metric_list").fn(limit=500)["metrics"]:
        dimensions = [name for name in entry["dimensions"] if name not in time_axes]
        if entry["kind"] != "formula" or "Day" not in entry["dimensions"] or not dimensions:
            continue
        rows = server._tool_manager.get_tool("metric_query").fn(
            entry["name"], group_by=[dimensions[0]]
        )
        if isinstance(rows, dict) and rows["row_count"] > 1:
            return {"name": entry["name"], "dimension": dimensions[0]}
    raise AssertionError("demo workspace has no formula metric with a multi-valued dimension")


def _error(result: Any) -> dict[str, Any]:
    wire = result.model_dump(by_alias=True)
    assert wire["isError"] is True
    return cast(dict[str, Any], wire["structuredContent"]["error"])


def _first_tile_ids(server: Any) -> tuple[str, str, str]:
    """Return the first dashboard/page/tile id trio the server reports."""

    manifest = server._tool_manager.get_tool("dashboard_list").fn()
    dashboard = manifest["dashboards"][0]
    page = dashboard["pages"][0]
    return dashboard["id"], page["id"], page["tiles"][0]["id"]


def _tool_names(server: Any) -> set[str]:
    return {tool.name for tool in server._tool_manager.list_tools()}


@pytest.mark.unit
def test_server_class_resolves_against_installed_sdk() -> None:
    server_cls = mcp_server._server_class()

    # Both SDK majors keep this shape; the body of run_stdio relies on it.
    assert callable(server_cls)
    instance = server_cls("Value Stream")
    assert callable(instance.tool)
    assert callable(instance.run)


@pytest.mark.unit
def test_registers_read_only_tool_surface() -> None:
    server = _build(DEMO_WS)

    assert _tool_names(server) == BASE_TOOLS


@pytest.mark.unit
def test_sql_tools_are_opt_in() -> None:
    assert _tool_names(_build(DEMO_WS)).isdisjoint(SQL_TOOLS)
    assert _tool_names(_build(DEMO_WS, enable_sql=True)) >= SQL_TOOLS


@pytest.mark.unit
def test_metric_query_defaults_keep_curve_arrays_out() -> None:
    server = _build(DEMO_WS)
    schema = server._tool_manager.get_tool("metric_query").parameters["properties"]

    assert schema["include_curves"]["default"] is False
    assert schema["provenance"]["default"] == "summary"


@pytest.mark.unit
def test_invalid_metric_returns_structured_error_not_exception() -> None:
    server = _build(DEMO_WS)
    tool = server._tool_manager.get_tool("metric_query")

    result = tool.fn(metric="NoSuchMetric")

    assert _error(result)["kind"] == "invalid_request"
    assert "NoSuchMetric" in _error(result)["message"]
    assert _error(result)["remediation"]


@pytest.mark.unit
def test_stale_aggregates_are_reported_with_backfill_remediation(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    shutil.copytree(DEMO_WS, workspace)
    server = _build(workspace)
    tool = server._tool_manager.get_tool("metric_query")

    def raise_stale(*args: Any, **kwargs: Any) -> Any:
        raise AggregateNotReadyError("aggregate data for ih/engagement/summary is not ready")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mcp_server, "query_metric_result", raise_stale)
        result = tool.fn(metric="CTR")

    assert _error(result)["kind"] == "aggregate_not_ready"
    assert "backfill" in _error(result)["remediation"].lower()


@pytest.mark.unit
def test_provenance_summary_drops_id_lists_but_keeps_counts() -> None:
    class Provenance:
        @staticmethod
        def to_dict() -> dict[str, Any]:
            return {
                "metric": "CTR",
                "chunk_ids": ["a", "b", "c"],
                "pipeline_run_ids": ["r1"],
                "aggregate_rows_scanned": 10,
            }

    summary = mcp_server._provenance_payload(Provenance(), "summary")
    full = mcp_server._provenance_payload(Provenance(), "full")

    assert "chunk_ids" not in summary
    assert summary["chunk_ids_count"] == 3
    assert summary["pipeline_run_ids_count"] == 1
    assert summary["aggregate_rows_scanned"] == 10
    assert full["chunk_ids"] == ["a", "b", "c"]


@pytest.mark.unit
def test_sql_failures_point_at_the_sql_schema_not_the_metric_list() -> None:
    # Governed SQL rejects statements with a plain ValueError, so the
    # remediation cannot be chosen from the exception type alone.
    payload = mcp_server._error_payload(
        "sql_query",
        ValueError("governed SQL rejected; read_parquet is not allowed"),
    )

    assert payload["error"]["kind"] == "sql_rejected"
    assert "sql_schema" in payload["error"]["remediation"]

    metric = mcp_server._error_payload("metric_query", ValueError("unknown metric 'X'"))
    assert metric["error"]["kind"] == "invalid_request"
    assert "metric_list" in metric["error"]["remediation"]


@pytest.mark.unit
def test_dashboard_list_returns_ids_the_tile_tools_accept(demo_workspace: Path) -> None:
    # Querying a tile needs real aggregates, so this uses the ingested fixture
    # workspace rather than the catalog-only example directory.
    server = _build(demo_workspace)

    manifest = server._tool_manager.get_tool("dashboard_list").fn()
    dashboard = manifest["dashboards"][0]
    page = dashboard["pages"][0]
    tile = page["tiles"][0]

    result = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard["id"],
        page_id=page["id"],
        tile_id=tile["id"],
    )

    assert "error" not in result, result
    assert result["tile_id"] == tile["id"]
    assert result["metric"] == tile["metric"]


@pytest.mark.unit
def test_tile_query_reports_filters_the_tile_cannot_apply(demo_workspace: Path) -> None:
    server = _build(demo_workspace)
    manifest = server._tool_manager.get_tool("dashboard_list").fn()
    dashboard = manifest["dashboards"][0]
    page = dashboard["pages"][0]
    tile = page["tiles"][0]

    result = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard["id"],
        page_id=page["id"],
        tile_id=tile["id"],
        filters={"NotAColumn": "x"},
    )

    assert result["ignored_filters"] == ["NotAColumn"]
    assert result["applied_filters"] == {}


@pytest.mark.unit
def test_unknown_tile_error_lists_the_valid_tile_ids() -> None:
    server = _build(DEMO_WS)
    manifest = server._tool_manager.get_tool("dashboard_list").fn()
    dashboard = manifest["dashboards"][0]
    page = dashboard["pages"][0]

    result = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard["id"],
        page_id=page["id"],
        tile_id="nope",
    )

    assert _error(result)["kind"] == "invalid_request"
    assert page["tiles"][0]["id"] in _error(result)["message"]


@pytest.mark.unit
def test_state_blob_columns_never_reach_the_client() -> None:
    # Stateful charts ask the query layer for sketch columns. They are raw
    # binary: unserializable, and governed out of the SQL surface already.
    rows = pl.DataFrame(
        {
            "Channel": ["Web"],
            "Impression_Count": [10],
            "Propensity_tdigest": [b"\x00\x01"],
            "config_hash": ["abc"],
        }
    )

    clipped, masked = mcp_server._without_state_blobs(rows)

    assert masked == ["Propensity_tdigest"]
    assert clipped.columns == ["Channel", "Impression_Count"]


@pytest.mark.unit
def test_date_bounds_reject_non_iso_input_with_a_readable_message() -> None:
    assert mcp_server._as_date(None, "start") is None
    assert mcp_server._as_date("", "start") is None
    assert mcp_server._as_date("2024-05-15", "start") == dt.date(2024, 5, 15)

    with pytest.raises(ValueError, match="start must be an ISO date"):
        mcp_server._as_date("last tuesday", "start")


@pytest.mark.unit
def test_resources_and_prompts_are_registered() -> None:
    server = _build(DEMO_WS)

    resources = {str(resource.uri) for resource in server._resource_manager.list_resources()}
    prompts = {prompt.name for prompt in server._prompt_manager.list_prompts()}

    assert "valuestream://catalog" in resources
    assert "valuestream://dashboards" in resources
    assert {"explore_workspace", "starter_questions"} <= prompts


@pytest.mark.unit
def test_query_server_tells_clients_to_requery_instead_of_recalculating() -> None:
    server = _build(DEMO_WS)

    assert "call metric_query again" in server.instructions
    resources = {str(resource.uri) for resource in server._resource_manager.list_resources()}
    assert "skill://valuestream-analytics/SKILL.md" in resources
    assert "skill://valuestream-catalog-authoring/SKILL.md" not in resources


@pytest.mark.unit
def test_multi_row_results_carry_a_rollup_note_and_single_values_do_not(
    demo_workspace: Path,
) -> None:
    query = _build(demo_workspace)._tool_manager.get_tool("metric_query").fn
    metric = _a_metric_with_a_dimension(demo_workspace)

    total = query(metric["name"])
    broken_down = query(metric["name"], group_by=[metric["dimension"]])

    assert total["row_count"] == 1
    assert "rollup" not in total
    assert broken_down["row_count"] > 1
    assert "fewer group_by columns" in broken_down["rollup"]


@pytest.mark.unit
def test_top_n_within_ranks_inside_each_group(demo_workspace: Path) -> None:
    query = _build(demo_workspace)._tool_manager.get_tool("metric_query").fn
    metric = _a_metric_with_a_dimension(demo_workspace)

    ranked = query(
        metric["name"],
        group_by=[metric["dimension"], "Day"],
        grain="daily",
        top_n=1,
        top_n_within=[metric["dimension"]],
        limit=500,
    )
    groups = [row[metric["dimension"]] for row in ranked["rows"]]

    assert len(groups) == len(set(groups)) > 1


@pytest.mark.unit
def test_metric_list_marks_counts_additive_and_rates_not() -> None:
    listing = _build(DEMO_WS)._tool_manager.get_tool("metric_list").fn(limit=500)
    additive = {entry["name"]: entry["additive"] for entry in listing["metrics"]}

    assert additive["VS_Interactions"] is True
    assert additive["VS_Engagement_Rate"] is False
    assert "additive" in listing["query_features"]


@pytest.mark.unit
def test_metrics_marked_additive_really_add_up(demo_workspace: Path) -> None:
    server = _build(demo_workspace)
    query = server._tool_manager.get_tool("metric_query").fn
    listing = server._tool_manager.get_tool("metric_list").fn(limit=500)
    checked = 0
    for entry in listing["metrics"]:
        if not entry["additive"]:
            continue
        total = query(entry["name"])
        if not isinstance(total, dict):  # aggregates for this processor are not built
            continue
        expected = total["rows"][0][entry["outputs"][0]]
        for dimension in ("Channel", "Month"):
            if dimension not in entry["dimensions"]:
                continue
            grain = "monthly" if dimension == "Month" else "summary"
            rows = query(entry["name"], group_by=[dimension], grain=grain, limit=500)["rows"]
            assert sum(row[entry["outputs"][0]] or 0 for row in rows) == pytest.approx(expected)
            checked += 1
    assert checked


@pytest.mark.unit
def test_include_total_returns_the_server_total_with_the_breakdown(
    demo_workspace: Path,
) -> None:
    query = _build(demo_workspace)._tool_manager.get_tool("metric_query").fn

    overall = query("VS_Engagement_Rate")["rows"][0]
    broken_down = query("VS_Engagement_Rate", group_by=["Channel"], include_total=True)

    assert broken_down["row_count"] > 1
    assert broken_down["additive"] is False
    assert broken_down["total"] == overall
    assert "rollup" not in broken_down


@pytest.mark.unit
def test_share_of_total_is_computed_for_additive_metrics_only(demo_workspace: Path) -> None:
    query = _build(demo_workspace)._tool_manager.get_tool("metric_query").fn

    shares = query("VS_Interactions", group_by=["Channel"], share_of_total=True)
    refused = _error(query("VS_Engagement_Rate", group_by=["Channel"], share_of_total=True))

    assert "VS_Interactions_share" in shares["columns"]
    assert sum(row["VS_Interactions_share"] for row in shares["rows"]) == pytest.approx(1.0)
    assert shares["total"]["VS_Interactions"] == pytest.approx(
        sum(row["VS_Interactions"] for row in shares["rows"])
    )
    assert "include_total=true" in refused["message"]


@pytest.mark.unit
def test_chart_query_ranks_within_each_group(demo_workspace: Path) -> None:
    chart = _build(demo_workspace)._tool_manager.get_tool("metric_chart_query").fn
    arguments: dict[str, Any] = {
        "metric": "VS_Interactions",
        "chart_kind": "bar",
        "x": "Issue",
        "y": "VS_Interactions",
        "group_by": ["Channel", "Issue"],
        "color": "Channel",
        "top_n": 1,
    }

    ranked = chart(**arguments, top_n_within=["Channel"])
    channels = [row["Channel"] for row in ranked["rows"]]
    refused = _error(chart(**arguments, top_n_within=["Name"]))

    assert len(channels) == len(set(channels)) > 1
    assert "must also be in group_by" in refused["message"]


@pytest.mark.unit
def test_repo_skill_copies_match_the_packaged_skills() -> None:
    for name in skill_files.SKILL_NAMES:
        for client_dir in (".agents", ".claude"):
            copy = REPO_ROOT / client_dir / "skills" / name / "SKILL.md"
            assert copy.read_bytes() == skill_files.skill_bytes(name), (
                f"{copy} is stale; run `valuestream install-skills .`"
            )


@pytest.mark.unit
def test_install_skills_writes_each_client_directory_once(tmp_path: Path) -> None:
    written = skill_files.install_skills(tmp_path, ("codex", "agents", "opencode"))

    assert {path.relative_to(tmp_path).parts[0] for path in written} == {".agents", ".opencode"}
    assert len(written) == 2 * len(skill_files.SKILL_NAMES)
    with pytest.raises(ValueError, match="Unknown client"):
        skill_files.install_skills(tmp_path, ("cursor",))


@pytest.mark.unit
def test_metric_list_defaults_to_the_compact_manifest() -> None:
    server = _build(DEMO_WS)
    tool = server._tool_manager.get_tool("metric_list")

    compact = tool.fn()
    full = tool.fn(detail="full", limit=1)

    assert compact["detail"] == "compact"
    assert compact["metrics"], "compact manifest still lists metrics"
    assert "configuration" not in compact["metrics"][0]
    # The full manifest carries the prose and configuration blocks.
    assert "configuration" in full["metrics"][0]
    assert len(json.dumps(compact["metrics"][0])) < len(json.dumps(full["metrics"][0]))


@pytest.mark.unit
def test_metric_list_search_narrows_by_name_and_description() -> None:
    server = _build(DEMO_WS)
    tool = server._tool_manager.get_tool("metric_list")

    everything = tool.fn()
    narrowed = tool.fn(search="engagement")

    assert narrowed["matched_metrics"] < everything["matched_metrics"]
    assert narrowed["metrics"]
    assert all(
        "engagement" in entry["name"].casefold()
        or "engagement" in str(entry.get("description") or "").casefold()
        for entry in narrowed["metrics"]
    )


@pytest.mark.unit
def test_metric_list_restricts_to_one_dashboard_or_processor() -> None:
    server = _build(DEMO_WS)
    tool = server._tool_manager.get_tool("metric_list")
    manifest = server._tool_manager.get_tool("dashboard_list").fn()
    dashboard_id = manifest["dashboards"][0]["id"]
    used = {tile["metric"] for page in manifest["dashboards"][0]["pages"] for tile in page["tiles"]}

    by_dashboard = tool.fn(dashboard=dashboard_id)

    assert {entry["name"] for entry in by_dashboard["metrics"]} <= used

    unknown = tool.fn(dashboard="nope")
    assert _error(unknown)["kind"] == "invalid_request"


@pytest.mark.unit
def test_metric_list_reports_truncation_rather_than_silently_cutting() -> None:
    server = _build(DEMO_WS)
    tool = server._tool_manager.get_tool("metric_list")

    limited = tool.fn(limit=2)

    assert limited["returned_metrics"] == 2
    assert limited["truncated"] is True
    assert limited["matched_metrics"] > 2


@pytest.mark.unit
def test_mcp_has_no_chat_tool_and_does_not_load_llm_settings(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    shutil.copytree(DEMO_WS, workspace)
    # Broken provider configuration must not affect deterministic MCP analytics.
    (workspace / "ai.yaml").write_text("ai: [invalid provider config")
    server = _build(workspace)

    assert "chat" not in _tool_names(server)
    assert _tool_names(server) == BASE_TOOLS
    assert server._tool_manager.get_tool("metric_list").fn()["metrics"]


@pytest.mark.unit
def test_workspace_status_agrees_with_what_a_query_would_do(demo_workspace: Path) -> None:
    server = _build(demo_workspace)

    status = server._tool_manager.get_tool("workspace_status_tool").fn()

    assert status["queryable"] is True
    assert status["processors_ready"] == len(status["processors"])
    assert all(item["state"] == "ready" for item in status["processors"])
    assert "ready" in status["summary"]


@pytest.mark.unit
def test_workspace_status_explains_an_unqueryable_workspace(tmp_path: Path) -> None:
    # A catalog with no aggregates at all is the simplest unready workspace.
    workspace = tmp_path / "ws"
    shutil.copytree(DEMO_WS, workspace)
    server = _build(workspace)

    status = server._tool_manager.get_tool("workspace_status_tool").fn()

    assert status["queryable"] is False
    assert status["processors_ready"] == 0
    assert all(item["state"] != "ready" for item in status["processors"])
    assert all(item["detail"] for item in status["processors"])
    assert "cannot be queried" in status["summary"]


@pytest.mark.unit
def test_tile_query_render_defaults_to_rows_only(demo_workspace: Path) -> None:
    server = _build(demo_workspace)
    dashboard, page, tile = _first_tile_ids(server)

    result = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard, page_id=page, tile_id=tile
    )

    assert isinstance(result, dict)
    assert "render" not in result


@pytest.mark.unit
def test_tile_query_rejects_an_unknown_render_mode(demo_workspace: Path) -> None:
    server = _build(demo_workspace)
    dashboard, page, tile = _first_tile_ids(server)

    result = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard, page_id=page, tile_id=tile, render="gif"
    )

    assert _error(result)["kind"] == "invalid_request"
    assert "none, png, html, html_cdn, spec" in _error(result)["message"]


@pytest.mark.unit
def test_tile_query_html_writes_a_self_contained_file(demo_workspace: Path, tmp_path: Path) -> None:
    # Interactive HTML only helps in a browser, so the response carries a path
    # rather than spending itself on markup the model cannot render. Because it
    # is a file, Plotly is embedded and the page opens offline.
    renders = tmp_path / "renders"
    server = _build(demo_workspace, render_dir=renders)
    dashboard, page, tile = _first_tile_ids(server)

    result = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard, page_id=page, tile_id=tile, render="html"
    )

    assert result["render"]["mode"] == "html"
    assert result["render"]["self_contained"] is True
    written = Path(result["render"]["path"])
    assert written.parent == renders
    assert 'src="https://cdn.plot.ly' not in written.read_text()


@pytest.mark.unit
def test_tile_query_html_cdn_trades_offline_use_for_a_small_file(
    demo_workspace: Path, tmp_path: Path
) -> None:
    renders = tmp_path / "renders"
    server = _build(demo_workspace, render_dir=renders)
    dashboard, page, tile = _first_tile_ids(server)

    embedded = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard, page_id=page, tile_id=tile, render="html"
    )
    cdn = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard, page_id=page, tile_id=tile, render="html_cdn"
    )

    assert cdn["render"]["self_contained"] is False
    assert cdn["render"]["bytes"] < embedded["render"]["bytes"] / 10
    assert 'src="https://cdn.plot.ly' in Path(cdn["render"]["path"]).read_text()


@pytest.mark.unit
def test_render_never_writes_into_the_workspace(demo_workspace: Path, tmp_path: Path) -> None:
    renders = tmp_path / "renders"
    server = _build(demo_workspace, render_dir=renders)
    dashboard, page, tile = _first_tile_ids(server)

    result = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard, page_id=page, tile_id=tile, render="html"
    )

    assert demo_workspace not in Path(result["render"]["path"]).parents


@pytest.mark.unit
def test_render_spec_returns_a_drawable_figure(demo_workspace: Path) -> None:
    server = _build(demo_workspace)
    dashboard, page, tile = _first_tile_ids(server)

    result = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard, page_id=page, tile_id=tile, render="spec"
    )

    assert result["render"]["mode"] == "spec"
    assert set(result["render"]["spec"]) >= {"data", "layout"}


@pytest.mark.unit
def test_render_is_skipped_with_a_reason_when_there_is_nothing_to_plot(
    demo_workspace: Path,
) -> None:
    server = _build(demo_workspace)
    dashboard, page, tile = _first_tile_ids(server)

    result = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard,
        page_id=page,
        tile_id=tile,
        filters={"Channel": "NoSuchChannel"},
        render="spec",
    )

    assert result["render"]["skipped"]


@pytest.mark.unit
def test_png_without_the_viz_extra_is_a_readable_dependency_error(
    demo_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Most installs will not have kaleido, so the missing extra has to reach
    # the client as an instruction rather than as a crash.
    monkeypatch.setattr(render_module, "png_available", lambda: False)
    server = _build(demo_workspace)
    dashboard, page, tile = _first_tile_ids(server)

    result = server._tool_manager.get_tool("tile_query").fn(
        dashboard_id=dashboard, page_id=page, tile_id=tile, render="png"
    )

    assert _error(result)["kind"] == "dependency_missing"
    assert "uv sync --extra viz" in _error(result)["remediation"]
    assert 'render="html"' in _error(result)["message"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sdk_error_results_preserve_remediation_and_error_flag() -> None:
    server = _build(DEMO_WS)
    result = await server.call_tool("metric_query", {"metric": "NoSuchMetric"})
    error = _error(result)
    assert error["kind"] == "invalid_request"
    assert "metric_list" in error["remediation"]
    assert json.loads(result.content[0].text)["error"] == error


@pytest.mark.unit
@pytest.mark.asyncio
async def test_histogram_renders_before_sketch_columns_are_masked(demo_workspace: Path) -> None:
    server = _build(demo_workspace)
    result = await server.call_tool(
        "metric_chart_query",
        {
            "metric": "VS_ResponseTime_Distribution",
            "chart_kind": "histogram",
            "x": "Outcome",
            "y": "VS_ResponseTime_Distribution",
            "group_by": ["Outcome"],
            "chart_fields": {"property": "ResponseTime"},
            "render": "spec",
        },
    )
    wire = result.model_dump(by_alias=True)
    assert wire["isError"] is False
    payload = wire["structuredContent"]
    assert payload["render"]["spec"]["data"]
    assert "ResponseTime_tdigest" in payload["masked_columns"]
    assert "ResponseTime_tdigest" not in payload["columns"]
    json.dumps(payload)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_png_has_image_and_structured_metadata(
    demo_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_server, "figure_png", lambda figure: b"\x89PNG\r\n\x1a\n")
    server = _build(demo_workspace)
    dashboard, page, tile = _first_tile_ids(server)
    result = await server.call_tool(
        "tile_query",
        {
            "dashboard_id": dashboard,
            "page_id": page,
            "tile_id": tile,
            "render": "png",
        },
    )
    wire = result.model_dump(by_alias=True)
    assert wire["isError"] is False
    assert [block["type"] for block in wire["content"]] == ["text", "image"]
    assert wire["content"][1]["mimeType"] == "image/png"
    assert wire["structuredContent"]["render"]["attached"] is True
    assert wire["structuredContent"]["provenance"]


@pytest.mark.unit
@pytest.mark.parametrize("tool_name", ["tile_query", "kpi_query"])
def test_authored_filters_are_reported_as_effective_with_provenance(
    demo_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
) -> None:
    server = _build(demo_workspace)
    dashboard, page, tile_id = _first_tile_ids(server)
    resolve = mcp_server.resolve_tile

    def scoped_tile(*args: Any, **kwargs: Any) -> Any:
        d, p, tile = resolve(*args, **kwargs)
        return d, p, tile.model_copy(update={"filters": {"Channel": "Web"}})

    monkeypatch.setattr(mcp_server, "resolve_tile", scoped_tile)
    result = server._tool_manager.get_tool(tool_name).fn(
        dashboard_id=dashboard,
        page_id=page,
        tile_id=tile_id,
        filters={"Channel": "Email", "NotAColumn": "x"},
    )
    assert result["applied_filters"] == {"Channel": "Web"}
    assert result["overridden_filters"] == {"Channel": "Email"}
    assert result["ignored_filters"] == ["NotAColumn"]
    assert result["freshness"]
    assert result["provenance"]
    for query in result["provenance"]:
        assert query["query"]["filters"] == {"Channel": "Web"}
        assert query["catalog_hash"]
        assert query["computation_hash"]
        assert query["chunk_ids_count"] > 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_metric_pages_have_no_overlap_and_signal_the_end(demo_workspace: Path) -> None:
    server = _build(demo_workspace)
    names: list[str] = []
    offset = 0
    while True:
        result = await server.call_tool("metric_list", {"limit": 5, "offset": offset})
        page = result.model_dump(by_alias=True)["structuredContent"]
        names.extend(metric["name"] for metric in page["metrics"])
        if page["next_offset"] is None:
            assert not page["truncated"]
            break
        assert page["next_offset"] > offset
        offset = page["next_offset"]
    assert len(names) == len(set(names)) == page["matched_metrics"]
    assert names == sorted(names)
    empty = await server.call_tool("metric_list", {"offset": len(names)})
    assert empty.model_dump(by_alias=True)["structuredContent"]["metrics"] == []


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("chart", [False, True])
async def test_query_pagination_preserves_total_count(demo_workspace: Path, chart: bool) -> None:
    server = _build(demo_workspace)
    arguments: dict[str, Any] = {"metric": "VS_Engagement_Rate", "group_by": ["Channel"]}
    tool = "metric_query"
    if chart:
        tool = "metric_chart_query"
        arguments.update(chart_kind="bar", x="Channel", y="VS_Engagement_Rate")
    whole = (await server.call_tool(tool, arguments)).model_dump(by_alias=True)["structuredContent"]
    rows = []
    for offset in range(whole["row_count"]):
        page = (
            await server.call_tool(tool, {**arguments, "limit": 1, "offset": offset})
        ).model_dump(by_alias=True)["structuredContent"]
        assert page["row_count"] == whole["row_count"]
        assert page["returned_rows"] == 1
        assert page["truncated"] == (offset + 1 < whole["row_count"])
        rows.extend(page["rows"])
    assert rows == whole["rows"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_chart_render_draws_the_full_result_not_the_response_page(
    demo_workspace: Path,
) -> None:
    """`limit` bounds the response rows; the rendered chart must still show every row."""
    arguments: dict[str, Any] = {
        "metric": "VS_Engagement_Rate",
        "chart_kind": "bar",
        "x": "Channel",
        "y": "VS_Engagement_Rate",
        "group_by": ["Channel"],
        "render": "spec",
        "limit": 1,
    }
    result = (await _build(demo_workspace).call_tool("metric_chart_query", arguments)).model_dump(
        by_alias=True
    )["structuredContent"]
    assert result["row_count"] > 1
    assert result["returned_rows"] == 1
    assert result["truncated"] is True
    drawn = sum(len(trace.get("x") or []) for trace in result["render"]["spec"]["data"])
    assert drawn == result["row_count"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_tool_schemas_describe_results_constraints_and_side_effects() -> None:
    tools = {
        tool.name: tool.model_dump(by_alias=True) for tool in await _build(DEMO_WS).list_tools()
    }
    for name in ("metric_query", "metric_chart_query", "tile_query"):
        assert {"rows", "row_count", "truncated"} <= set(tools[name]["outputSchema"]["properties"])
        assert tools[name]["inputSchema"]["properties"]["offset"]["minimum"] == 0
    assert (
        tools["metric_query"]["annotations"]["readOnlyHint"] is False
    )  # CSV export writes an artifact
    assert tools["tile_query"]["annotations"]["destructiveHint"] is False
    assert tools["tile_query"]["annotations"]["readOnlyHint"] is False
    assert all(not tool["annotations"]["openWorldHint"] for tool in tools.values())


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", TOOL_CHART_KINDS)
async def test_each_advertised_chart_kind_crosses_the_sdk_boundary(
    demo_workspace: Path,
    kind: str,
) -> None:
    """Cover serialization and rendering, including the sketch/curve branches."""
    metric = "VS_Engagement_Rate"
    args: dict[str, Any] = {
        "chart_kind": kind,
        "x": "Channel",
        "group_by": ["Channel"],
        "render": "spec",
    }
    fields: dict[str, Any] = {}
    if kind in {"roc_curve", "precision_recall_curve", "gain_curve", "lift_curve"}:
        metric = "ih_propensity_scores_roc_auc"
    elif kind == "calibration_curve":
        metric = "VS_FinalPropensity_Calibration"
    elif kind in {"histogram", "boxplot"}:
        metric = "VS_ResponseTime_Distribution"
        fields["property"] = "ResponseTime"
    elif kind == "funnel":
        metric = "VS_Impression_to_Click_Dropoff"
        args.update(x="", group_by=[])
        fields["stages"] = ["Impression_Count", "Clicked_Count", "Conversion_Count"]
    elif kind == "interval":
        metric = "VS_ModelControl_Engagement_Compare"
        fields.update(lower_output="Lift_CI_Low", upper_output="Lift_CI_High")
        args["y"] = "Lift"
    elif kind == "combo":
        fields["secondary_metric"] = "VS_Interactions"
    elif kind in {"treemap", "sankey"}:
        fields["path"] = ["Channel", "Issue"]
    elif kind == "bar_polar":
        fields["theta"] = "Channel"
    elif kind in {"heatmap", "stacked_area"}:
        args["color"] = "Issue"
    elif kind == "kpi_card":
        args.update(x="", group_by=[])
    args.update(metric=metric, chart_fields=fields)
    args.setdefault("y", metric)
    result = (await _build(demo_workspace).call_tool("metric_chart_query", args)).model_dump(
        by_alias=True
    )
    assert result["isError"] is False, result
    assert result["structuredContent"]["render"]["spec"]["data"], kind
