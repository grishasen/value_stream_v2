"""Guided first report. Only explicit review writes YAML. Only Run processes files."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import polars as pl
import streamlit as st
import yaml

from valuestream.config import canonical, model
from valuestream.config.loader import load
from valuestream.recipes import instantiate_metric, load_builtin_kpi_recipes, unique_artifact_id
from valuestream.ui import builder, recipe_library
from valuestream.ui.context import ValueStreamContext
from valuestream.ui.views import config_builder as editor
from valuestream.ui.views import data_load

_DRAFT = "first-report:setup"
_VALUES = "first_report_values"
_STAGE = "first_report_stage"
_STEPS = ("Connect data", "Choose a question", "Review the report", "Run and open")
_EDITORS = ("Sources", "Processors", "Reports / Tiles", "Export current workspace")
_RATES = {
    "Engagement rate": "engagement.engagement_rate",
    "Conversion rate": "conversion.conversion_rate",
    "Positive outcomes": "engagement.positive_outcomes",
}
_FORMATS = {"parquet": "parquet", "csv": "csv", "xlsx": "xlsx", "pega_ds_export": "zip"}
_NEW = "New file source"


@dataclass(frozen=True)
class Plan:
    source: model.Source
    create_source: bool
    processor: dict[str, Any] | None
    metric_id: str
    metric: dict[str, Any] | None
    target: recipe_library.ReportPageTarget
    tile: dict[str, Any]

    @property
    def path(self) -> str:
        return f"{self.target.dashboard_id}/{self.target.page_id}/{self.tile['id']}"

    def changes(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.create_source:
            out["sources"] = [builder.source_to_dict(self.source)]
        if self.processor:
            out["processors"] = [self.processor]
        if self.metric:
            out["metrics"] = {self.metric_id: self.metric}
        out.update(recipe_library.report_patch(self.target, self.tile))
        return out


def apply_plan(ctx: ValueStreamContext, plan: Plan, revision: str, columns: list[str]) -> str:
    """Check the reviewed snapshot and validate all changes inside one rollback boundary."""
    root = ctx.workspace
    observed = {**editor._observed_source_columns(), plan.source.id: columns}
    with builder.validated_catalog_transaction(root, source_columns_by_id=observed):
        builder.require_catalog_revision(root, revision)
        if plan.create_source:
            builder.write_source_definition(root, builder.source_to_dict(plan.source))
        if plan.processor:
            builder.write_processor_definition(root, plan.processor)
        if plan.metric:
            builder.require_metric_baseline(root, plan.metric_id, None)
            builder.write_metric_definition(root, plan.metric_id, plan.metric)
        builder.write_tile_definition(root, **asdict(plan.target), tile=plan.tile)
        return canonical.catalog_config_hash(load(root))


def _remember(values: dict[str, Any]) -> None:
    # Only authored choices go into recovery. Never serialize the inspection or an approval.
    st.session_state[_VALUES] = values
    previous = builder.registered_builder_draft(st.session_state, _DRAFT)
    if previous and previous["draft_payload"] == values:
        return
    status = builder.builder_draft_status(_DRAFT, {}, values)
    builder.update_builder_draft_registry(st.session_state, status, widget_prefixes=(_VALUES,))
    editor._persist_builder_checkpoint()


def _move(stage: int) -> None:
    st.session_state[_STAGE] = stage
    st.session_state["builder_step"] = _EDITORS[stage - 1]
    editor._persist_builder_checkpoint()
    st.rerun()


def _clear() -> None:
    builder.discard_builder_draft(st.session_state, _DRAFT, widget_prefixes=("first_report_",))
    editor._persist_builder_checkpoint()


def _leave() -> None:
    if st.session_state.get(_STAGE) == 4:
        _clear()
    editor._set_builder_step("Workspace Health")


def _discard() -> None:
    _clear()
    _leave()


def _dropdown(label: str, options: list[str], preferred: str, key: str) -> str:
    if key in st.session_state and st.session_state[key] not in options:
        st.session_state.pop(key)
    return st.selectbox(
        label, options, index=options.index(preferred) if preferred in options else 0, key=key
    )


def _choose_source(ctx: ValueStreamContext, values: dict[str, Any]) -> model.Source | None:
    sources = {s.id: s for s in ctx.catalog.pipelines.sources}
    choice = (
        _dropdown("Data source", [*sources, _NEW], values.get("choice", ""), "first_report_choice")
        if sources
        else _NEW
    )
    values["choice"] = choice
    if choice in sources:
        return sources[choice]
    st.caption(
        "Use files in the workspace data folder. Enter a filename or keep the pattern to include all matching files."
    )
    left, right = st.columns([1, 2])
    with left:
        kind = _dropdown(
            "File format", list(_FORMATS), values.get("kind", "parquet"), "first_report_kind"
        )
    with right:
        default = values.get("pattern", "") if values.get("kind") == kind else ""
        pattern = st.text_input(
            "File or pattern", default or f"**/*.{_FORMATS[kind]}", key=f"first_report_file_{kind}"
        ).strip()
    values.update(kind=kind, pattern=pattern)
    if not pattern:
        st.info("Enter a file name or pattern.")
        return None
    return editor._source_inspection_candidate(
        source=editor._new_source_template(ctx),
        reader_kind=kind,
        file_pattern=pattern,
        group_by_filename=None,
        root="data",
        streaming=True,
        hive_partitioning=False,
    )


def _configure_time(
    source: model.Source, sample: pl.DataFrame, values: dict[str, Any], signature: str
) -> model.Source:
    fields = sample.columns
    suggested = editor.suggested_timestamp(fields)
    if values.get("timestamp") and values["timestamp"] not in fields:
        values.pop("timestamp")
    time_field = _dropdown(
        "Time column",
        [*fields, "No time column"],
        values.get("timestamp", suggested or "No time column") or "No time column",
        f"first_report_time_{signature}",
    )
    values["timestamp"] = "" if time_field == "No time column" else time_field
    st.caption("Use a time column for daily results or select No time column for a summary.")
    if values["timestamp"]:
        field = values["timestamp"]
        dtype = sample.schema[field]
        transforms: list[dict[str, Any]] = []
        if dtype not in (pl.Date, pl.Datetime):
            options = {
                "Pega · 20260101T100000.000 GMT": "%Y%m%dT%H%M%S%.3f %Z",
                "Date · 2026-01-01": "%Y-%m-%d",
                "Timestamp · 2026-01-01 10:00:00": "%Y-%m-%d %H:%M:%S",
            }
            first = str(next(iter(sample[field].drop_nulls()), ""))
            preferred = next(iter(options))
            if "-" in first:
                preferred = list(options)[2 if ":" in first else 1]
            fmt = _dropdown(
                "Date format",
                list(options),
                values.get("format", preferred),
                f"first_report_fmt_{field}",
            )
            values["format"] = fmt
            transforms.append(
                {"kind": "parse_datetime", "columns": [field], "format": options[fmt]}
            )
        transforms.append({"kind": "derive_calendar", "from": field})
        definition = builder.source_to_dict(source)
        definition["schema"]["timestamp_column"] = field
        definition["transforms"] = transforms
        source = model.Source.model_validate(definition)
    return source


def _connect(ctx: ValueStreamContext, values: dict[str, Any]) -> None:
    source = _choose_source(ctx, values)
    if (
        _VALUES in st.session_state
        or values.get("pattern", "**/*.parquet") != "**/*.parquet"
        or values["choice"] != next((s.id for s in ctx.catalog.pipelines.sources), _NEW)
    ):
        _remember(values)
    if source is None:
        return
    signature = canonical.config_hash(source)
    needs_sample = st.session_state.get("first_report_checked") != signature
    if needs_sample:
        st.session_state.pop("first_report_checked", None)
        if not st.button("Load sample", type="primary", icon=":material/database_search:"):
            st.caption(
                "Check the fields before choosing what to measure. This does not start a data run."
            )
            return
    inspected = editor._source_inspection(ctx, source)
    if inspected.error_kind or inspected.sample is None or inspected.sample.is_empty():
        st.session_state.pop("first_report_checked", None)
        st.warning(
            "No usable rows found. Check the file format and pattern or switch to the full editor."
        )
        return
    if needs_sample:
        st.session_state["first_report_checked"] = signature
        st.rerun()
    fields = inspected.sample.columns
    st.success(
        f"{len(fields)} fields found · {', '.join(fields[:8])}" + (" …" if len(fields) > 8 else "")
    )
    if values["choice"] == _NEW:
        source = _configure_time(source, inspected.sample, values, signature)
    else:
        values["timestamp"] = source.schema_.timestamp_column or ""
        st.caption("Using the saved source settings. Existing definitions will stay unchanged.")
    _remember(values)
    if st.button("Choose a question", type="primary", icon=":material/arrow_forward:"):
        preview = editor._source_inspection(ctx, source)
        if preview.error_kind or preview.sample is None:
            st.error("Check the time column and format before continuing.")
            return
        if values["timestamp"] and (
            values["timestamp"] not in preview.sample.columns
            or preview.sample[values["timestamp"]].null_count() == preview.sample.height
        ):
            st.error("The selected time column has no readable timestamps. Check the date format.")
            return
        st.session_state["first_report_source"] = source
        st.session_state["first_report_inspection"] = preview.key
        _move(2)


def _outcomes(values: dict[str, Any], sample: pl.DataFrame, q: str) -> bool:
    fields = sample.columns
    values["outcome"] = _dropdown(
        "Outcome column", fields, values.get("outcome", "Outcome"), "first_report_outcome"
    )
    left, right = st.columns(2)
    for column, name, initial in [
        (left, "positive", "Clicked, Conversion, 1"),
        (right, "negative", "Impression, Pending, 0"),
    ]:
        values[name] = column.text_input(
            f"{name.title()} values", values.get(name, initial), key=f"first_report_{name}"
        )
    pos, neg = (
        builder.csv_text_to_list(values["positive"]),
        builder.csv_text_to_list(values["negative"]),
    )
    valid = bool(pos and neg and not set(pos).intersection(neg))
    if not valid:
        st.warning("Provide two non-empty lists with no shared values.")
    st.caption(
        "Counts positive events."
        if q == "Positive outcomes"
        else "Positive events ÷ (positive + negative events). Other outcomes are excluded."
    )
    accepted = {*pos, *neg}
    if valid and not any(str(v) in accepted for v in sample[values["outcome"]]):
        st.warning(
            "No sampled outcomes match these values. Check the column and spelling before saving."
        )
    return valid


def _question(
    ctx: ValueStreamContext,
    values: dict[str, Any],
    source: model.Source,
    result: editor.SourceInspectionResult,
) -> None:
    assert result.sample is not None
    fields = result.sample.columns
    available = {p.id: p for p in ctx.catalog.processors.processors if p.source == source.id}
    existing = {
        f"Use saved metric · {name}": name
        for name, metric in ctx.catalog.metrics.metrics.items()
        if metric.processor in available
        and "kpi_card" in builder.chart_choices_for_metric(ctx.catalog, name)
    }
    numeric = [name for name, dtype in result.sample.schema.items() if dtype.is_numeric()]
    options = [*existing, *_RATES, "Event count", *(["Total value"] if numeric else [])]
    default = next(iter(existing), "Engagement rate" if "Outcome" in fields else "Event count")
    q = _dropdown(
        "What do you want to measure?",
        options,
        values.get("question", default),
        "first_report_question",
    )
    if q != values.get("question"):
        for key in ("name", "title"):
            if values.get(key) == values.get("default_label"):
                values.pop(key, None)
    values.update(question=q, existing=existing.get(q))
    valid = True
    if q in existing:
        metric = ctx.catalog.metrics.metrics[existing[q]]
        p = available[metric.processor]
        st.info(f"Uses the saved calculation from {p.id}. No shared calculation rules will change.")
        if isinstance(p, model.BinaryOutcomeProcessor):
            st.write(
                f"{p.outcome.column} · Positive {p.outcome.positive_values} · Negative {p.outcome.negative_values}"
            )
        values["groups"] = p.group_by
        dependents = [
            name for name, item in ctx.catalog.metrics.metrics.items() if item.processor == p.id
        ]
        st.caption(f"Shared by · {', '.join(dependents)}")
    else:
        if q in _RATES:
            valid = _outcomes(values, result.sample, q)
        elif q == "Total value":
            values["property"] = _dropdown(
                "Value column", numeric, values.get("property", ""), "first_report_property"
            )
        else:
            st.caption("Counts all rows that pass the source filters.")
        dimensions = [
            c
            for c in fields
            if c not in {"Day", "Week", "Month", "Quarter", "Year", values["timestamp"]}
        ]
        values["groups"] = st.multiselect(
            "Break down by",
            dimensions,
            default=[g for g in values.get("groups", []) if g in dimensions],
            key=f"first_report_groups_{result.key.source_hash}",
            help="Optional. Keep fields such as Channel or Region available for reporting.",
        )
    _remember(values)
    if st.button(
        "Review report", type="primary", disabled=not valid, icon=":material/arrow_forward:"
    ):
        _move(3)


def _new_calculation(
    ctx: ValueStreamContext, values: dict[str, Any], source: model.Source, fields: list[str]
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    question = values["question"]
    stamp = values["timestamp"]
    defaults = ctx.catalog.pipelines.defaults
    proc_id = editor._next_processor_id(ctx, source.id)
    dimensions = builder.dedupe(
        [*(["Day"] if stamp and "Day" in fields else []), *values["groups"]]
    )
    proc: dict[str, Any] = {
        "id": proc_id,
        "source": source.id,
        "group_by": dimensions,
        "time": {
            "grain": "daily" if stamp else "summary",
            "property": stamp,
            "calendar": {
                "timezone": defaults.time_zone,
                "week_start": defaults.calendar.week_start,
            },
        },
        "states": {"Count": {"type": "count"}},
    }
    names = set(ctx.catalog.metrics.metrics)
    if question in _RATES:
        proc["kind"] = "binary_outcome"
        proc["outcome"] = {
            "column": values["outcome"],
            "positive_values": builder.csv_text_to_list(values["positive"]),
            "negative_values": builder.csv_text_to_list(values["negative"]),
        }
        proc["states"].update(
            Positives={"type": "count", "outcome": "positive"},
            Negatives={"type": "count", "outcome": "negative"},
        )
        recipe = next(r for r in load_builtin_kpi_recipes().recipes if r.id == _RATES[question])
        metric_id = unique_artifact_id(recipe.default_metric_id, names)
        bindings = {
            "positives": "Positives",
            "negatives": "Negatives",
            "conversions": "Positives",
            "nonconversions": "Negatives",
        }
        metric = instantiate_metric(
            recipe,
            model.BinaryOutcomeProcessor.model_validate(proc),
            metric_id,
            {item.role: bindings[item.role] for item in recipe.inputs},
        )
    else:
        total = question == "Total value"
        prop = values["property"] if total else fields[0]
        proc.update(kind="numeric_distribution", properties=[prop])
        if total:
            proc["states"]["Total"] = {"type": "value_sum", "source_column": prop}
        metric_id = unique_artifact_id("Total_Value" if total else "Event_Count", names)
        metric = builder.build_formula_metric(proc_id, "Total" if total else "Count")
        metric["display"] = {"label": question}
    return proc, metric_id, metric


def _review(
    ctx: ValueStreamContext,
    values: dict[str, Any],
    source: model.Source,
    result: editor.SourceInspectionResult,
) -> None:
    assert result.sample is not None
    proc = metric = None
    if values.get("existing"):
        metric_id = values["existing"]
        display = ctx.catalog.metrics.metrics[metric_id].display
        label = (display.label if display else "") or metric_id
    else:
        proc, metric_id, metric = _new_calculation(ctx, values, source, result.sample.columns)
        label = values["question"]
    name = st.text_input("Report name", values.get("name", label), key="first_report_name").strip()
    title = st.text_input(
        "Card title", values.get("title", label), key="first_report_title"
    ).strip()
    values.update(name=name, title=title, default_label=label)
    _remember(values)
    if not name or not title:
        st.info("Enter a report name and card title.")
        return
    target = recipe_library.new_report_target(ctx.catalog, name)
    tile = builder.build_tile(
        tile_id=builder.stable_catalog_id(title, fallback="tile", parent_id=target.page_id),
        title=title,
        metric_name=metric_id,
        chart_kind="kpi_card",
        fields={},
    )
    plan = Plan(source, values["choice"] == _NEW, proc, metric_id, metric, target, tile)
    with st.container(border=True):
        st.caption(f"{name}  /  Overview")
        st.metric(title, "—", help="The value appears after the data run.")
        st.write(f"{label} · {source.id} · {', '.join(values['groups']) or 'All events'}")
        if proc and "outcome" in proc:
            st.caption(f"Positive · {values['positive']}   /   Negative · {values['negative']}")
    additions = ["report"]
    if plan.metric:
        additions[:0] = ["calculation", "metric"]
    if plan.create_source:
        additions.insert(0, "source")
    st.caption(f"New items · {', '.join(additions)}. Saving leaves the data unchanged.")
    editor._technical_yaml(
        "Review generated YAML", yaml.safe_dump(plan.changes(), sort_keys=False, allow_unicode=True)
    )
    editor._record_builder_valid_proposal()
    approval = canonical.config_hash([values["revision"], plan.changes()])
    if st.button(
        "Save report", type="primary", key=f"first_report_save_{approval}", icon=":material/save:"
    ):
        columns = [name for name, _ in result.raw_schema]
        editor._record_builder_reviewed()
        try:
            revision = apply_plan(ctx, plan, values["revision"], columns)
        except (ValueError, TypeError, OSError) as exc:
            editor._record_builder_apply_failed(exc)
            raise
        outcome = builder.builder_apply_outcome(
            title, source_ids=[source.id], requires_data_run=bool(proc)
        )
        editor._store_builder_apply_outcome(outcome, metric_id=metric_id, tile_path=plan.path)
        editor._record_builder_applied(outcome)
        editor._queue_builder_widget_cleanup(
            draft_key=_DRAFT,
            widget_prefixes=("first_report_",),
            state_updates={
                _STAGE: 4,
                "first_report_saved": {
                    "tile_path": plan.path,
                    "metric_id": metric_id,
                    "source": source.id,
                    "name": name,
                    "revision": revision,
                },
            },
        )
        _move(4)


def _run(ctx: ValueStreamContext) -> None:
    saved = st.session_state["first_report_saved"]
    if saved["revision"] != canonical.catalog_config_hash(ctx.catalog):
        st.warning(
            "The catalog changed after the report was saved. Check it in the full editor before running."
        )
        return
    source = saved["source"]
    st.success(f"Saved · {saved['name']} / Overview")
    if data_load._render_background_runs(ctx.workspace):
        data_load.poll_background_runs()
        return
    try:
        destination = editor._report_destination(ctx, saved)
    except Exception:
        st.warning("Could not check the report data. Check the latest run in Data Load.")
        st.link_button("Check Data Load", "/data_load?from=builder")
        return
    if destination:
        st.link_button("Open report", destination[1], type="primary", icon=":material/area_chart:")
        return
    st.write(f"Run source {source} to calculate this report. Up-to-date files are skipped.")
    if st.button("Run data", type="primary", icon=":material/play_arrow:"):
        if canonical.catalog_config_hash(load(ctx.workspace)) != canonical.catalog_config_hash(
            ctx.catalog
        ):
            st.error("The catalog changed. Reload before running.")
            return
        data_load._run_one(ctx, source, force=False)


def _render_stage(ctx: ValueStreamContext, stage: int, values: dict[str, Any]) -> None:
    state = st.session_state
    if stage == 1:
        _connect(ctx, values)
    elif stage == 4:
        _run(ctx)
    else:
        source = state["first_report_source"]
        result = editor._source_inspection(ctx, source)
        if result.error_kind or result.key != state["first_report_inspection"]:
            state.pop("first_report_checked", None)
            _move(1)
        if stage == 2:
            _question(ctx, values, source, result)
        else:
            _review(ctx, values, source, result)


def render(ctx: ValueStreamContext) -> None:
    editor._open_page_alert_region()
    editor._begin_source_inspection_scope()
    state = st.session_state
    draft = builder.registered_builder_draft(state, _DRAFT)
    if (
        not draft
        and _STAGE not in state
        and any(page.tiles for board in ctx.catalog.dashboards.dashboards for page in board.pages)
    ):
        # A first-report bookmark may outlive the session that saved the report.
        editor._set_builder_step("Reports / Tiles")
        st.rerun()
    values = dict(state.get(_VALUES) or (draft["draft_payload"] if draft else {}))
    revision = canonical.catalog_config_hash(ctx.catalog)
    values.setdefault("revision", revision)
    stage = state.get(_STAGE, 1)
    if stage in (2, 3) and not editor._sample_is_current(
        state.get("first_report_inspection"), ctx.workspace
    ):
        state.pop("first_report_checked", None)
        st.warning("The sample changed. Load it again before continuing.")
        stage = state[_STAGE] = 1
    state["builder_step"] = _EDITORS[stage - 1]
    with st.container(key="vs_step_heading"):
        st.caption(f"First report · Step {stage} of 4")
        st.subheader(_STEPS[stage - 1], anchor=False)
    editor._focus_step(f"first-{stage}")
    st.progress(stage / 4)
    if stage != 4 and values["revision"] != revision:
        st.warning(
            "The catalog changed. Review your inputs, then restart with the current catalog."
        )
        editor._technical_yaml("Your previous choices", yaml.safe_dump(values, allow_unicode=True))
        st.button("Discard and restart", on_click=_clear)
    else:
        try:
            _render_stage(ctx, stage, values)
        except (ValueError, TypeError, OSError) as exc:
            st.error(str(exc))
    with st.container(horizontal=True):
        if stage in (2, 3) and st.button("Back", icon=":material/arrow_back:"):
            _move(stage - 1)
        st.button("Full editor", on_click=_leave)
        if stage != 4 and values["revision"] == revision:
            st.button("Discard setup", on_click=_discard)
