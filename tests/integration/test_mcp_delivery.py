"""Regressions for delivering a metric table and replaying its exact breakdown."""

from __future__ import annotations

import csv
import io
import json
import shutil
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from tests.conftest import DEMO_CATALOG, generate_demo_interactions
from tests.integration.test_phase3_pipeline import _write_catalog, _write_data

from valuestream.engine import run_workspace
from valuestream.mcp.server import create_server


async def _call(server: Any, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await server.call_tool(tool, arguments)
    assert not result.is_error, result.content
    assert isinstance(result.structured_content, dict)
    return result.structured_content


@pytest.mark.integration
@pytest.mark.asyncio
async def test_csv_delivery_and_exact_chart_replay(tmp_path: Path) -> None:
    shutil.copytree(DEMO_CATALOG, tmp_path / "catalog")
    for path in generate_demo_interactions(tmp_path / "data", months=(1, 2, 3)):
        raw = pl.read_parquet(path).with_columns(
            pl.col("Name").replace({"Offer0": "", "Offer1": "Bayesian NC", "Offer2": "BayesianNC"})
        )
        raw.write_parquet(path)
    run_workspace(tmp_path)
    server = create_server(tmp_path, render_dir=tmp_path / "exports")
    metric = "VS_Engagement_Rate"
    dimensions = ["Channel", "Issue", "Name", "Treatment"]
    query = {
        "metric": metric,
        "group_by": dimensions,
        "grain": "monthly",
        "start": "2026-01-01",
        "end": "2026-03-31",
        "order_by": ["Month", *dimensions],
    }
    whole = await _call(server, "metric_query", **query, limit=500)
    csv_page = await _call(server, "metric_query", **query, format="csv", offset=2)
    assert len(whole["rows"]) == csv_page["export"]["exported_rows"] == csv_page["row_count"] > 10
    assert csv_page["rows"] == whole["rows"][2:12]
    resource = await server.read_resource(csv_page["export"]["uri"])
    content = resource[0]
    assert content.mime_type == "text/csv"
    delivered = list(csv.DictReader(io.StringIO(content.content)))
    assert {"", "Bayesian NC", "BayesianNC"} <= {r["Name"] for r in delivered}
    assert [{**row, metric: float(row[metric])} for row in delivered] == whole["rows"]

    chart = {
        "query_spec": csv_page["query_spec"],
        "chart_kind": "line",
        "x": "Month",
        "y": metric,
        "color": "Channel",
        "facet_col": "Issue",
        "render": "spec",
    }
    missing = await server.call_tool("metric_chart_query", chart)
    assert missing.is_error
    assert "Name, Treatment" in missing.structured_content["error"]["message"]
    conflict = await server.call_tool("metric_chart_query", {**chart, "group_by": ["Channel"]})
    assert conflict.is_error
    plotted = await _call(
        server,
        "metric_chart_query",
        **chart,
        chart_fields={"facet_row": "Treatment", "line_dash": "Name"},
        limit=500,
    )
    assert plotted["rows"] == whole["rows"]
    for field in ("workspace", "catalog_hash", "source_id", "processor_id"):
        assert plotted["provenance"][field] == whole["provenance"][field]
    assert whole["provenance"]["workspace"] == "demo"
    traces = plotted["render"]["spec"]["data"]
    assert all(trace["type"] == "scatter" and "lines" in trace["mode"] for trace in traces)
    assert sum(len(trace["x"]) for trace in traces) == len(delivered)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_ranked_pages_and_implicit_time_partitions(demo_workspace: Path) -> None:
    server = create_server(demo_workspace)
    metric = "VS_Interactions"
    args = {
        "metric": metric,
        "group_by": ["Channel", "Issue"],
        "top_n": 1,
        "top_n_within": ["Channel"],
    }
    expected = [
        {"Channel": name, "Issue": "Cards", metric: 32} for name in ("Email", "Mobile", "Web")
    ]
    for offset, row in enumerate(expected):
        page = await _call(server, "metric_query", **args, offset=offset, limit=1)
        assert page["rows"] == [row]
    invalid = await server.call_tool("metric_query", {**args, "top_n_within": [metric]})
    assert invalid.is_error
    daily = {
        "metric": metric,
        "grain": "daily",
        "group_by": ["Channel"],
        "top_n": 1,
        "top_n_within": ["Day"],
    }
    ranked = await _call(server, "metric_query", **daily)
    chart = await _call(
        server, "metric_chart_query", **daily, chart_kind="bar", x="Channel", y=metric
    )
    assert ranked["rows"] == chart["rows"]
    assert len(ranked["rows"]) == len({row["Day"] for row in ranked["rows"]}) > 1

    calendar = {**daily, "group_by": ["Channel", "Month"], "top_n_within": ["Month"]}
    monthly_winners = await _call(server, "metric_query", **calendar)
    monthly_chart = await _call(
        server, "metric_chart_query", **calendar, chart_kind="bar", x="Channel", y=metric
    )
    assert monthly_chart["rows"] == monthly_winners["rows"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_zero_and_empty_shares_and_total_curves(demo_workspace: Path, tmp_path: Path) -> None:
    server = create_server(demo_workspace, render_dir=tmp_path)
    metric = "VS_Positive_Outcomes"
    for name in ("Offer0", "no such offer"):
        page = await _call(
            server,
            "metric_query",
            metric=metric,
            group_by=["Channel"],
            filters={"Name": name},
            share_of_total=True,
        )
        assert f"{metric}_share" in page["columns"]
        if name == "Offer0":
            assert page["total"][metric] == 0
            assert page["rows"]
            assert all(row[f"{metric}_share"] is None for row in page["rows"])
        else:
            assert page["rows"] == []

    auc = {"metric": "ih_propensity_scores_roc_auc", "include_curves": True}
    total = await _call(server, "metric_query", **auc)
    grouped = await _call(
        server, "metric_query", **auc, group_by=["Channel"], include_total=True, format="csv"
    )
    assert grouped["total"] == total["rows"][0]
    assert grouped["total"]["tpr"]
    resource = await server.read_resource(grouped["export"]["uri"])
    records = list(csv.DictReader(io.StringIO(resource[0].content)))
    assert json.loads(records[0]["tpr"]) == grouped["rows"][0]["tpr"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_replay_preserves_filters_comparison_and_ranking(demo_workspace: Path) -> None:
    server = create_server(demo_workspace)
    metric = "VS_Interactions"
    page = await _call(
        server,
        "metric_query",
        metric=metric,
        group_by=["Channel"],
        grain="monthly",
        filters={"Issue": {"op": "in", "values": ["Cards"]}},
        start="2026-01-01",
        end="2026-03-31",
        having={metric: {"op": ">", "value": 0}},
        compare="prior_period",
        top_n=2,
        top_n_by=metric,
        top_n_within=["Month"],
        order_by=["-Month", "Channel"],
        share_of_total=True,
        limit=1,
    )
    spec = page["query_spec"]
    whole = await _call(server, "metric_query", **spec)
    chart = await _call(
        server,
        "metric_chart_query",
        query_spec=spec,
        chart_kind="line",
        x="Month",
        y=f"{metric}_share",
        color="Channel",
        render="spec",
    )
    assert chart["rows"] == whole["rows"]
    assert chart["total"] == whole["total"]
    assert chart["chart"]["y"] == f"{metric}_share"
    assert len(chart["rows"]) == 6
    assert f"{metric}_delta" in chart["columns"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_entity_summary_rejects_scalar_total(tmp_path: Path) -> None:
    _write_catalog(tmp_path)
    _write_data(tmp_path)
    run_workspace(tmp_path)
    server = create_server(tmp_path)
    args = {"metric": "LifecycleSummary"}
    result = await _call(server, "metric_query", **args)
    assert result["row_count"] > 1
    assert "no scalar total" in result["rollup"]
    listing = await _call(server, "metric_list", search="LifecycleSummary")
    assert listing["metrics"][0]["supports_total"] is False
    for filters in ({}, {"CustomerID": "c1"}):
        error = await server.call_tool(
            "metric_query", {**args, "filters": filters, "include_total": True}
        )
        assert error.is_error
        assert "no scalar total" in error.structured_content["error"]["message"]
