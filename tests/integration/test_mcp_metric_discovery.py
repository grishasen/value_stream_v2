"""Discover action names through catalog roles, then query the advertised shape."""

from pathlib import Path

import pytest
import yaml
from tests.conftest import DEMO_CATALOG, generate_demo_interactions

from valuestream.engine import run_workspace
from valuestream.mcp.server import create_server


@pytest.mark.integration
@pytest.mark.asyncio
async def test_find_action_counts_names_and_rankings(tmp_path: Path) -> None:
    directory = tmp_path / "catalog"
    directory.mkdir()
    pipelines = yaml.safe_load((DEMO_CATALOG / "pipelines.yaml").read_text())
    parts = ["Issue", "Group", "Name"]
    pipelines["sources"][0]["transforms"].append({"kind": "derive_action_id", "parts": parts})
    proc = yaml.safe_load((DEMO_CATALOG / "processors.yaml").read_text())["processors"][0]
    proc["group_by"] = ["PlacementType", "Issue", "Group"]
    proc["states"].update(
        {
            "actions": {"type": "cpc", "source_column": "ActionID"},
            "names": {"type": "topk", "source_column": "Name"},
        }
    )
    grouped = {**proc, "id": "by_name", "group_by": ["PlacementType", "Name"]}
    metrics = {
        "ByName": {"kind": "formula", "processor": "by_name", "expression": {"col": "Count"}},
        "UniqueActions": {
            "kind": "approx_distinct_count",
            "processor": proc["id"],
            "state": "actions",
        },
        "TopActions": {"kind": "topk_items", "processor": proc["id"], "state": "names", "limit": 2},
    }
    files = {
        "pipelines": pipelines,
        "processors": {"catalog_version": 2, "processors": [proc, grouped]},
        "metrics": {"catalog_version": 2, "metrics": metrics},
        "dashboards": {"catalog_version": 2, "dashboards": []},
    }
    for name, payload in files.items():
        (directory / f"{name}.yaml").write_text(yaml.safe_dump(payload))
    server = create_server(tmp_path)
    args = {"field": "Name", "required_filters": ["PlacementType"]}
    listing = await server.call_tool("metric_list", args)
    assert not listing.is_error
    entries = {item["name"]: item for item in listing.structured_content["metrics"]}
    assert entries["UniqueActions"]["distinct_key"] == {"column": "ActionID", "parts": parts}
    assert entries["UniqueActions"]["field_matches"] == {"distinct_key": "count_only"}
    assert entries["ByName"]["field_matches"] == {"group_by": "observed_groups"}
    ranked = entries["TopActions"]
    assert ranked["field_matches"] == {"ranked_item": "top_k"}
    assert ranked["filter_fields"] == proc["group_by"]
    assert ranked["outputs"] == [ranked["ranked_items"]["output"]] == ["TopActions"]
    assert ranked["ranked_items"]["limit"] == 2
    assert ranked["ranked_items"]["field"] == "Name"

    page = await server.call_tool(
        "metric_list", {**args, "field_role": "values", "limit": 1, "offset": 1, "detail": "full"}
    )
    assert page.structured_content["matched_metrics"] == 2
    assert [entry["name"] for entry in page.structured_content["metrics"]] == ["TopActions"]
    unsupported = await server.call_tool(
        "metric_list",
        {**args, "field_role": "ranked_item", "required_filters": ["PlacementType", "Name"]},
    )
    assert unsupported.structured_content["matched_metrics"] == 0
    invalid = await server.call_tool("metric_list", {"field_role": "values"})
    assert invalid.is_error

    generate_demo_interactions(tmp_path / "data", months=(5,), days=(5,))
    run_workspace(tmp_path)
    query = {
        "filters": {"PlacementType": "Leaderboard"},
        "start": "2026-05-01",
        "end": "2026-05-31",
    }
    groups = await server.call_tool(
        "metric_query", {**query, "metric": "ByName", "group_by": ["Name"]}
    )
    assert {row["Name"] for row in groups.structured_content["rows"]} == {
        f"Offer{i}" for i in range(4)
    }
    response = await server.call_tool("metric_query", {**query, "metric": ranked["name"]})
    items = response.structured_content["rows"][0][ranked["ranked_items"]["output"]]
    assert len(items) == 2
    assert all(set(item) == set(ranked["ranked_items"]["item_fields"]) for item in items)
    assert all(item["estimate"] == 6 for item in items)
