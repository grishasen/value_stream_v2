"""Shared catalog authoring boundaries and MCP opt-in contract."""

from __future__ import annotations

import copy
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import yaml
from click.testing import CliRunner
from pydantic import ValidationError

from valuestream.ai import catalog_authoring as authoring
from valuestream.ai.catalog_review import OpenSourceError
from valuestream.ai.catalog_templates import OutcomeRules, TemplateBindings
from valuestream.ai.copilot import _processor_state_source_fields
from valuestream.cli import main
from valuestream.config import model
from valuestream.config.loader import load
from valuestream.mcp.authoring_help import authoring_help, help_call
from valuestream.mcp.server import create_server


@pytest.fixture
def service(tmp_path: Path) -> authoring.CatalogAuthoring:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "sample.csv").write_text(
        "Region,Amount,Secret\nA,10,hidden\nB,20,private\nA,30,hidden\n"
    )
    return authoring.CatalogAuthoring(tmp_path)


@pytest.mark.parametrize("kind", ["csv", "parquet"])
def test_bounded_profile_shares_schema_and_only_selected_examples(
    service: authoring.CatalogAuthoring,
    kind: str,
) -> None:
    if kind == "parquet":
        pl.read_csv(service.workspace / "data/sample.csv").write_parquet(
            service.workspace / "data/sample.parquet"
        )
    profile = service.profile(f"data/sample.{kind}", limit=2, approved_fields=["Region", "Amount"])
    assert profile["sample_rows"] == 2
    assert [row["column"] for row in profile["schema"]] == ["Region", "Amount"]
    assert all("examples" not in row for row in profile["schema"])
    shared = service.profile(
        f"data/sample.{kind}", approved_fields=["Region"], example_fields=["Region"]
    )
    assert shared["schema"][0]["examples"] == ["A", "B"]
    with pytest.raises(ValueError, match="subset"):
        service.profile(
            f"data/sample.{kind}", approved_fields=["Region"], example_fields=["Secret"]
        )
    assert not (service.workspace / "catalog").exists()


def test_empty_workspace_starts_only_with_authoring_and_without_writes(tmp_path: Path) -> None:
    workspace = tmp_path / "absent"
    with pytest.raises(ValueError, match="catalog directory"):
        create_server(workspace)
    server = create_server(workspace, enable_authoring=True)
    tools = {tool.name for tool in server._tool_manager.list_tools()}
    assert {
        "catalog_authoring_help",
        "catalog_draft_apply_operations",
        "catalog_draft_apply_template",
        "sample_profile",
        "catalog_draft_create",
        "catalog_draft_update",
        "catalog_draft_validate",
        "catalog_draft_preview",
        "catalog_draft_apply",
        "catalog_draft_discard",
    } <= tools
    assert not workspace.exists()
    apply = server._tool_manager.get_tool("catalog_draft_apply")
    assert apply.annotations.read_only_hint is False
    assert apply.annotations.destructive_hint is True


def test_daily_template_on_temporal_region_column(service: authoring.CatalogAuthoring) -> None:
    pl.DataFrame({"event_time": [date(2026, 10, 1)], "region": ["A"]}).write_parquet(
        service.workspace / "data/events.parquet"
    )
    draft = service.create("data/events.parquet", source_id="events")
    draft_id = draft["draft_id"]
    fields = TemplateBindings(timestamp="event_time", channel="region")
    for _ in range(2):
        draft = service.apply_template(
            draft_id,
            draft["revision"],
            "daily_rows",
            bindings=fields,
            outcomes=OutcomeRules(),
            timestamp_format=None,
            dashboard_title=None,
        )
    preview = service.preview(**draft["next_call"]["arguments"])
    assert preview["ok"], preview["issues"]
    assert preview["outputs"]["metrics"] == ["events_Rows"]
    (source,) = preview["catalog"]["pipelines"]["sources"]
    assert [step["kind"] for step in source["transforms"]] == ["derive_column", "derive_calendar"]
    (page,) = preview["catalog"]["dashboards"]["dashboards"][0]["pages"]
    lines = [tile for tile in page["tiles"] if tile["chart"] == "line"]
    assert [(tile["id"], tile["color"]) for tile in lines] == [("daily_rows", "region")]
    assert draft["next_call"]["arguments"]["require_descriptions"] is True
    assert all(tile["description"] for tile in page["tiles"])
    assert "region" in lines[0]["description"]
    assert "event_time" in lines[0]["description"]


def test_description_review_rejects_empty_metrics_and_title_only_tiles(
    service: authoring.CatalogAuthoring,
) -> None:
    draft = service.create("data/sample.csv")
    handle = draft["draft_id"]
    metrics = draft["catalog"]["metrics"]
    dashboards = draft["catalog"]["dashboards"]
    metric = metrics["metrics"]["sample_Rows"]
    tile = dashboards["dashboards"][0]["pages"][0]["tiles"][0]
    metric["description"] = "  "
    tile["description"] = "  ROWS "
    sections = {"metrics": metrics, "dashboards": dashboards}
    updated = service.update(handle, sections, draft["revision"])
    prior = service.preview(handle)
    assert prior["ok"]
    review = service.preview(handle, require_descriptions=True, compact=True)
    assert not review["ok"]
    assert review["review_token"] is None
    assert any("sample_Rows" in issue for issue in review["issues"])
    assert any("sample_overview/overview/rows" in issue for issue in review["issues"])
    with pytest.raises(ValueError, match="Preview"):
        service.apply(handle, prior["review_token"])
    metric["description"] = "Count every input row once, including repeat events."
    tile["description"] = "Total source records in the selection across all regions."
    service.update(handle, sections, updated["revision"])
    corrected = service.preview(handle, require_descriptions=True)
    assert corrected["ok"]
    assert corrected["review_token"]


def test_partial_catalog_is_not_silently_bootstrapped(tmp_path: Path) -> None:
    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog/pipelines.yaml").write_text(
        "catalog_version: 2\nworkspace: broken\nsources: []\n"
    )
    with pytest.raises(ValueError, match="missing catalog file"):
        create_server(tmp_path, enable_authoring=True)


def test_revision_review_apply_and_idempotent_receipt(service: authoring.CatalogAuthoring) -> None:
    created = service.create("data/sample.csv")
    draft_id = created["draft_id"]
    assert created["stage"] == "baseline"
    assert "catalog_authoring_help" in created["generation_prompt"]
    assert len(created["generation_prompt"]) < 1000
    legacy = service.create("data/sample.csv", include_studio_prompt=True)
    assert "Processor kind dictionary" in legacy["generation_prompt"]
    for draft in (created, legacy):
        prompt = " ".join(draft["generation_prompt"].split())
        assert "distinguish filters from indexing" in prompt
        assert "Pearson chi2_p_val" in prompt
        assert "z_p_val for explicit Test vs Control" in prompt
    baseline_description = created["catalog"]["metrics"]["metrics"]["sample_Rows"]["description"]
    assert "records" in baseline_description
    assert service.validate(draft_id)["ok"]
    with pytest.raises(ValueError, match="Preview"):
        service.apply(draft_id, "unreviewed")
    reviewed = service.preview(draft_id)
    assert reviewed["changes"]["sources"]["added"] == ["sample"]
    assert reviewed["changes"]["metrics"]["added"] == ["sample_Rows"]
    assert reviewed["changes"]["yaml_diff"]
    receipt = service.apply(draft_id, reviewed["review_token"])
    assert receipt["requires_data_run"]
    assert receipt["ingestion_started"] is False
    assert service.apply(draft_id, reviewed["review_token"]) == receipt
    assert (
        load(service.workspace).metrics.metrics["sample_Rows"].description == baseline_description
    )
    assert not (service.workspace / "aggregates").exists()
    assert not (service.workspace / "meta").exists()
    assert all(
        not isinstance(value, pl.DataFrame) for value in vars(service.drafts[draft_id]).values()
    )


def test_updates_clear_review_and_detect_concurrent_revision(
    service: authoring.CatalogAuthoring,
) -> None:
    created = service.create("data/sample.csv")
    reviewed = service.preview(created["draft_id"])
    metrics = copy.deepcopy(created["catalog"]["metrics"])
    metrics["metrics"]["sample_Rows"]["description"] = "Reviewed row count"
    changed = service.update(created["draft_id"], {"metrics": metrics}, created["revision"])
    assert changed["revision"] != created["revision"]
    with pytest.raises(ValueError, match="revision changed"):
        service.update(created["draft_id"], {"metrics": metrics}, created["revision"])
    with pytest.raises(ValueError, match="Preview"):
        service.apply(created["draft_id"], reviewed["review_token"])


def test_noop_update_also_advances_revision(service: authoring.CatalogAuthoring) -> None:
    created = service.create("data/sample.csv")
    updated = service.update(
        created["draft_id"], {"metrics": created["catalog"]["metrics"]}, created["revision"]
    )
    assert updated["revision"] != created["revision"]


def test_metric_descriptions_survive_replacement_and_review(
    service: authoring.CatalogAuthoring,
) -> None:
    created = service.create("data/sample.csv")
    draft_id = created["draft_id"]
    section = copy.deepcopy(created["catalog"]["metrics"])
    existing = section["metrics"]["sample_Rows"]
    original = existing.pop("description")
    generated_text = "Number of records received from this source."
    section["metrics"]["RecordsReceived"] = {**existing, "description": generated_text}
    update = service.update(draft_id, {"metrics": section}, created["revision"])
    assert update["catalog"]["metrics"]["metrics"]["sample_Rows"]["description"] == original
    assert generated_text in service.preview(draft_id)["changes"]["yaml_diff"]

    edited_text = "Count of records in the source export."
    existing["description"] = ""
    section["metrics"]["RecordsReceived"]["description"] = edited_text
    service.update(draft_id, {"metrics": section}, update["revision"])
    preview = service.preview(draft_id)
    assert edited_text in preview["changes"]["yaml_diff"]
    service.apply(draft_id, preview["review_token"])
    metrics = load(service.workspace).metrics.metrics
    assert metrics["RecordsReceived"].description == edited_text
    assert metrics["sample_Rows"].description == ""
    reopened = service.open_existing("sample")
    assert service.preview(reopened["draft_id"], require_descriptions=True)["ok"]


def test_structurally_invalid_update_leaves_draft_intact(
    service: authoring.CatalogAuthoring,
) -> None:
    created = service.create("data/sample.csv")
    with pytest.raises(ValueError, match="validation"):
        service.update(created["draft_id"], {"metrics": {"bogus": "field"}}, created["revision"])
    preview = service.preview(created["draft_id"])
    assert preview["revision"] == created["revision"]
    assert preview["catalog"] == created["catalog"]


def test_sample_dtype_failure_has_no_values_in_diagnostics(
    service: authoring.CatalogAuthoring,
) -> None:
    created = service.create("data/sample.csv")
    pipelines = copy.deepcopy(created["catalog"]["pipelines"])
    pipelines["sources"][0]["transforms"].append(
        {
            "kind": "cast",
            "columns": {"Secret": "Int64"},
        }
    )
    service.update(created["draft_id"], {"pipelines": pipelines}, created["revision"])
    result = service.validate(created["draft_id"])
    assert not result["ok"]
    assert "hidden" not in str(result["issues"])
    assert "private" not in str(result["issues"])
    assert "Sample execution failed" in result["issues"][0]


def test_reader_changes_cannot_bypass_sample_execution(service: authoring.CatalogAuthoring) -> None:
    created = service.create("data/sample.csv")
    pipelines = copy.deepcopy(created["catalog"]["pipelines"])
    pipelines["sources"][0]["reader"]["separator"] = ";"
    service.update(created["draft_id"], {"pipelines": pipelines}, created["revision"])
    result = service.validate(created["draft_id"])
    assert not result["ok"]
    assert "reader configuration unchanged" in result["issues"][0]


def test_renamed_fields_validate_without_approving_hidden_fields(
    service: authoring.CatalogAuthoring,
) -> None:
    (service.workspace / "data/raw.csv").write_text("pyRegion,pySecret\nA,hidden\nB,private\n")
    created = service.create("data/raw.csv", approved_fields=["pyRegion"])
    pipelines = copy.deepcopy(created["catalog"]["pipelines"])
    pipelines["sources"][0]["transforms"].insert(0, {"kind": "rename_capitalize"})
    processors = copy.deepcopy(created["catalog"]["processors"])
    processors["processors"][0]["group_by"].append("Region")
    changed = service.update(
        created["draft_id"], {"pipelines": pipelines, "processors": processors}, created["revision"]
    )
    assert service.validate(created["draft_id"])["ok"]
    processors["processors"][0]["group_by"].append("Secret")
    service.update(created["draft_id"], {"processors": processors}, changed["revision"])
    invalid = service.validate(created["draft_id"])
    assert not invalid["ok"]
    assert any("Secret" in issue for issue in invalid["issues"])


def test_score_recipe_states_require_runtime_inputs_not_output_names() -> None:
    processor = model.ScoreDistributionProcessor.model_validate(
        {
            "id": "scores",
            "source": "ih",
            "kind": "score_distribution",
            "time": {"property": "", "grain": "summary"},
            "score_properties": [{"column": "Score", "role": "primary"}],
            "outcome": {
                "column": "Outcome",
                "positive_values": ["Clicked"],
                "negative_values": ["Impression"],
            },
            "states": {
                "Count": {"type": "count"},
                "personalization": {
                    "type": "pooled_mean",
                    "recipe": "personalization",
                    "weight": "Count",
                },
                "novelty": {"type": "pooled_mean", "recipe": "novelty", "weight": "Count"},
            },
        }
    )
    fields = _processor_state_source_fields(processor)
    assert fields == {"CustomerID", "Name", "InteractionID"}


def test_adding_source_preserves_existing_catalog_and_guards_inactive_changes(
    service: authoring.CatalogAuthoring,
) -> None:
    first = service.create("data/sample.csv", source_id="first")
    review = service.preview(first["draft_id"])
    service.apply(first["draft_id"], review["review_token"])
    second = service.create("data/sample.csv", source_id="second")
    assert service.validate(second["draft_id"])["ok"]
    processors = copy.deepcopy(second["catalog"]["processors"])
    processors["processors"][0]["description"] = "Unreviewed inactive source change"
    service.update(second["draft_id"], {"processors": processors}, second["revision"])
    result = service.validate(second["draft_id"])
    assert not result["ok"]
    assert any("outside the active" in issue for issue in result["issues"])


def test_mid_write_failure_restores_existing_bytes(
    service: authoring.CatalogAuthoring, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = service.create("data/sample.csv", source_id="first")
    review = service.preview(first["draft_id"])
    service.apply(first["draft_id"], review["review_token"])
    second = service.create("data/sample.csv", source_id="second")
    review = service.preview(second["draft_id"])
    paths = [service.workspace / "catalog" / name for name in authoring.CATALOG_FILENAMES]
    originals = {path: path.read_bytes() for path in paths}
    writer = authoring.write_yaml

    def fail_metrics(path: Path, payload: dict[str, Any]) -> None:
        if path.name == "metrics.yaml":
            raise OSError("injected disk write failure")
        writer(path, payload)

    monkeypatch.setattr(authoring, "write_yaml", fail_metrics)
    with pytest.raises(OSError, match="injected"):
        service.apply(second["draft_id"], review["review_token"])
    assert {path: path.read_bytes() for path in paths} == originals
    assert len(load(service.workspace).pipelines.sources) == 1


def test_invalid_proposal_is_editable_but_never_gets_an_apply_token(
    service: authoring.CatalogAuthoring,
) -> None:
    created = service.create("data/sample.csv", approved_fields=["Region"])
    processors = copy.deepcopy(created["catalog"]["processors"])
    processors["processors"][0]["group_by"].append("Secret")
    changed = service.update(created["draft_id"], {"processors": processors}, created["revision"])
    assert changed["catalog"]["processors"] == processors
    validation = service.validate(created["draft_id"])
    assert not validation["ok"]
    assert any("Secret" in issue for issue in validation["issues"])
    assert service.preview(created["draft_id"])["review_token"] is None
    assert not (service.workspace / "catalog").exists()


@pytest.mark.parametrize("changed", ["sample", "catalog", "ai"])
def test_stale_inputs_prevent_apply(service: authoring.CatalogAuthoring, changed: str) -> None:
    created = service.create("data/sample.csv")
    reviewed = service.preview(created["draft_id"])
    if changed == "sample":
        (service.workspace / "data/sample.csv").write_text("Region\nChanged\n")
    elif changed == "catalog":
        (service.workspace / "catalog").mkdir()
        (service.workspace / "catalog/metrics.yaml").write_text("external change")
    else:
        (service.workspace / "ai.yaml").write_text("ai: {}\n")
    with pytest.raises(ValueError, match="changed"):
        service.apply(created["draft_id"], reviewed["review_token"])
    assert not (service.workspace / "catalog/pipelines.yaml").exists()


def test_apply_rolls_back_every_catalog_and_ai_file(
    service: authoring.CatalogAuthoring, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = service.create("data/sample.csv")
    draft = copy.deepcopy(created["catalog"])
    draft["chat_with_data"] = {"agent_prompt": "Use counts"}
    ai_path = service.workspace / "ai.yaml"
    ai_path.write_text("ai:\n  llm:\n    model: unchanged\n")
    original = ai_path.read_bytes()

    def fail_written(*args: Any, **kwargs: Any) -> None:
        raise ValueError("injected post-write failure")

    with pytest.raises(ValueError, match="injected"):
        authoring.apply_catalog_draft(service.workspace, draft, validate_written=fail_written)
    assert ai_path.read_bytes() == original
    assert not any(
        (service.workspace / "catalog" / filename).exists()
        for filename in authoring.CATALOG_FILENAMES
    )


def test_sample_and_configuration_paths_cannot_escape_workspace(
    service: authoring.CatalogAuthoring, tmp_path: Path
) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside.csv"
    outside.write_text("Region\nA\n")
    (tmp_path / "data/link.csv").symlink_to(outside)
    for name in (str(outside), "../outside.csv", "data/link.csv"):
        with pytest.raises(ValueError, match="inside"):
            service.profile(name)
    created = service.create("data/sample.csv")
    reviewed = service.preview(created["draft_id"])
    destination = tmp_path.parent / f"{tmp_path.name}-catalog"
    destination.mkdir()
    (tmp_path / "catalog").symlink_to(destination)
    with pytest.raises(ValueError, match="inside"):
        service.apply(created["draft_id"], reviewed["review_token"])
    assert not list(destination.iterdir())


def test_drafts_are_bounded_expire_and_can_be_discarded(
    service: authoring.CatalogAuthoring, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(authoring, "MAX_DRAFTS", 1)
    created = service.create("data/sample.csv")
    with pytest.raises(ValueError, match="Too many"):
        service.create("data/sample.csv")
    assert service.discard(created["draft_id"])["discarded"]
    expired = service.create("data/sample.csv")
    service.drafts[expired["draft_id"]].created_at -= authoring.DRAFT_TTL_SECONDS + 1
    with pytest.raises(ValueError, match="expired"):
        service.validate(expired["draft_id"])


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_cli_passes_authoring_flag_for_missing_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    captured: dict[str, Any] = {}

    def run(path: str, **options: Any) -> None:
        captured.update(path=path, **options)

    monkeypatch.setattr("valuestream.cli.run_mcp_stdio", run)
    monkeypatch.setattr("valuestream.mcp.http.run_http", run)
    result = CliRunner().invoke(
        main,
        ["serve-mcp", str(tmp_path / "missing"), "--transport", transport, "--enable-authoring"],
    )
    assert result.exit_code == 0, result.output
    assert captured["enable_authoring"] is True


def test_authoring_help_resolves_live_schema_references_and_repair_paths() -> None:
    help_result = authoring_help("processor", "binary_outcome")
    outcome = help_result["schema"]["properties"]["outcome"]["$ref"].split("/")[-1]
    nested = authoring_help("processor", "binary_outcome", definition=outcome)
    assert "positive_values" in nested["schema"]["required"]
    with pytest.raises(ValidationError) as error:
        model.Dashboards.model_validate(
            {
                "catalog_version": 2,
                "dashboards": [
                    {
                        "id": "report",
                        "title": "Report",
                        "pages": [
                            {
                                "id": "page",
                                "title": "Page",
                                "tiles": [
                                    {
                                        "id": "trend",
                                        "title": "Trend",
                                        "metric": "CTR",
                                        "chart": "line",
                                    },
                                ],
                            },
                        ],
                    }
                ],
            }
        )
    assert help_call(error.value)["arguments"] == {"topic": "chart", "name": "line"}
    assert help_call("Unknown operation 'mistyped'; expected one of: install_recipe")[
        "arguments"
    ] == {"topic": "operation"}
    assert "model_quality.roc_auc" in authoring_help("recipe")["names"]
    assert authoring_help("expression", "safe_div")["forms"]


def test_batch_error_preserves_review_and_success_invalidates_it(
    service: authoring.CatalogAuthoring,
) -> None:
    created = service.create("data/sample.csv")
    draft_id = created["draft_id"]
    reviewed = service.preview(draft_id)
    metric = {
        **created["catalog"]["metrics"]["metrics"]["sample_Rows"],
        "description": "Rows counted",
    }
    edit = {"op": "set_metric", "name": "sample_Rows", "metric": metric}
    with pytest.raises(ValueError, match="Unknown operation"):
        service.apply_operations(draft_id, [edit, {"op": "unknown"}], reviewed["revision"])
    assert service.drafts[draft_id].review_token == reviewed["review_token"]
    result = service.apply_operations(draft_id, [edit], reviewed["revision"])
    assert "catalog" not in result
    assert service.drafts[draft_id].payload["metrics"]["metrics"]["sample_Rows"] == metric
    with pytest.raises(ValueError, match="revision changed"):
        service.apply_operations(draft_id, [edit], reviewed["revision"])
    with pytest.raises(ValueError, match="Preview"):
        service.apply(draft_id, reviewed["review_token"])


def test_foreign_operation_returns_owner_and_preserves_review(
    service: authoring.CatalogAuthoring,
) -> None:
    first = service.create("data/sample.csv", source_id="first")
    review = service.preview(first["draft_id"])
    service.apply(first["draft_id"], review["review_token"])
    other = service.create("data/sample.csv", source_id="second")
    review = service.preview(other["draft_id"])
    foreign = {
        **first["catalog"]["metrics"]["metrics"]["first_Rows"],
        "description": "wrong source",
    }
    with pytest.raises(OpenSourceError, match="metric 'first_Rows' belongs to first") as caught:
        service.apply_operations(
            other["draft_id"],
            [{"op": "set_metric", "name": "first_Rows", "metric": foreign}],
            other["revision"],
        )
    assert caught.value.next_call == {
        "tool": "catalog_draft_open",
        "arguments": {"source_id": "first"},
    }
    assert service.validate(other["draft_id"])["revision"] == other["revision"]
    assert service.apply(other["draft_id"], review["review_token"])["applied"]


def test_open_binds_wildcard_sample_and_honors_csv_reader(
    service: authoring.CatalogAuthoring,
) -> None:
    draft = service.create("data/sample.csv", source_id="events")
    service.apply(draft["draft_id"], service.preview(draft["draft_id"])["review_token"])
    root = service.workspace
    pipelines = root / "catalog/pipelines.yaml"
    payload = yaml.safe_load(pipelines.read_text())
    (source,) = payload["sources"]
    source["reader"].update({"file_pattern": "batch-*.csv", "separator": "|"})
    pipelines.write_text(yaml.safe_dump(payload))
    (root / "data/batch-1.csv").write_text("region|value\nA|1\nB|2\n")
    with pytest.raises(ValueError, match="Pass sample_path"):
        service.open_existing("events")
    with pytest.raises(ValueError, match="must match"):
        service.open_existing("events", sample_path="data/sample.csv")
    (root / "data/batch-[1].csv").write_text("literal|id\nY|4\n")
    literal = service.open_existing("events", sample_path="data/batch-[1].csv", limit=1)
    assert literal["approved_fields"] == ["literal", "id"]
    opened = service.open_existing("events", sample_path="data/batch-1.csv", limit=1)
    assert opened["approved_fields"] == ["region", "value"]
    assert opened["profile"]["sample_rows"] == 1
    token = service.preview(opened["draft_id"])["review_token"]
    assert token
    (root / "data/batch-1.csv").write_text("region|value\nC|100\n")
    with pytest.raises(ValueError, match="Sample changed"):
        service.apply(opened["draft_id"], token)
