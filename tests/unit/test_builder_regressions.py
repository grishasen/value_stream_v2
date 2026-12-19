"""Builder navigation, recovery and reviewed writes on isolated demo catalogs."""

import shutil
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import polars as pl
import pytest
import yaml
from streamlit.testing.v1 import AppTest

from valuestream.ai.settings import write_chat_with_data_config
from valuestream.config import model
from valuestream.config.canonical import source_computation_hash
from valuestream.config.loader import load
from valuestream.engine.runner import run_workspace
from valuestream.query.executor import query_metric
from valuestream.recipes.kpi import instantiate_metric, load_builtin_kpi_recipes
from valuestream.ui import builder
from valuestream.ui.context import load_context
from valuestream.ui.views import config_builder, reports

pytestmark = pytest.mark.unit
RATE = "VS_Engagement_Rate"


@pytest.fixture
def ws(tmp_path):
    shutil.copytree(
        Path(__file__).resolve().parents[2] / "examples/demo/catalog", tmp_path / "catalog"
    )
    return tmp_path


def page(workspace: str):
    from valuestream.ui.context import load_context  # noqa: PLC0415
    from valuestream.ui.views.config_builder import _builder_steps  # noqa: PLC0415

    _builder_steps(load_context(workspace))


def start(ws, function=page):
    return AppTest.from_function(function, kwargs={"workspace": str(ws)}, default_timeout=15).run()


def control(app, kind, label):
    return next(item for item in getattr(app, kind) if item.label == label)


def button(app, label):
    control(app, "button", label).click().run()


def jump(app, name):
    control(app, "selectbox", "Jump to step").set_value(name).run()


def metric_editor(ws):
    app = start(ws)
    jump(app, "Metrics")
    button(app, "Edit Existing Metric")
    assert control(app, "selectbox", "Metric").value == RATE
    return app


def test_settings_preserve_theme(ws):
    theme = load(ws).dashboards.theme
    assert theme
    app = start(ws)
    jump(app, "Settings")
    jump(app, "Workspace Health")
    jump(app, "Settings")
    assert all(b.label != "Apply to workspace" for b in app.button)
    control(app, "text_input", "Workspace Name").set_value("Renamed").run()
    button(app, "Apply to workspace")
    assert load(ws).dashboards.theme == theme


def test_chat_preserves_prompt(ws):
    write_chat_with_data_config(ws, agent_prompt="Custom audit guidance")
    app = start(ws)
    jump(app, "Chat Review")
    jump(app, "Workspace Health")
    jump(app, "Chat Review")
    assert control(app, "text_area", "Agent Prompt").value == "Custom audit guidance"
    assert all(b.label != "Apply to workspace" for b in app.button)
    chat = yaml.safe_load((ws / "ai.yaml").read_text())["chat_with_data"]
    assert chat["agent_prompt"] == "Custom audit guidance"


@pytest.mark.parametrize("first_input_before_write", [True, False])
def test_concurrent_edit(ws, first_input_before_write):
    app = metric_editor(ws)
    if first_input_before_write:
        control(app, "text_input", "Metric Label").set_value("Label A").run()
    other = builder.metric_to_dict(load(ws).metrics.metrics[RATE])
    other["description"] = "Updated by B"
    with builder.validated_catalog_transaction(ws):
        builder.write_metric_definition(ws, RATE, other)
    if first_input_before_write:
        button(app, "Apply to workspace")
    else:
        control(app, "text_input", "Metric Label").set_value("Label A").run()
    assert not app.exception
    assert all(b.label != "Apply to workspace" for b in app.button)
    assert load(ws).metrics.metrics[RATE].description == "Updated by B"
    assert control(app, "text_input", "Metric Label").value == "Label A"
    assert any("Updated by B" in code.value and "Label A" in code.value for code in app.code)
    button(app, "Discard draft")
    assert control(app, "text_area", "Description").value == "Updated by B"


def delete_dialog(workspace: str):
    from pathlib import Path  # noqa: PLC0415

    import streamlit as st  # noqa: PLC0415

    from valuestream.config.loader import load  # noqa: PLC0415
    from valuestream.ui.views.config_builder import _delete_metric_dialog  # noqa: PLC0415

    if "base" not in st.session_state:
        st.session_state.base = load(workspace)
    _delete_metric_dialog(Path(workspace), st.session_state.base, "VS_Engagement_Rate")


def test_stale_cascade(ws):
    app = start(ws, delete_dialog)
    for check in app.checkbox:
        check.check()
    app.run()
    assert not control(app, "button", "Delete metric and tiles").disabled
    assert all("unseen" not in x.value for x in app.code)
    with builder.validated_catalog_transaction(ws):
        builder.write_tile_definition(
            ws,
            dashboard_id="second",
            dashboard_title="Second",
            page_id="extra",
            page_title="Extra",
            tile={"id": "unseen", "title": "Unseen", "metric": RATE, "chart": "line", "x": "Day"},
        )
    button(app, "Delete metric and tiles")
    assert not app.exception
    assert any("catalog changed" in error.value for error in app.error)
    assert "unseen" in (ws / "catalog/dashboards.yaml").read_text()


@pytest.mark.parametrize(
    ("step", "kind", "label"),
    [
        ("Sources", "text_area", "Description"),
        ("Processors", "text_input", "Description"),
        ("Metrics", "text_input", "Metric Label"),
    ],
)
def test_restore(ws, step, kind, label):
    app = start(ws)
    jump(app, step)
    if step == "Metrics":
        button(app, "Edit Existing Metric")
    control(app, kind, label).set_value("Draft edit").run()
    jump(app, "Workspace Health")
    if step == "Metrics":
        app = start(ws)
        button(app, "Restore checkpoint")
    jump(app, step)
    if step == "Metrics":
        button(app, "Edit Existing Metric")
    button(app, "Restore draft")
    assert not app.exception
    assert control(app, kind, label).value == "Draft edit"


def test_formula_return(ws):
    app = metric_editor(ws)
    before = control(app, "text_area", "Expression YAML").value
    assert before
    jump(app, "Export current workspace")
    jump(app, "Metrics")
    assert control(app, "text_area", "Expression YAML").value == before


def test_preserve_invalid_edit(ws):
    app = metric_editor(ws)
    control(app, "text_area", "Expression YAML").set_value("{bad").run()
    assert not (ws / "meta/config_builder_checkpoint.json").exists()
    jump(app, "Workspace Health")
    jump(app, "Metrics")
    if any(b.label == "Restore draft" for b in app.button):
        button(app, "Restore draft")
    assert control(app, "text_area", "Expression YAML").value == "{bad"
    assert all(b.label != "Apply to workspace" or b.disabled for b in app.button)
    control(app, "text_area", "Expression YAML").set_value("col: Count").run()
    button(app, "Apply to workspace")
    assert builder.metric_to_dict(load(ws).metrics.metrics[RATE])["expression"] == {"col": "Count"}


def test_recipe_label(ws):
    definition = instantiate_metric(
        next(r for r in load_builtin_kpi_recipes().recipes if r.id == "engagement.engagement_rate"),
        load(ws).processors.processors[0],
        RATE,
        {"positives": "Positives", "negatives": "Negatives"},
    )
    with builder.validated_catalog_transaction(ws):
        builder.write_metric_definition(ws, RATE, definition)
    before = load(ws).metrics.metrics[RATE].recipe
    assert before
    app = metric_editor(ws)
    control(app, "text_input", "Metric Label").set_value("Label A").run()
    button(app, "Apply to workspace")
    assert load(ws).metrics.metrics[RATE].recipe == before
    control(app, "text_area", "Expression YAML").set_value("col: Count").run()
    button(app, "Apply to workspace")
    assert load(ws).metrics.metrics[RATE].recipe is None


def test_checkpoint_ownership(ws):
    a, b = metric_editor(ws), metric_editor(ws)
    control(a, "text_input", "Metric Label").set_value("New A").run()
    control(b, "text_input", "Metric Label").set_value("New B").run()
    path = ws / "meta/config_builder_checkpoint.json"
    assert "New B" in path.read_text()
    recovery = start(ws)
    assert len(control(recovery, "selectbox", "Recovery copy").options) == 2
    assert any(
        "New A" in item.read_text() for item in path.parent.glob("config_builder_checkpoint.*.json")
    )
    button(a, "Discard draft")
    assert path.is_file()
    assert "New B" in path.read_text()


def test_restore_displaced_checkpoint(ws):
    a, b = metric_editor(ws), metric_editor(ws)
    control(a, "text_input", "Metric Label").set_value("New A").run()
    control(b, "text_input", "Metric Label").set_value("New B").run()
    recovery = start(ws)
    control(recovery, "selectbox", "Recovery copy").set_value(1).run()
    button(recovery, "Restore checkpoint")
    jump(recovery, "Metrics")
    button(recovery, "Edit Existing Metric")
    button(recovery, "Restore draft")
    assert not recovery.exception
    assert control(recovery, "text_input", "Metric Label").value == "New A"


def test_edit_while_recovery_is_pending(ws):
    a = metric_editor(ws)
    control(a, "text_input", "Metric Label").set_value("First tab").run()
    b = metric_editor(ws)
    control(b, "text_input", "Metric Label").set_value("Second tab").run()
    b.run()
    assert all(button.label != "Restore checkpoint" for button in b.button)
    assert len(control(start(ws), "selectbox", "Recovery copy").options) == 2


def _sample_file(sample):
    pl.DataFrame(
        {
            "OutcomeTime": ["20260101T100000.000 GMT"],
            "DecisionTime": ["20260101T100000.000 GMT"],
            "CustomerID": ["ID"],
            "Channel": ["A"],
            "Outcome": ["Clicked"],
            "ExtraField": [42],
        }
    ).write_parquet(sample)


def test_reload_failure(ws):
    (ws / "data").mkdir()
    sample = ws / "data/data_1234567.parquet"
    _sample_file(sample)
    app = start(ws)
    button(app, "Load sample")
    assert any("Using 6 observed fields" in x.value for x in app.success)
    sample.rename(ws / "sample.off")
    button(app, "Reload sample")
    assert any("No sample-backed fields" in x.value for x in app.caption)
    app.run()
    assert not any("Using 6 observed fields" in x.value for x in app.success)
    assert not app.session_state["vs_observed_source_columns"]
    (ws / "sample.off").rename(sample)
    button(app, "Load sample")
    assert any("Using 6 observed fields" in x.value for x in app.success)
    pl.DataFrame({"Replacement": [1]}).write_parquet(sample)
    app.run()
    assert not app.session_state["vs_observed_source_columns"]
    assert any("No sample-backed fields" in x.value for x in app.caption)


def studio_settings(workspace: str):
    import streamlit as st  # noqa: PLC0415

    from valuestream.ui.context import load_context  # noqa: PLC0415
    from valuestream.ui.views.ai_config_studio import _draft_from_catalog, _settings_review  # noqa: PLC0415

    if "ai_studio_draft" not in st.session_state:
        st.session_state.ai_studio_draft = _draft_from_catalog(load_context(workspace))
    if st.checkbox("Review", value=True):
        _settings_review()


def test_studio_settings(ws):
    app = start(ws, studio_settings)
    assert control(app, "text_area", "Theme YAML").value
    app.checkbox[0].uncheck().run()
    app.checkbox[0].check().run()
    button(app, "Update Settings In Draft")
    assert app.session_state["ai_studio_draft"]["dashboards"]["theme"] == load(ws).dashboards.theme


def test_missing_processor_repair(ws):
    original = builder.metric_to_dict(load(ws).metrics.metrics[RATE])
    original["processor"] = "lost"
    builder.write_metric_definition(ws, RATE, original)
    app = start(ws)
    assert any("unknown processor 'lost'" in e.value for e in app.error)
    jump(app, "Metrics")
    button(app, "Edit Existing Metric")
    options = control(app, "selectbox", "Metric").options
    assert any("Repair" in item and RATE in item for item in options)
    control(app, "selectbox", "Metric").set_value(RATE).run()
    control(app, "selectbox", f"Replacement processor for {RATE}").set_value("ih_engagement").run()
    button(app, "Apply to workspace")
    assert not app.exception
    original["processor"] = "ih_engagement"
    assert builder.metric_to_dict(load(ws).metrics.metrics[RATE]) == original
    builder.require_valid_workspace(ws)


def test_processor_repair_requires_every_missing_binding(ws):
    original = load(ws)
    names = (RATE, "VS_Interactions")
    for name in names:
        definition = builder.metric_to_dict(original.metrics.metrics[name])
        builder.write_metric_definition(ws, name, {**definition, "processor": "lost"})
    app = start(ws)
    jump(app, "Metrics")
    button(app, "Edit Existing Metric")
    control(app, "selectbox", "Metric").set_value(RATE).run()
    control(app, "selectbox", f"Replacement processor for {RATE}").set_value("ih_engagement").run()
    assert all(button.label != "Apply to workspace" for button in app.button)
    assert all(load(ws).metrics.metrics[name].processor == "lost" for name in names)
    control(app, "selectbox", "Replacement processor for VS_Interactions").set_value(
        "ih_engagement"
    ).run()
    button(app, "Apply to workspace")
    assert not app.exception
    assert load(ws).metrics == original.metrics


@pytest.mark.parametrize(
    ("delete", "target"),
    [(builder.delete_source_cascade, "ih"), (builder.delete_processor_cascade, "ih_engagement")],
)
def test_cascade_rechecks_reviewed_catalog(ws, delete, target):
    reviewed = load(ws)
    edited = builder.metric_to_dict(reviewed.metrics.metrics[RATE])
    edited["description"] = "New version"
    with builder.validated_catalog_transaction(ws):
        builder.write_metric_definition(ws, RATE, edited)
    with pytest.raises(ValueError, match="catalog changed"):
        delete(ws, target, reviewed_catalog=reviewed)
    assert load(ws).metrics.metrics[RATE].description == "New version"


@pytest.mark.parametrize("create", [True, False])
def test_metric_conflict_under_lock(ws, create):
    before = builder.metric_to_dict(load(ws).metrics.metrics[RATE])
    status = builder.builder_draft_status("metric:rate", before, {})
    with builder.validated_catalog_transaction(ws):
        builder.write_metric_definition(ws, RATE, {**before, "description": "changed"})
    with (
        pytest.raises(ValueError, match=r"already exists|changed since editing"),
        builder.validated_catalog_transaction(ws),
    ):
        builder.require_metric_baseline(ws, RATE, None if create else status.baseline_hash)


def test_restoring_legacy_widget_snapshot_ignores_actions():
    state: dict = {
        builder.BUILDER_DRAFTS_KEY: {
            "metric:rate": {
                "widget_state": {
                    "builder_metric_mode_button_create_metric": False,
                    "builder_metric_label_edit_rate": "Edited label",
                }
            }
        }
    }
    assert builder.restore_builder_draft(state, "metric:rate")
    assert "builder_metric_mode_button_create_metric" not in state
    assert state["builder_metric_label_edit_rate"] == "Edited label"


def test_repair_incompatible_reference_cannot_apply(ws):
    original = builder.metric_to_dict(load(ws).metrics.metrics[RATE])
    builder.write_metric_definition(ws, RATE, {**original, "processor": "missing"})
    app = start(ws)
    jump(app, "Metrics")
    button(app, "Edit Existing Metric")
    control(app, "selectbox", "Metric").set_value(RATE).run()
    replacement = control(app, "selectbox", f"Replacement processor for {RATE}")
    assert replacement.value is None
    replacement.set_value("ih_response_time").run()
    assert not app.exception
    assert app.error
    assert all(b.label != "Apply to workspace" for b in app.button)
    assert load(ws).metrics.metrics[RATE].processor == "missing"


def test_duplicate_metric_labels_are_searchable_by_id(ws):
    twin = builder.metric_to_dict(load(ws).metrics.metrics[RATE])
    twin["display"] = {**twin.get("display", {}), "label": "Доля откликов"}
    with builder.validated_catalog_transaction(ws):
        for name in ("VS_First", "VS_Second"):
            builder.write_metric_definition(ws, name, twin)
    app = start(ws)
    control(app, "selectbox", "Find in catalog").set_value("metric:VS_Second").run()
    assert not app.exception
    picker = control(app, "selectbox", "Metric")
    assert picker.value == "VS_Second"
    assert len(set(picker.options)) == len(picker.options)
    assert sum("Доля откликов" in label and "VS_Second" in label for label in picker.options) == 1
    picker.set_value("VS_First").run()
    control(app, "text_input", "Metric Label").set_value("Новая подпись").run()
    button(app, "Apply to workspace")
    metrics = load(ws).metrics.metrics
    first, second = metrics["VS_First"].display, metrics["VS_Second"].display
    assert first is not None
    assert second is not None
    assert first.label == "Новая подпись"
    assert second.label == "Доля откликов"


def test_navigation_is_independent_of_recipe_review_and_settings(ws):
    app = start(ws)
    jump(app, "Metrics")
    assert [b.label for b in app.button].count("Continue") == 1
    assert not any(b.label == "Apply to workspace" for b in app.button)
    assert any("Review changes" in item.value for item in app.caption)
    jump(app, "Settings")
    control(app, "text_input", "Workspace Name").set_value("Work in progress").run()
    nav = [b.label for b in app.button]
    assert nav.index("Back") < nav.index("Continue") < nav.index("Apply to workspace")
    button(app, "Continue")
    assert not app.exception
    assert app.session_state["builder_step"] == "Export current workspace"
    assert not any(b.label == "Continue" for b in app.button)
    assert not any("Workspace current" in item.value for item in app.success)
    assert any("only applied changes" in item.value for item in app.caption)
    assert "Work in progress" not in (ws / "catalog/pipelines.yaml").read_text()
    button(app, "Review Settings · workspace")
    button(app, "Restore draft")
    assert control(app, "text_input", "Workspace Name").value == "Work in progress"


def test_export_links_open_the_correct_draft(ws):
    app = metric_editor(ws)
    control(app, "text_input", "Metric Label").set_value("First draft").run()
    jump(app, "Sources")
    control(app, "text_area", "Description").set_value("Second draft").run()
    jump(app, "Export current workspace")
    button(app, f"Review Metrics · {RATE}")
    assert control(app, "selectbox", "Metric").value == RATE
    button(app, "Restore draft")
    assert control(app, "text_input", "Metric Label").value == "First draft"
    jump(app, "Workspace Health")
    button(app, "Review Sources · ih")
    button(app, "Restore draft")
    assert control(app, "text_area", "Description").value == "Second draft"


def test_first_report_setup_and_prerequisite_return(tmp_path, ws):
    empty = tmp_path / "empty"
    builder.ensure_minimum_workspace(empty)
    app = start(empty)
    button(app, "Create first report")
    assert app.session_state["builder_step"] == "Sources"
    button(app, "Full editor")
    jump(app, "Reports / Tiles")
    button(app, "Create source")
    assert app.session_state["builder_step"] == "Sources"
    for filename, action, step in (
        ("pipelines.yaml", "Create processor", "Processors"),
        ("processors.yaml", "Create metric", "Metrics"),
        ("metrics.yaml", "Return to Reports / Tiles", "Reports / Tiles"),
    ):
        shutil.copyfile(ws / "catalog" / filename, empty / "catalog" / filename)
        app.run()
        button(app, action)
        assert not app.exception
        assert app.session_state["builder_step"] == step
    assert "builder_setup_return" not in app.session_state


def test_metric_apply_without_aggregates_shows_one_notice_and_run_data(ws):
    app = metric_editor(ws)
    control(app, "text_input", "Metric Label").set_value("Edited rate").run()
    button(app, "Apply to workspace")
    assert not app.exception
    assert len(app.success) == 1
    assert "Edited rate" in app.success[0].value
    assert [link.proto.url for link in app.get("link_button")] == ["/data_load?from=builder"]


def test_available_metric_links_to_its_report(ws, monkeypatch):
    monkeypatch.setattr(
        config_builder,
        "cached_metric_freshness",
        lambda *args, **kwargs: SimpleNamespace(latest_period="2026-01-01"),
    )
    app = metric_editor(ws)
    control(app, "text_input", "Metric Label").set_value("Ready rate").run()
    button(app, "Apply to workspace")
    assert not app.exception
    link = app.get("link_button")[0].proto
    assert link.label == "Open report"
    params = parse_qs(urlsplit(link.url).query)
    assert params["from"] == ["builder"]
    assert any(
        tile.metric == RATE
        for board in load(ws).dashboards.dashboards
        if board.id == params["dashboard"][0]
        for report in board.pages
        if report.id == params["page"][0]
        for tile in report.tiles
    )


def test_report_target_matches_both_ids_and_does_not_override_sidebar(ws, monkeypatch):
    ctx = load_context(ws)
    board = ctx.catalog.dashboards.dashboards[0]
    first, other = board.pages[:2]
    params = {"dashboard": board.id, "page": "missing"}
    state: dict = {}
    monkeypatch.setattr(reports, "st", SimpleNamespace(session_state=state, query_params=params))
    reports._apply_builder_report_target(ctx)
    assert not state
    params["page"] = other.id
    reports._apply_builder_report_target(ctx)
    assert reports._selected_dashboard(ctx) == board
    assert reports._selected_page(board) == other
    state[f"reports_page_{board.id}"] = first
    reports._apply_builder_report_target(ctx)
    assert reports._selected_page(board) == first


def test_catalog_search_opens_a_specific_report_and_processor(ws):
    catalog = load(ws)
    board = catalog.dashboards.dashboards[0]
    page = board.pages[-1]
    path = f"{board.id}/{page.id}/{page.tiles[-1].id}"
    app = start(ws)
    control(app, "selectbox", "Find in catalog").set_value(f"report:{path}").run()
    assert not app.exception
    assert app.session_state["builder_selected_tile_key"] == path
    jump(app, "Workspace Health")
    control(app, "selectbox", "Find in catalog").set_value("processor:ih_response_time").run()
    assert not app.exception
    assert control(app, "selectbox", "Processor").value.id == "ih_response_time"


def test_many_duplicate_labels_remain_unique(ws):
    catalog = load(ws)
    original = catalog.metrics.metrics[RATE]
    for index in range(500):
        catalog.metrics.metrics[f"VS_Twin_{index}"] = original
    labels = config_builder._metric_option_labels(catalog)
    assert len(set(labels.values())) == len(catalog.metrics.metrics)
    assert labels["VS_Twin_499"].endswith("VS_Twin_499")


def test_ready_metric_without_a_report_can_start_a_matching_tile(ws, monkeypatch):
    definition = builder.metric_to_dict(load(ws).metrics.metrics[RATE])
    builder.write_metric_definition(ws, "VS_NewRate", definition)
    monkeypatch.setattr(
        config_builder,
        "cached_metric_freshness",
        lambda *args, **kwargs: SimpleNamespace(latest_period="2026-01-01"),
    )
    app = start(ws)
    control(app, "selectbox", "Find in catalog").set_value("metric:VS_NewRate").run()
    control(app, "text_input", "Metric Label").set_value("New rate").run()
    button(app, "Apply to workspace")
    button(app, "Create report tile")
    assert not app.exception
    assert any(field.label == "Metric" and field.value == "VS_NewRate" for field in app.selectbox)


def _write_first_sample(tmp_path):
    builder.ensure_minimum_workspace(tmp_path)
    (tmp_path / "data").mkdir(exist_ok=True)
    pl.DataFrame(
        {
            "OutcomeTime": ["20260101T100000.000 GMT"] * 6,
            "CustomerID": list("123456"),
            "Channel": list("ABBBBB"),
            "Outcome": ["Clicked"] * 2 + ["Impression"] * 3 + ["Other"],
        }
    ).write_parquet(tmp_path / "data/data_1234567.parquet")


def _configure_first_source(tmp_path):
    _write_first_sample(tmp_path)
    app = start(tmp_path)
    jump(app, "Sources")
    button(app, "Load sample")
    timestamp = control(app, "selectbox", "Timestamp Column")
    assert timestamp.value is None
    assert "OutcomeTime" in timestamp.options
    assert any("Suggested time field" in c.value for c in app.caption)
    timestamp.set_value("OutcomeTime").run()
    button(app, "Apply to workspace")
    assert not app.exception
    assert not app.error
    return app


def test_first_report_through_forms_resolves_refresh_in_original_session(tmp_path):
    app = _configure_first_source(tmp_path)
    button(app, "Create processor")
    control(app, "multiselect", "Group By").select("Channel").run()
    button(app, "Apply to workspace")
    assert not app.exception
    assert not app.error
    jump(app, "Metrics")
    button(app, "Review changes")
    button(app, "Apply to workspace")
    assert not app.exception
    assert not app.error
    button(app, "Continue")
    assert not load(tmp_path).dashboards.dashboards
    assert not any(v.label == "Filter by metric" for v in app.selectbox)
    assert [v.value for v in app.selectbox if v.label == "Metric"] == [RATE]
    assert control(app, "text_input", "Page Name").value == "Overview"
    assert control(app, "text_input", "Dashboard Name").value == "My report"
    assert control(app, "text_input", "Tile Title").value.casefold() == "engagement rate"
    assert not app.session_state[builder.BUILDER_DRAFTS_KEY]
    button(app, "Create KPI card report")
    rate = RATE
    assert control(app, "selectbox", "Metric").value == rate
    for name, value in [
        ("Dashboard Name", "Responses"),
        ("Page Name", "Overview"),
        ("Tile Title", "Engagement rate"),
    ]:
        control(app, "text_input", name).set_value(value).run()
    button(app, "Apply to workspace")
    assert not app.exception
    assert not app.error
    assert load(tmp_path).dashboards.dashboards[0].pages[0].tiles[0].metric == rate
    assert not (tmp_path / "aggregates").exists()
    assert run_workspace(tmp_path).results[0].chunks_ok == 1
    result = query_metric(tmp_path, rate, include_state_columns=True)
    assert result[rate].to_list() == [0.4]
    assert result["Count"].to_list() == [5]
    assert query_metric(tmp_path, rate, group_by=["Day", "Channel"]).sort("Channel")[
        rate
    ].to_list() == [1.0, 0.25]
    assert run_workspace(tmp_path).results[0].chunks_skipped == 1
    assert query_metric(tmp_path, rate, include_state_columns=True).equals(result)
    jump(app, "Export current workspace")
    assert not app.exception
    assert not app.error
    warnings = [v.value for v in app.warning]
    assert not any("Data refresh required" in v for v in warnings), warnings

    links = [link.proto.url for link in app.get("link_button")]
    assert len(links) == 1
    url = urlsplit(links[0])
    assert url.path == "/reports"
    assert parse_qs(url.query)["page"] == ["dashboard_responses_page_overview"]
    assert app.session_state[config_builder.BUILDER_LAST_OUTCOME_KEY]["action"] == "open_report"


@pytest.mark.parametrize("before_first_input", [False, True])
@pytest.mark.parametrize(
    ("step", "kind", "field", "other", "value"),
    [
        ("Sources", "text_area", "Description", "File Pattern", "batch_*.parquet"),
        ("Processors", "text_input", "Description", "Positive Values", "Clicked"),
        ("Settings", "text_input", "Workspace Name", "Time Zone", "Asia/Tokyo"),
    ],
)
def test_stale_form_cannot_save_over_another_session(
    ws, *, before_first_input, step, kind, field, other, value
):
    (ws / "data").mkdir()
    _sample_file(ws / "data/batch_1234567.parquet")
    a, b = start(ws), start(ws)
    jump(a, step)
    jump(b, step)
    if not before_first_input:
        control(a, kind, field).set_value("Local edit A").run()
    control(b, "text_input", other).set_value(value).run()
    button(b, "Apply to workspace")
    assert not b.exception
    assert not b.error
    persisted = load(ws)
    if step == "Sources":
        assert persisted.pipelines.sources[0].reader.file_pattern == value
    elif step == "Processors":
        proc = persisted.processors.processors[0]
        assert isinstance(proc, model.BinaryOutcomeProcessor)
        assert proc.outcome.positive_values == [value]
    else:
        assert persisted.pipelines.defaults.time_zone == value
    if before_first_input:
        control(a, kind, field).set_value("Local edit A").run()
    else:
        button(a, "Apply to workspace")
    assert not a.exception
    assert load(ws) == persisted
    assert not any(b.label == "Apply to workspace" for b in a.button)
    assert any("Local edit A" in c.value for c in a.code)
    button(a, "Discard draft")
    assert not a.exception
    assert control(a, "text_input", other).value == value


@pytest.mark.parametrize("kind", ["source", "processor"])
def test_object_baseline_and_creation_rechecked_inside_lock(ws, kind):
    catalog = load(ws)
    if kind == "source":
        definition = builder.source_to_dict(catalog.pipelines.sources[0])
    else:
        definition = builder.processor_to_dict(catalog.processors.processors[0])
    item_id = definition["id"]
    status = builder.builder_draft_status(f"{kind}:{item_id}", definition, {})
    with builder.validated_catalog_transaction(ws):
        edited = {**definition, "description": "Unseen edit"}
        if kind == "source":
            builder.write_source_definition(ws, edited)
        else:
            builder.write_processor_definition(ws, edited)
    persisted = load(ws)
    for original in (None, item_id):
        with (
            pytest.raises(ValueError, match=r"already exists|changed since editing"),
            builder.validated_catalog_transaction(ws),
        ):
            builder.require_definition_baseline(
                ws,
                kind=kind,
                original_id=original,
                target_id=item_id,
                expected_hash=status.baseline_hash,
            )
    if kind == "processor":
        with pytest.raises(ValueError, match="changed since editing"):
            builder.rename_processor_definition(
                ws, item_id, {**definition, "id": "renamed"}, expected_hash=status.baseline_hash
            )
    assert load(ws) == persisted


def test_chat_conflict_retains_copyable_local_text_only_in_session(ws):
    a, b = start(ws), start(ws)
    for app, text in [(a, "Unpublished A"), (b, "Reviewed B")]:
        jump(app, "Chat Review")
        control(app, "text_area", "Agent Prompt").set_value(text).run()
    button(b, "Apply to workspace")
    button(a, "Apply to workspace")
    assert not a.exception
    assert (
        yaml.safe_load((ws / "ai.yaml").read_text())["chat_with_data"]["agent_prompt"]
        == "Reviewed B"
    )
    assert any("Unpublished A" in code.value for code in a.code)
    assert not any(b.label == "Apply to workspace" for b in a.button)
    assert not any("Unpublished A" in f.read_text() for f in (ws / "meta").glob("*.json"))
    button(a, "Discard draft")
    assert control(a, "text_area", "Agent Prompt").value == "Reviewed B"


@pytest.mark.parametrize("checkpoint", [False, True])
def test_reviewed_recipe_recovers_inputs_without_replaying_approval(ws, checkpoint):
    app = start(ws)
    jump(app, "Metrics")
    assert not app.session_state[builder.BUILDER_DRAFTS_KEY]
    control(app, "text_input", "Metric ID").set_value("My_Engagement").run()
    control(app, "toggle", "Add the recommended tile to a report").set_value(False).run()
    button(app, "Review changes")
    assert not control(app, "button", "Apply to workspace").disabled
    if checkpoint:
        jump(app, "Export current workspace")
        app = start(ws)
        button(app, "Restore checkpoint")
        button(app, "Review Metrics · KPI recipe")
    else:
        button(app, "Continue")
        button(app, "Back")
    assert not app.exception
    assert control(app, "text_input", "Metric ID").value == "My_Engagement"
    assert not control(app, "toggle", "Add the recommended tile to a report").value
    assert not any(b.label == "Apply to workspace" for b in app.button)
    assert "My_Engagement" not in load(ws).metrics.metrics
    before = load(ws).dashboards
    button(app, "Review changes")
    button(app, "Apply to workspace")
    assert not app.exception
    assert not app.error
    assert "My_Engagement" in load(ws).metrics.metrics
    assert load(ws).dashboards == before
    assert not app.session_state[builder.BUILDER_DRAFTS_KEY]


def test_discard_recipe_does_not_restore_inputs_or_approval(ws):
    app = start(ws)
    jump(app, "Metrics")
    control(app, "text_input", "Metric ID").set_value("Unfinished").run()
    button(app, "Review changes")
    button(app, "Discard recipe draft")
    assert not app.exception
    assert control(app, "text_input", "Metric ID").value != "Unfinished"
    assert not any(b.label == "Apply to workspace" for b in app.button)
    assert not app.session_state[builder.BUILDER_DRAFTS_KEY]


@pytest.mark.parametrize("status", ["ok", "partial", "failed", "running", "old_hash"])
def test_refresh_checks_each_source_and_preserves_target(ws, monkeypatch, status):
    ctx = load_context(ws)
    catalog = ctx.catalog
    source = catalog.pipelines.sources[0]
    catalog.pipelines.sources.append(source.model_copy(update={"id": "extra"}))

    def latest(workspace, *, source_id):
        return {
            "status": "ok" if source_id == "extra" or status == "old_hash" else status,
            "config_hash": "old"
            if source_id == source.id and status == "old_hash"
            else source_computation_hash(catalog, source_id),
        }

    monkeypatch.setattr(config_builder, "latest_run", latest)
    result = config_builder._refresh_outstanding_sources(
        ctx, {"label": "Changes", "source_ids": [source.id, "extra"], "tile_path": "d/p/t"}
    )
    assert result["tile_path"] == "d/p/t"
    if status == "ok":
        assert result["action"] == "open_report"
        assert not result["source_ids"]
    else:
        assert result["action"] == "run_data"
        assert result["source_ids"] == (source.id,)
        assert "extra" not in result["message"]


def test_settings_rechecks_theme_after_form_validation(ws, monkeypatch):
    app = start(ws)
    jump(app, "Settings")
    control(app, "text_input", "Workspace Name").set_value("Local name").run()
    before = load(ws)
    transaction = builder.validated_catalog_transaction

    def save_other_tab_first(workspace, **kwargs):
        with transaction(workspace):
            builder.write_workspace_settings(
                workspace, **{**builder.workspace_settings_payload(before), "dashboard_theme": {}}
            )
        return transaction(workspace, **kwargs)

    assert before.dashboards.theme
    monkeypatch.setattr(builder, "validated_catalog_transaction", save_other_tab_first)
    button(app, "Apply to workspace")
    assert not app.exception
    assert not load(ws).dashboards.theme
    assert load(ws).pipelines.workspace == before.pipelines.workspace
    assert control(app, "text_input", "Workspace Name").value == "Local name"
    assert any("changed since editing" in x.value for x in app.error)


def test_refresh_probe_failure_keeps_pending_sources(ws, monkeypatch):
    outcome = {"label": "Source", "action": "run_data", "source_ids": ["ih"]}
    state = {config_builder.BUILDER_LAST_OUTCOME_KEY: outcome}
    warnings: list[str] = []
    links: list[tuple[str, str]] = []

    def unavailable(*args, **kwargs):
        raise OSError("Unavailable run history")

    monkeypatch.setattr(config_builder, "latest_run", unavailable)
    monkeypatch.setattr(
        config_builder,
        "st",
        SimpleNamespace(
            session_state=state,
            warning=warnings.append,
            link_button=lambda label, url, **kwargs: links.append((label, url)),
        ),
    )
    config_builder._render_outcome_handoff(load_context(ws))
    assert state[config_builder.BUILDER_LAST_OUTCOME_KEY] == outcome
    assert "Could not verify" in warnings[0]
    assert links == [("Check Data Load", "/data_load?from=builder")]


def test_recipe_catalog_change_preserves_custom_id_and_requires_new_review(ws):
    app = start(ws)
    jump(app, "Metrics")
    proposed = control(app, "text_input", "Metric ID").value
    control(app, "text_input", "Metric ID").set_value("My_Custom_Rate").run()
    button(app, "Review changes")
    assert not control(app, "button", "Apply to workspace").disabled
    with builder.validated_catalog_transaction(ws):
        builder.write_metric_definition(
            ws, proposed, builder.metric_to_dict(load(ws).metrics.metrics[RATE])
        )
    app.run()
    assert not app.exception
    assert control(app, "text_input", "Metric ID").value == "My_Custom_Rate"
    assert not any(b.label == "Apply to workspace" for b in app.button)
    assert "My_Custom_Rate" not in load(ws).metrics.metrics


def _wizard(tmp_path):
    _write_first_sample(tmp_path)
    app = start(tmp_path)
    button(app, "Create first report")
    assert app.subheader[0].value == "Connect data"
    button(app, "Load sample")
    assert control(app, "selectbox", "Time column").value == "OutcomeTime"
    button(app, "Choose a question")
    assert not app.exception
    assert not app.error
    assert app.subheader[0].value == "Choose a question"
    return app


def test_guided_first_report(tmp_path):
    app = _wizard(tmp_path)
    control(app, "multiselect", "Break down by").select("Channel").run()
    button(app, "Review report")
    assert not app.exception
    assert not app.error
    assert app.subheader[0].value == "Review the report"
    button(app, "Back")
    assert control(app, "multiselect", "Break down by").value == ["Channel"]
    button(app, "Review report")
    control(app, "text_input", "Report name").set_value("Responses").run()
    assert not load(tmp_path).pipelines.sources
    button(app, "Save report")
    assert not app.exception
    assert not app.error
    assert app.subheader[0].value == "Run and open"
    assert not (tmp_path / "aggregates").exists()
    button(app, "Run data")
    assert not app.exception
    assert not app.error
    assert query_metric(tmp_path, RATE)[RATE].to_list() == [0.4]
    assert query_metric(tmp_path, RATE, group_by=["Day", "Channel"]).sort("Channel")[
        RATE
    ].to_list() == [1, 0.25]
    assert parse_qs(urlsplit(app.get("link_button")[0].proto.url).query)["page"] == [
        "dashboard_responses_page_overview"
    ]


def _builder_page(workspace: str):
    from valuestream.ui.context import load_context  # noqa: PLC0415
    from valuestream.ui.views.config_builder import render  # noqa: PLC0415

    render(load_context(workspace))


def _home(workspace: str):
    from valuestream.ui.context import load_context  # noqa: PLC0415
    from valuestream.ui.views.home import render  # noqa: PLC0415

    render(load_context(workspace))


def test_empty_home_opens_first_report_and_leaving_is_clean(ws):
    tmp_path = ws / "empty"
    builder.ensure_minimum_workspace(tmp_path)
    url = "/configuration_builder?builder_step=first-report"
    assert url in [item.proto.url for item in start(tmp_path, _home).get("link_button")]
    assert url not in [item.proto.url for item in start(ws, _home).get("link_button")]
    app = start(tmp_path, _builder_page)
    app.query_params["builder_step"] = "first-report"
    app.run()
    assert app.subheader[0].value == "Connect data"
    assert (
        builder.BUILDER_DRAFTS_KEY not in app.session_state
        or not app.session_state[builder.BUILDER_DRAFTS_KEY]
    )
    button(app, "Load sample")
    assert app.warning
    assert not any(b.label == "Choose a question" for b in app.button)
    button(app, "Full editor")
    assert control(app, "selectbox", "Jump to step").value == "Workspace Health"
    assert (
        builder.BUILDER_DRAFTS_KEY not in app.session_state
        or not app.session_state[builder.BUILDER_DRAFTS_KEY]
    )


def test_first_report_recovery_requires_new_sample_and_review(tmp_path):
    app = _wizard(tmp_path)
    control(app, "text_input", "Positive values").set_value("Clicked").run()
    button(app, "Review report")
    control(app, "text_input", "Card title").set_value("Clicks").run()
    recovered = start(tmp_path)
    button(recovered, "Restore checkpoint")
    assert recovered.subheader[0].value == "Connect data"
    assert not any(b.label == "Save report" for b in recovered.button)
    button(recovered, "Load sample")
    assert not any(b.label == "Load sample" for b in recovered.button)
    button(recovered, "Choose a question")
    assert control(recovered, "text_input", "Positive values").value == "Clicked"
    button(recovered, "Review report")
    assert control(recovered, "text_input", "Card title").value == "Clicks"
    button(recovered, "Discard setup")
    assert not recovered.session_state[builder.BUILDER_DRAFTS_KEY]
    assert not load(tmp_path).pipelines.sources


def test_first_report_failed_save_rolls_back_all_files(tmp_path, monkeypatch):
    app = _wizard(tmp_path)
    button(app, "Review report")
    before = {p.name: p.read_bytes() for p in (tmp_path / "catalog").glob("*.yaml")}
    original = builder.write_tile_definition

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise ValueError("Invalid card")

    monkeypatch.setattr(builder, "write_tile_definition", fail)
    button(app, "Save report")
    assert not app.exception
    assert any("Invalid card" in e.value for e in app.error)
    assert before == {p.name: p.read_bytes() for p in (tmp_path / "catalog").glob("*.yaml")}
    assert "first-report:setup" in app.session_state[builder.BUILDER_DRAFTS_KEY]
    assert not (tmp_path / "aggregates").exists()


def test_first_report_new_catalog_blocks_save_and_run(tmp_path):
    app = _wizard(tmp_path)
    button(app, "Review report")
    other = start(tmp_path)
    jump(other, "Settings")
    control(other, "text_input", "Workspace Name").set_value("New name").run()
    button(other, "Apply to workspace")
    button(app, "Save report")
    assert any("catalog changed" in w.value for w in app.warning)
    assert not load(tmp_path).pipelines.sources
    button(app, "Discard and restart")
    for action in ("Load sample", "Choose a question", "Review report", "Save report"):
        button(app, action)
    control(other, "text_input", "Workspace Name").set_value("Newer name").run()
    button(other, "Apply to workspace")
    button(app, "Run data")
    assert any("catalog changed" in w.value for w in app.warning)
    assert not (tmp_path / "aggregates").exists()


def test_first_report_rechecks_changed_sample_and_outcomes(tmp_path):
    app = _wizard(tmp_path)
    control(app, "text_input", "Positive values").set_value("Pending").run()
    assert control(app, "button", "Review report").disabled
    control(app, "text_input", "Positive values").set_value("Clicked").run()
    button(app, "Review report")
    pl.DataFrame({"Amount": [1, 2, 3]}).write_parquet(tmp_path / "data/data_1234567.parquet")
    button(app, "Save report")
    assert any("sample changed" in msg.value for msg in app.warning)
    assert not load(tmp_path).pipelines.sources
    button(app, "Load sample")
    assert control(app, "selectbox", "Time column").value == "No time column"


@pytest.mark.parametrize(
    ("question", "expected"),
    [("Event count", 3), ("Total value", 10), ("Conversion rate", 2 / 3), ("Positive outcomes", 2)],
)
def test_first_report_summary(tmp_path, question, expected):
    builder.ensure_minimum_workspace(tmp_path)
    (tmp_path / "data").mkdir(exist_ok=True)
    pl.DataFrame(
        {"Channel": ["A", "A", "B"], "Score": [2, 1, 7], "Outcome": [1, 0, 1]}
    ).write_parquet(tmp_path / "data/data.parquet")
    app = start(tmp_path)
    for action in ("Create first report", "Load sample", "Choose a question"):
        button(app, action)
    control(app, "selectbox", "What do you want to measure?").set_value(question).run()
    assert not control(app, "button", "Review report").disabled
    if question == "Total value":
        control(app, "multiselect", "Break down by").select("Channel").run()
    button(app, "Review report")
    button(app, "Save report")
    assert not app.exception
    assert not app.error
    name = next(iter(load(tmp_path).metrics.metrics))
    assert run_workspace(tmp_path).results[0].chunks_ok == 1
    assert query_metric(tmp_path, name, grain="summary")[name].item() == pytest.approx(expected)


def test_recipe_creates_first_page_only_after_review(tmp_path):
    app = _configure_first_source(tmp_path)
    assert not any(b.label == "Run data" for b in app.get("link_button"))
    button(app, "Create processor")
    control(app, "multiselect", "Group By").select("Channel").run()
    button(app, "Apply to workspace")
    jump(app, "Metrics")
    toggle = control(app, "toggle", "Add the recommended tile to a report")
    assert not toggle.value
    toggle.set_value(True).run()
    button(app, "Review changes")
    assert not control(app, "button", "Apply to workspace").disabled
    control(app, "text_input", "Report name").set_value("Responses").run()
    assert not any(b.label == "Apply to workspace" for b in app.button)
    assert not load(tmp_path).dashboards.dashboards
    button(app, "Review changes")
    button(app, "Apply to workspace")
    assert not app.error
    assert not app.exception
    (dashboard,) = load(tmp_path).dashboards.dashboards
    assert dashboard.title == "Responses"
    (page,) = dashboard.pages
    assert page.title == "Overview"
    (card,) = page.tiles
    assert card.metric == RATE
    assert card.chart == "kpi_card"
    assert not (tmp_path / "aggregates").exists()


def test_first_report_csv_tutorial_and_reuse_saved_metric(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data/events.csv").write_text(
        "Date,Channel,Outcome\n"
        "2026-01-01,A,Clicked\n"
        "2026-01-01,B,Clicked\n"
        "2026-01-01,B,Impression\n"
        "2026-01-01,B,Impression\n"
        "2026-01-01,B,Impression\n"
        "2026-01-01,B,Other\n"
    )
    app = start(tmp_path)
    button(app, "Create first report")
    control(app, "selectbox", "File format").set_value("csv").run()
    button(app, "Load sample")
    assert control(app, "selectbox", "Time column").value == "Date"
    button(app, "Choose a question")
    control(app, "multiselect", "Break down by").select("Channel").run()
    button(app, "Review report")
    button(app, "Save report")
    assert not app.exception
    assert not app.error
    assert run_workspace(tmp_path).results[0].chunks_ok == 1
    assert query_metric(tmp_path, RATE)[RATE].item() == pytest.approx(0.4)
    before = load(tmp_path)
    (dashboard,) = before.dashboards.dashboards
    (page,) = dashboard.pages
    with builder.validated_catalog_transaction(tmp_path):
        builder.delete_tile_definition(
            tmp_path, dashboard_id=dashboard.id, page_id=page.id, tile_id=page.tiles[0].id
        )
    app = start(tmp_path)
    for action in ("Create first report", "Load sample", "Choose a question"):
        button(app, action)
    assert (
        control(app, "selectbox", "What do you want to measure?").value
        == f"Use saved metric · {RATE}"
    )
    button(app, "Review report")
    button(app, "Save report")
    assert not app.error
    assert not app.exception
    after = load(tmp_path)
    assert before.pipelines == after.pipelines
    assert before.processors == after.processors
    assert before.metrics == after.metrics
    assert any(link.proto.label == "Open report" for link in app.get("link_button"))
