"""Configuration builder page."""

from __future__ import annotations

import copy
import datetime as dt
import json
from collections import Counter, OrderedDict
from collections.abc import Mapping, MutableMapping
from dataclasses import asdict, dataclass, replace
from difflib import unified_diff
from pathlib import Path
from threading import RLock
from typing import Any, Literal
from urllib.parse import urlencode

import plotly.graph_objects as go  # type: ignore[import-untyped]
import polars as pl
import streamlit as st
import yaml
from streamlit.runtime.state.session_state_proxy import SessionStateProxy

from valuestream.ai.settings import (
    DEFAULT_CHAT_AGENT_PROMPT,
    load_chat_with_data_config,
    load_llm_settings_config,
    write_chat_with_data_config,
)
from valuestream.charts import render_chart
from valuestream.config import canonical as config_canonical
from valuestream.config import model
from valuestream.config.loader import load
from valuestream.config.validate import CatalogValidationResult, validate_catalog
from valuestream.readers.discovery import discover
from valuestream.readers.io import cleanup_temporaries, read
from valuestream.transforms import apply_transforms
from valuestream.ui import (
    builder,
    builder_checkpoint,
    components,
    config_help,
    dimension_profile,
    field_remap,
    forms,
    recipe_library,
)
from valuestream.ui.context import ValueStreamContext, catalog_counts, processors_for_source
from valuestream.ui.data import (
    cached_metric_freshness,
    freshness_grain_for_metric,
    grain_for_tile,
    query_tile,
    tile_to_dict,
)
from valuestream.ui.freshness import latest_run
from valuestream.ui.instrumentation import (
    AuthoringEvent,
    AuthoringOutcome,
    AuthoringStage,
    AuthoringWorkflow,
    record_event,
    start_journey,
)
from valuestream.ui.presentation import humanize_identifier
from valuestream.ui.theme import (
    chart_palette,
    chart_preview_tokens,
    dashboard_theme,
)
from valuestream.utils.logger import get_logger
from valuestream.utils.names import capitalize_fields

logger = get_logger(__name__)

PROCESSOR_KINDS = list(forms.PROCESSOR_KIND_OPTIONS)
ENTITY_SUBJECT_PROCESSOR_KINDS = frozenset(
    {"binary_outcome", "score_distribution", "entity_lifecycle", "entity_set"}
)
METRIC_ACTION_CREATE = "Create Metric"
METRIC_ACTION_EDIT = "Edit Existing Metric"
METRIC_EDIT_SYNC_KEY = "builder_metric_edit_sync"
METRIC_EDIT_SELECTOR_KEY = "builder_metric_select"
METRIC_EDIT_PROCESSOR_KEY = "builder_metric_processor_edit"
METRIC_EDIT_KIND_KEY = "builder_metric_kind_edit"
SOURCE_ACTION_CREATE = "Create New Source"
SOURCE_ACTION_EDIT = "Edit Existing Source"

_MODE_BUTTON_ICONS = {
    SOURCE_ACTION_CREATE: ":material/add_circle:",
    SOURCE_ACTION_EDIT: ":material/edit:",
    "Create New Processor": ":material/add_circle:",
    "Edit Existing Processor": ":material/edit:",
    METRIC_ACTION_CREATE: ":material/add_circle:",
    METRIC_ACTION_EDIT: ":material/edit:",
}


def _set_builder_mode(state_key: str, option: str) -> None:
    st.session_state[state_key] = option


def _mark_metric_edit_sync(source: str) -> None:
    st.session_state[METRIC_EDIT_SYNC_KEY] = source


def _mode_button_selector(
    state_key: str,
    options: list[str],
    *,
    default: str,
    help_key: str,
) -> str:
    """Render create/edit modes as large paired buttons; return the active one.

    The mode value lives in plain session state under ``state_key`` — the same
    key and tokens the segmented control previously bound — so post-apply
    state updates, checkpoints, and tests seeding the key keep working. The
    active option renders as the primary (filled) button; theme.py sizes and
    colors the pair via their ``_mode_button_`` key slugs.
    """

    if st.session_state.get(state_key) not in options:
        st.session_state[state_key] = default
    active = str(st.session_state[state_key])
    columns = st.columns(len(options), gap="small")
    for option, column in zip(options, columns, strict=True):
        column.button(
            option,
            icon=_MODE_BUTTON_ICONS.get(option),
            type="primary" if option == active else "secondary",
            width="stretch",
            key=f"{state_key}_button_{_slug_token(option)}",
            help=config_help.field_help(help_key),
            on_click=_set_builder_mode,
            args=(state_key, option),
        )
    return active


METRIC_CREATE_LIBRARY = "From Recipe Library"
METRIC_CREATE_SCRATCH = "From Scratch"
NEW_TILE_KEY = "__new_tile_draft__"
NEW_TILE_LABEL = "New tile draft"
NEW_DASHBOARD_KEY = "__new_dashboard__"
NEW_PAGE_KEY = "__new_page__"


@dataclass(frozen=True)
class BuilderStepDefinition:
    """One compact Builder navigation step and its user-facing task."""

    label: str
    phase: str
    task: str


BUILDER_STEP_DEFINITIONS = (
    BuilderStepDefinition(
        "Workspace Health", "Define", "Confirm that the current workspace is valid."
    ),
    BuilderStepDefinition("Sources", "Define", "Review how source files become working rows."),
    BuilderStepDefinition(
        "Dimensions",
        "Define",
        "Pick common business dimensions applied to processors as group-by fields.",
    ),
    BuilderStepDefinition(
        "Processors", "Define", "Define the aggregate states computed for each source."
    ),
    BuilderStepDefinition("Metrics", "Model", "Create or maintain decision-ready metrics."),
    BuilderStepDefinition("Reports / Tiles", "Report", "Place metrics into useful report views."),
    BuilderStepDefinition(
        "Chat Review", "Review", "Review the aggregate context available to Chat With Data."
    ),
    BuilderStepDefinition(
        "Settings", "Review", "Review shared workspace defaults and report appearance."
    ),
    BuilderStepDefinition(
        "Export current workspace",
        "Finish",
        "Download the applied catalog or return to an unfinished change.",
    ),
)
BUILDER_STEPS = tuple(step.label for step in BUILDER_STEP_DEFINITIONS)
BUILDER_STEP_BY_LABEL = {step.label: step for step in BUILDER_STEP_DEFINITIONS}
BUILDER_STEP_QUERY_PARAM = "builder_step"
BUILDER_STEP_QUERY_VALUES = dict(
    zip(
        BUILDER_STEPS,
        (
            "health",
            "sources",
            "dimensions",
            "processors",
            "metrics",
            "reports",
            "chat",
            "settings",
            "export",
        ),
        strict=True,
    )
)
BUILDER_STEP_BY_QUERY_VALUE = {
    query_value: step for step, query_value in BUILDER_STEP_QUERY_VALUES.items()
}
BUILDER_LAST_OUTCOME_KEY = "builder_last_apply_outcome"
BUILDER_PENDING_TILE_DELETE_KEY = "builder_tile_delete_draft"
BUILDER_POST_APPLY_CLEANUP_KEY = "builder_post_apply_cleanup"
BUILDER_SOURCE_INSPECTION_SCOPE_KEY = "builder_source_inspection_scope"
VS_SOURCE_CREATE_TOKEN_KEY = "vs_source_create_token"
VS_SOURCE_LAST_MODE_KEY = "vs_source_last_mode"
BUILDER_CHECKPOINT_REVISION_KEY = "builder_checkpoint_revision"
BUILDER_CHECKPOINT_CONTEXT_KEY = "builder_checkpoint_context"
BUILDER_CHECKPOINT_LOADED_WORKSPACE_KEY = "builder_checkpoint_loaded_workspace"
BUILDER_CHECKPOINT_PENDING_KEY = "builder_checkpoint_pending"
BUILDER_CHECKPOINT_BASE_HASH_KEY = "builder_checkpoint_base_catalog_hash"
BUILDER_CHECKPOINT_RECONCILIATION_KEY = "builder_checkpoint_reconciliation"
BUILDER_CHECKPOINT_NOTICE_KEY = "builder_checkpoint_notice"
SOURCE_INSPECTION_SAMPLE_ROWS = dimension_profile.PROFILE_SAMPLE_ROWS
SOURCE_INSPECTION_CACHE_SIZE = 32


@dataclass(frozen=True)
class ReportLibraryGroup:
    """Purpose-led group of chart types shown in the report library."""

    label: str
    icon: str
    description: str
    chart_types: tuple[str, ...]


@dataclass(frozen=True)
class SourceFileIdentity:
    """Path metadata that invalidates a bounded source inspection."""

    path: str
    size: int
    modified_ns: int


@dataclass(frozen=True)
class SourceInspectionKey:
    """Complete identity for one bounded inspection cache entry."""

    workspace: str
    source_hash: str
    files: tuple[SourceFileIdentity, ...]
    limit: int


@dataclass(frozen=True)
class SourceInspectionResult:
    """Only typed schema metadata and a bounded transformed sample."""

    key: SourceInspectionKey
    raw_schema: tuple[tuple[str, str], ...]
    sample: pl.DataFrame | None
    error_kind: str | None = None


_SOURCE_INSPECTION_CACHE: OrderedDict[SourceInspectionKey, SourceInspectionResult] = OrderedDict()
_SOURCE_INSPECTION_CACHE_LOCK = RLock()


REPORT_LIBRARY_GROUPS = {
    "summary": ReportLibraryGroup(
        label="Summary & detail",
        icon=":material/dashboard:",
        description="Headline values, progress indicators, and exact supporting detail.",
        chart_types=("kpi_card", "gauge", "table"),
    ),
    "trend": ReportLibraryGroup(
        label="Trends over time",
        icon=":material/show_chart:",
        description="Change, seasonality, and two-measure movement across time.",
        chart_types=(
            "line",
            "stacked_area",
            "combo",
            "heatmap",
            "descriptive_line",
        ),
    ),
    "compare": ReportLibraryGroup(
        label="Compare & rank",
        icon=":material/leaderboard:",
        description="Category comparisons, contribution, ranking, and uncertainty.",
        chart_types=(
            "bar",
            "waterfall",
            "pareto",
            "interval",
            "bar_polar",
            "experiment_z_score",
            "experiment_odds_ratio",
        ),
    ),
    "explore": ReportLibraryGroup(
        label="Distributions & model quality",
        icon=":material/query_stats:",
        description="Relationships, distributions, and diagnostic curves for model quality.",
        chart_types=(
            "scatter",
            "boxplot",
            "histogram",
            "calibration_curve",
            "roc_curve",
            "precision_recall_curve",
            "gain_curve",
            "lift_curve",
        ),
    ),
    "flow": ReportLibraryGroup(
        label="Flow & composition",
        icon=":material/account_tree:",
        description="Mix, hierarchy, geography, and journey progression.",
        chart_types=(
            "treemap",
            "donut",
            "geo_map",
            "sankey",
            "funnel",
        ),
    ),
    "lifecycle": ReportLibraryGroup(
        label="Customer lifecycle & CLV",
        icon=":material/loyalty:",
        description="RFM segmentation, customer value, exposure, and purchase projections.",
        chart_types=(
            "rfm_density",
            "corr",
            "model",
            "clv_treemap",
            "exposure",
        ),
    ),
}

REPORT_LIBRARY_GROUP_BY_CHART = {
    chart_type: group_id
    for group_id, group in REPORT_LIBRARY_GROUPS.items()
    for chart_type in group.chart_types
}

REPORT_LIBRARY_CHART_DESCRIPTIONS = builder.CHART_DISPLAY_PURPOSES
REPORT_LIBRARY_PILLS_MAX = 12
REPORT_LIBRARY_CHART_LABELS = builder.CHART_DISPLAY_LABELS


def render(ctx: ValueStreamContext) -> None:
    """Render validation-first YAML catalog builders."""
    start_journey(st.session_state, workflow=AuthoringWorkflow.BUILDER)
    with st.sidebar:
        if st.button("Reload catalog", icon=":material/refresh:"):
            st.rerun()

    if _first_report_active():
        st.space("medium")
        _builder_steps(ctx)
        return
    validation = _builder_catalog_validation(ctx)
    components.render_page_header(
        "Configuration Builder",
        "Make one reviewable workspace change at a time, apply it safely, then open a report or refresh data.",
        status="ok" if validation.ok else "warning",
        status_label="Catalog OK" if validation.ok else "Needs review",
    )
    _open_page_alert_region()
    _render_immediate_config_warnings(ctx)
    with st.expander("How this workflow works", expanded=False, icon=":material/help:"):
        st.markdown(
            "1. Edit one object in the current step.\n"
            "2. Review the draft revision and apply it to the workspace.\n"
            "3. Open a report immediately, or use Data Load when aggregate data must be refreshed."
        )
        st.caption(
            "YAML remains the source of behavior. Exact generated definitions stay available "
            "under Technical details."
        )
    _builder_steps(ctx)


def _initialize_builder_checkpoint(ctx: ValueStreamContext) -> None:
    """Load the workspace's recovery copies without mutating live drafts."""

    workspace = str(Path(ctx.workspace).resolve())
    catalog_hash = config_canonical.catalog_config_hash(ctx.catalog)
    previous = st.session_state.get(BUILDER_CHECKPOINT_CONTEXT_KEY)
    previous_workspace = previous.get("workspace") if isinstance(previous, Mapping) else None
    if previous_workspace and previous_workspace != workspace:
        _persist_builder_checkpoint()
        _clear_report_editor_state()
        for key in list(st.session_state):
            if str(key).startswith((_RECIPE_PREFIX, "builder_chat_", "builder_settings_")):
                st.session_state.pop(key, None)
        st.session_state.pop(BUILDER_LAST_OUTCOME_KEY, None)
        st.session_state.pop("builder_setup_return", None)
        for key in list(st.session_state):
            if str(key).startswith(("first_report_", "builder_first_report_")):
                st.session_state.pop(key, None)
        st.session_state.pop(builder.BUILDER_DRAFTS_KEY, None)
        st.session_state.pop(BUILDER_CHECKPOINT_PENDING_KEY, None)
        st.session_state.pop(BUILDER_CHECKPOINT_BASE_HASH_KEY, None)
        st.session_state.pop(BUILDER_CHECKPOINT_RECONCILIATION_KEY, None)
        st.session_state.pop(BUILDER_CHECKPOINT_LOADED_WORKSPACE_KEY, None)
        st.session_state.pop(BUILDER_CHECKPOINT_REVISION_KEY, None)

    st.session_state[BUILDER_CHECKPOINT_CONTEXT_KEY] = {
        "workspace": workspace,
        "catalog_hash": catalog_hash,
    }
    registry = st.session_state.get(builder.BUILDER_DRAFTS_KEY)
    if isinstance(registry, dict) and registry:
        base_hash = st.session_state.get(BUILDER_CHECKPOINT_BASE_HASH_KEY)
        if not isinstance(base_hash, str):
            st.session_state[BUILDER_CHECKPOINT_BASE_HASH_KEY] = catalog_hash
        elif base_hash != catalog_hash:
            st.session_state[BUILDER_CHECKPOINT_RECONCILIATION_KEY] = {
                "saved_hash": base_hash,
                "current_hash": catalog_hash,
            }
        else:
            st.session_state.pop(BUILDER_CHECKPOINT_RECONCILIATION_KEY, None)
    else:
        st.session_state.pop(BUILDER_CHECKPOINT_BASE_HASH_KEY, None)
        st.session_state.pop(BUILDER_CHECKPOINT_RECONCILIATION_KEY, None)

    if st.session_state.get(BUILDER_CHECKPOINT_LOADED_WORKSPACE_KEY) == workspace:
        return
    st.session_state[BUILDER_CHECKPOINT_LOADED_WORKSPACE_KEY] = workspace
    if isinstance(registry, dict) and registry:
        return

    _load_recovery_candidates(workspace, catalog_hash)


def _load_recovery_candidates(workspace: str, catalog_hash: str) -> None:
    """Offer the valid recovery copies without blocking read-only workspaces."""
    try:
        results = builder_checkpoint.recovery_candidates(
            workspace,
            current_catalog_hash=catalog_hash,
            allowed_steps=BUILDER_STEPS,
        )
    except OSError:
        st.session_state[BUILDER_CHECKPOINT_NOTICE_KEY] = "Recovery copies could not be read."
        return
    candidates = []
    for result in results:
        checkpoint = result.checkpoint
        if checkpoint is not None:
            candidates.append(
                {
                    "workspace": workspace,
                    "revision": result.revision,
                    "status": result.status,
                    "saved_at": checkpoint.saved_at,
                    "base_catalog_hash": checkpoint.base_catalog_hash,
                    "current_step": checkpoint.current_step,
                    "drafts": checkpoint.drafts,
                }
            )
    if candidates:
        st.session_state[BUILDER_CHECKPOINT_PENDING_KEY] = candidates
    elif any(result.status == "expired" for result in results):
        st.session_state[BUILDER_CHECKPOINT_NOTICE_KEY] = (
            "An expired Configuration Builder checkpoint was removed."
        )
    elif any(result.status == "invalid" for result in results):
        st.session_state[BUILDER_CHECKPOINT_NOTICE_KEY] = (
            "An unreadable Configuration Builder checkpoint was removed."
        )


def _render_builder_checkpoint_recovery() -> None:
    """Offer an explicit restore/discard decision for a loaded checkpoint."""

    candidates = st.session_state.get(BUILDER_CHECKPOINT_PENDING_KEY)
    if not candidates:
        return
    pending = candidates[0]
    if len(candidates) > 1:
        labels = [
            f"{item['current_step']} · {item['saved_at']:%Y-%m-%d %H:%M:%S} UTC · {item['revision'][:8]}"
            for item in candidates
        ]
        choice = st.selectbox("Recovery copy", range(len(labels)), format_func=labels.__getitem__)
        pending = candidates[choice]
    drafts = pending.get("drafts")
    draft_count = len(drafts) if isinstance(drafts, Mapping) else 0
    reconciliation = pending.get("status") == "reconciliation"
    saved_at = pending.get("saved_at")
    saved_label = (
        saved_at.astimezone(dt.UTC).strftime("%Y-%m-%d %H:%M UTC")
        if isinstance(saved_at, dt.datetime)
        else "an earlier session"
    )
    with st.container(border=True):
        if reconciliation:
            st.warning("Reconciliation required before restoring this Builder checkpoint.")
            st.caption(
                "The workspace catalog changed after the checkpoint was saved. Restore it for "
                "review only: every object must still match its baseline and validate before Apply."
            )
        else:
            st.info("An unapplied Configuration Builder checkpoint is available.")
            st.caption("Restore it to review each draft against the current catalog before Apply.")
        st.caption(f"Saved {saved_label} · {draft_count} draft{'s' if draft_count != 1 else ''}.")
        restore_col, discard_col = st.columns(2)
        restore_col.button(
            "Restore checkpoint",
            icon=":material/restore:",
            type="primary",
            width="stretch",
            on_click=_restore_builder_checkpoint,
            args=(pending,),
        )
        discard_col.button(
            "Discard checkpoint",
            icon=":material/delete_sweep:",
            width="stretch",
            on_click=_discard_builder_checkpoint,
            args=(pending,),
        )


def _render_builder_checkpoint_notice() -> None:
    notice = st.session_state.pop(BUILDER_CHECKPOINT_NOTICE_KEY, None)
    if notice:
        st.info(str(notice))


def _render_builder_checkpoint_reconciliation() -> None:
    reconciliation = st.session_state.get(BUILDER_CHECKPOINT_RECONCILIATION_KEY)
    registry = st.session_state.get(builder.BUILDER_DRAFTS_KEY)
    if not isinstance(reconciliation, Mapping) or not isinstance(registry, dict) or not registry:
        return
    st.warning(
        "Reconciliation required: the catalog changed since these drafts were checkpointed. "
        "Open each draft and confirm its current baseline and validation result before Apply, "
        "or discard it."
    )


def _restore_builder_checkpoint(pending: Mapping[str, Any]) -> None:
    """Restore only the safe registry; object widgets retain their baseline gate."""

    context = st.session_state.get(BUILDER_CHECKPOINT_CONTEXT_KEY)
    if not isinstance(context, Mapping):
        return
    if pending.get("workspace") != context.get("workspace") or st.session_state.get(
        builder.BUILDER_DRAFTS_KEY
    ):
        return
    drafts = pending.get("drafts")
    base_hash = pending.get("base_catalog_hash")
    current_step = pending.get("current_step")
    if not isinstance(drafts, Mapping) or not isinstance(base_hash, str):
        return
    st.session_state[BUILDER_CHECKPOINT_REVISION_KEY] = pending["revision"]
    st.session_state[builder.BUILDER_DRAFTS_KEY] = copy.deepcopy(dict(drafts))
    st.session_state["builder_saved_report_keys"] = [
        key for key in drafts if key.startswith("report:")
    ]
    st.session_state[BUILDER_CHECKPOINT_BASE_HASH_KEY] = base_hash
    if set(drafts) == {"first-report:setup"}:
        _start_first_report()
    elif current_step in BUILDER_STEPS:
        st.session_state["builder_step"] = current_step
        st.session_state["builder_step_jump"] = current_step
    if pending.get("status") == "reconciliation":
        st.session_state[BUILDER_CHECKPOINT_RECONCILIATION_KEY] = {
            "saved_hash": base_hash,
            "current_hash": str(context.get("catalog_hash", "")),
        }
    else:
        st.session_state.pop(BUILDER_CHECKPOINT_RECONCILIATION_KEY, None)
    st.session_state.pop(BUILDER_CHECKPOINT_PENDING_KEY, None)


def _discard_builder_checkpoint(pending: Mapping[str, Any]) -> None:
    """Delete only the selected version, even if another tab has saved since."""
    try:
        builder_checkpoint.sync_session_checkpoint(
            pending["workspace"], revision=pending["revision"], drafts={}
        )
    except (OSError, ValueError):
        st.session_state[BUILDER_CHECKPOINT_NOTICE_KEY] = (
            "The recovery copy could not be discarded."
        )
        return
    st.session_state.pop(BUILDER_CHECKPOINT_LOADED_WORKSPACE_KEY, None)
    st.session_state.pop(BUILDER_CHECKPOINT_PENDING_KEY, None)
    st.session_state.pop(BUILDER_CHECKPOINT_BASE_HASH_KEY, None)
    st.session_state.pop(BUILDER_CHECKPOINT_RECONCILIATION_KEY, None)


def _persist_builder_checkpoint() -> None:
    """Synchronize safe live drafts to the active workspace checkpoint."""

    context = st.session_state.get(BUILDER_CHECKPOINT_CONTEXT_KEY)
    if not isinstance(context, Mapping):
        return
    workspace = context.get("workspace")
    current_hash = context.get("catalog_hash")
    if not isinstance(workspace, str) or not isinstance(current_hash, str):
        return
    registry = st.session_state.get(builder.BUILDER_DRAFTS_KEY)
    if st.session_state.get(BUILDER_CHECKPOINT_PENDING_KEY):
        if not registry:
            return
        # Starting a new draft leaves the offered recovery copies on disk.
        st.session_state.pop(BUILDER_CHECKPOINT_PENDING_KEY, None)
    if not isinstance(registry, dict) or not registry:
        st.session_state.pop(BUILDER_CHECKPOINT_BASE_HASH_KEY, None)
        st.session_state.pop(BUILDER_CHECKPOINT_RECONCILIATION_KEY, None)
    base_hash = st.session_state.get(BUILDER_CHECKPOINT_BASE_HASH_KEY)
    if not isinstance(base_hash, str):
        base_hash = current_hash
        if registry:
            st.session_state[BUILDER_CHECKPOINT_BASE_HASH_KEY] = base_hash
    current_step = str(st.session_state.get("builder_step", BUILDER_STEPS[0]))
    try:
        st.session_state[BUILDER_CHECKPOINT_REVISION_KEY] = (
            builder_checkpoint.sync_session_checkpoint(
                workspace,
                revision=st.session_state.get(BUILDER_CHECKPOINT_REVISION_KEY),
                drafts=registry,
                current_step=current_step if current_step in BUILDER_STEPS else BUILDER_STEPS[0],
                base_catalog_hash=base_hash,
            )
        )
    except (OSError, TypeError, ValueError):
        logger.exception("Failed to persist Configuration Builder checkpoint")
        st.session_state[BUILDER_CHECKPOINT_NOTICE_KEY] = (
            "This session draft is still available, but its recovery checkpoint could not be saved."
        )


def _first_report_active() -> bool:
    return bool(st.session_state.get("builder_first_report_active")) or (
        getattr(st, "query_params", {}).get(BUILDER_STEP_QUERY_PARAM) == "first-report"
    )


def _start_first_report() -> None:
    st.session_state["builder_first_report_active"] = True
    st.session_state.pop("builder_setup_return", None)


def _focus_step(step: str) -> None:
    """Move focus only on navigation. Leave inputs alone during ordinary reruns."""
    previous = st.session_state.get("builder_visible_step")
    st.session_state["builder_visible_step"] = step
    if previous != step:
        focus = st.components.v2.component(
            "vs_builder_step_focus",
            js="""
            export default function() {
              const frame = requestAnimationFrame(() => {
                const heading = document.querySelector('.st-key-vs_step_heading h3');
                if (!heading) return;
                heading.tabIndex = -1;
                heading.focus({preventScroll:true});
                heading.closest('[data-testid="stMain"]')?.scrollTo({top:0,behavior:'instant'});
              });
              return () => cancelAnimationFrame(frame);
            }
            """,
        )
        focus(key=f"builder_focus_{step}")


def _render_first_report(ctx: ValueStreamContext) -> None:
    from valuestream.ui.views import first_report  # noqa: PLC0415

    st.session_state["builder_first_report_active"] = True
    if st.query_params.get(BUILDER_STEP_QUERY_PARAM) != "first-report":
        st.query_params[BUILDER_STEP_QUERY_PARAM] = "first-report"
    _render_builder_checkpoint_recovery()
    _render_builder_checkpoint_notice()
    first_report.render(ctx)


def _builder_steps(ctx: ValueStreamContext) -> None:
    _prune_observed_schemas(ctx)
    _initialize_builder_checkpoint(ctx)
    _consume_builder_post_apply_cleanup()
    if _first_report_active():
        _render_first_report(ctx)
        return
    _render_apply_notice(ctx)
    _render_builder_checkpoint_recovery()
    _render_builder_checkpoint_notice()
    _render_builder_checkpoint_reconciliation()
    steps = list(BUILDER_STEPS)
    next_step = st.session_state.pop("builder_next_step", None)
    if next_step in steps:
        st.session_state["builder_step"] = next_step
        current_step = next_step
    else:
        current_step = st.session_state.get("builder_step")
        if current_step not in steps:
            current_step = _builder_step_from_query_params() or steps[0]
    if current_step not in steps:
        current_step = steps[0]
        st.session_state["builder_step"] = current_step
    st.session_state["builder_step"] = current_step
    _sync_builder_step_query_param(current_step)
    _persist_builder_checkpoint()
    if st.session_state.get("builder_step_jump") != current_step:
        st.session_state["builder_step_jump"] = current_step

    index = steps.index(current_step)
    definition = BUILDER_STEP_BY_LABEL[current_step]
    with components.card():
        task, jump = st.columns([0.60, 0.40], vertical_alignment="center")
        with task:
            st.caption(f"Step {index + 1} of {len(steps)} · {definition.phase}")
            with st.container(key="vs_step_heading"):
                st.subheader(definition.label, anchor=False)
            _focus_step(current_step)
            st.caption(definition.task)
        with jump:
            st.selectbox(
                "Jump to step",
                steps,
                key="builder_step_jump",
                on_change=_apply_builder_jump,
            )
        st.progress((index + 1) / len(steps))
        navigation, action = st.columns([0.60, 0.40], vertical_alignment="center")
        with navigation, st.container(horizontal=True, vertical_alignment="center"):
            _render_step_navigation(current_step)
        with action:
            # Fragments update only the action slot. Navigation keeps its focus order.
            save_slot = st.empty()
            save_slot.caption("")
    _render_setup_shortcut(ctx, current_step)
    draft_slot = st.empty()
    # Claim the cross-fragment draft region on the full app run. Some editor
    # modes return before rendering a draft, then populate it on a fragment
    # rerun after the user changes mode.
    draft_slot.caption("")
    handlers = {
        "Workspace Health": lambda: _health(ctx),
        "Sources": lambda: _source_builder(ctx, save_slot, draft_slot),
        "Processors": lambda: _processor_builder(ctx, save_slot, draft_slot),
        "Dimensions": lambda: _dimensions_builder(ctx, save_slot, draft_slot),
        "Metrics": lambda: _metric_builder(ctx.workspace, ctx.catalog, save_slot, draft_slot),
        "Reports / Tiles": lambda: _tile_builder(ctx.workspace, ctx.catalog, save_slot, draft_slot),
        "Chat Review": lambda: _chat_review(ctx, save_slot, draft_slot),
        "Settings": lambda: _settings_builder(ctx, save_slot, draft_slot),
        "Export current workspace": lambda: _export_current_workspace(ctx, save_slot),
    }
    handlers[current_step]()


def _render_step_navigation(step: str) -> None:
    """Page-level controls stay mounted while individual editors rerun."""
    steps = BUILDER_STEPS
    index = steps.index(step)
    st.button(
        "Back",
        icon=":material/arrow_back:",
        disabled=index == 0,
        key="builder_back",
        on_click=_set_builder_step,
        args=(steps[max(index - 1, 0)],),
    )
    if index + 1 < len(steps):
        st.button(
            "Continue",
            icon=":material/arrow_forward:",
            help=f"Go to {steps[index + 1]} without applying changes.",
            key="builder_continue",
            on_click=_set_builder_step,
            args=(steps[index + 1],),
        )


def _builder_step_from_query_params() -> str | None:
    """Resolve the stable Builder step stored in the current page URL."""

    query_params = getattr(st, "query_params", None)
    if query_params is None:
        return None
    raw = query_params.get(BUILDER_STEP_QUERY_PARAM)
    if isinstance(raw, list | tuple):
        raw = raw[-1] if raw else None
    if not isinstance(raw, str):
        return None
    return BUILDER_STEP_BY_QUERY_VALUE.get(raw.strip().casefold())


def _sync_builder_step_query_param(step: str) -> None:
    """Mirror navigation into the URL so a clean page reload keeps its place."""

    query_value = BUILDER_STEP_QUERY_VALUES.get(step)
    query_params = getattr(st, "query_params", None)
    if query_value is None or query_params is None:
        return
    if query_params.get(BUILDER_STEP_QUERY_PARAM) != query_value:
        query_params[BUILDER_STEP_QUERY_PARAM] = query_value


def _set_builder_step(step: str) -> None:
    """Synchronize contextual Builder navigation before Streamlit reruns."""
    if st.session_state.pop("builder_first_report_active", False):
        _sync_builder_step_query_param(step)
    st.session_state.pop("builder_setup_return", None)
    st.session_state["builder_step"] = step
    st.session_state["builder_step_jump"] = step
    _persist_builder_checkpoint()


def _apply_builder_jump() -> None:
    """Move to the selected outline step on the widget-triggered rerun."""
    selected = st.session_state.get("builder_step_jump")
    if selected in BUILDER_STEPS:
        _set_builder_step(selected)


_EDITOR_STEPS = {
    "source": "Sources",
    "processor": "Processors",
    "dimensions": "Dimensions",
    "metric": "Metrics",
    "recipe": "Metrics",
    "first-report": "First report",
    "report": "Reports / Tiles",
    "report-delete": "Reports / Tiles",
    "chat": "Chat Review",
    "settings": "Settings",
}


def _open_catalog_target(  # noqa: PLR0912
    catalog: model.Catalog, key: str, *, draft: bool = False
) -> None:
    """Select the object before its widgets mount. Never bypass draft validation."""
    kind, _, target = key.partition(":")
    if kind not in _EDITOR_STEPS:
        return
    if kind == "first-report":
        _start_first_report()
        return
    state = st.session_state
    if kind in {"source", "processor"}:
        objects = catalog.pipelines.sources if kind == "source" else catalog.processors.processors
        selected = next((item for item in objects if item.id == target), None)
        if selected is not None:
            state[f"builder_{kind}_select"] = selected
        if kind == "source":
            state["builder_source_mode"] = SOURCE_ACTION_EDIT if selected else SOURCE_ACTION_CREATE
        else:
            state["builder_processor_mode"] = (
                "Edit Existing Processor" if selected else "Create New Processor"
            )
    elif kind in {"recipe", "metric"}:
        creating = kind == "recipe" or target.startswith("new:")
        state["builder_metric_mode"] = METRIC_ACTION_CREATE if creating else METRIC_ACTION_EDIT
        if creating:
            state["builder_metric_creation_method"] = (
                METRIC_CREATE_LIBRARY if kind == "recipe" else METRIC_CREATE_SCRATCH
            )
            state["builder_requested_creation_draft"] = key
        else:
            if target == "repair:processors":
                available = {proc.id for proc in catalog.processors.processors}
                target = next(
                    (
                        name
                        for name, metric in catalog.metrics.metrics.items()
                        if metric.processor not in available
                    ),
                    "",
                )
            state[METRIC_EDIT_SELECTOR_KEY] = target
            state["builder_metric_selected_id"] = target
            _mark_metric_edit_sync("metric")
    elif kind == "report" and draft:
        _open_saved_report(key)
    elif kind in {"report", "report-delete"}:
        state.pop("builder_saved_report_keys", None)
        for field in (
            "builder_tile_search",
            "builder_metric_filter",
            "builder_chart_filter",
            "builder_report_library_purpose",
        ):
            state.pop(field, None)
        state["builder_tile_selection_override"] = target
    _set_builder_step(_EDITOR_STEPS[kind])


def _open_catalog_search_result(catalog: model.Catalog) -> None:
    selected = st.session_state.pop("builder_catalog_lookup", None)
    if selected:
        _open_catalog_target(catalog, selected)


def _render_catalog_search(ctx: ValueStreamContext) -> None:
    catalog = ctx.catalog
    options = {
        f"source:{source.id}": f"Source · {_source_choice_label_edit(source)}"
        for source in catalog.pipelines.sources
    }
    options.update(
        {
            f"processor:{proc.id}": f"Processor · {_processor_choice_label_edit(proc)}"
            for proc in catalog.processors.processors
        }
    )
    options.update(
        {
            f"metric:{name}": f"Metric · {_metric_choice_label(catalog, name)} · {name}"
            for name in catalog.metrics.metrics
        }
    )
    for dashboard in catalog.dashboards.dashboards:
        for page in dashboard.pages:
            for tile in page.tiles:
                path = f"{dashboard.id}/{page.id}/{tile.id}"
                options[f"report:{path}"] = (
                    f"Report · {dashboard.title} / {page.title} / {tile.title} · {path}"
                )
    if options:
        st.selectbox(
            "Find in catalog",
            list(options),
            index=None,
            format_func=options.__getitem__,
            placeholder="Source, processor, metric or report title or ID",
            key="builder_catalog_lookup",
            on_change=_open_catalog_search_result,
            args=(catalog,),
        )


def _render_draft_links(ctx: ValueStreamContext) -> None:
    registry = st.session_state.get(builder.BUILDER_DRAFTS_KEY, {})
    if not registry:
        return
    st.write("#### Unapplied changes")
    for key, entry in registry.items():
        kind, _, target = key.partition(":")
        if kind not in _EDITOR_STEPS:
            continue
        payload = entry.get("draft_payload")
        if (target == "new" or target.startswith("new:")) and isinstance(payload, Mapping):
            tile = payload.get("tile")
            title = tile.get("title") if isinstance(tile, Mapping) else None
            target = str(payload.get("name") or payload.get("id") or title or target)
        if kind == "recipe":
            target = "KPI recipe"
        if kind == "report-delete":
            target = f"Remove {target}"
        st.button(
            f"Review {_EDITOR_STEPS[kind]} · {target}",
            key=f"builder_review_draft_{key}",
            icon=":material/edit_note:",
            on_click=_open_catalog_target,
            args=(ctx.catalog, key),
            kwargs={"draft": True},
        )


def _setup_step(step: str, destination: str) -> None:
    _set_builder_step(step)
    st.session_state["builder_setup_return"] = destination
    if step == "Sources":
        st.session_state["builder_source_mode"] = SOURCE_ACTION_CREATE
    elif step == "Processors":
        st.session_state["builder_processor_mode"] = "Create New Processor"
    elif step == "Metrics":
        st.session_state["builder_metric_mode"] = METRIC_ACTION_CREATE


def _render_setup_shortcut(ctx: ValueStreamContext, current: str) -> None:
    """Offer the first missing prerequisite, retaining the original destination."""
    catalog = ctx.catalog
    destination = st.session_state.get("builder_setup_return", current)
    if current == "Workspace Health" and not any(
        page.tiles for board in catalog.dashboards.dashboards for page in board.pages
    ):
        st.button(
            "Create first report",
            type="primary",
            on_click=_start_first_report,
            icon=":material/add_chart:",
        )
        return
    if destination not in {"Processors", "Dimensions", "Metrics", "Reports / Tiles"}:
        return
    if not catalog.pipelines.sources:
        step, label = "Sources", "Create source"
    elif destination in {"Metrics", "Reports / Tiles"} and not catalog.processors.processors:
        step, label = "Processors", "Create processor"
    elif destination == "Reports / Tiles" and not catalog.metrics.metrics:
        step, label = "Metrics", "Create metric"
    else:
        step, label = destination, f"Return to {destination}"
    if current == step:
        if current == destination:
            st.session_state.pop("builder_setup_return", None)
        else:
            st.caption(f"Apply this change to continue to {destination}.")
        return
    if step == destination:
        st.button(label, on_click=_set_builder_step, args=(step,), icon=":material/arrow_forward:")
    else:
        st.button(label, on_click=_setup_step, args=(step, destination), icon=":material/add:")


def _builder_primary_action_key() -> str:
    """Return one stable primary-action key for the current Builder step."""

    step = str(st.session_state.get("builder_step", "step"))
    return f"builder_primary_{builder.widget_key_fragment(step)}"


class _ApplyActionSlot:
    """Placeholder adapter that gives shared review flows Builder vocabulary."""

    def __init__(self, slot: Any) -> None:
        self._slot = slot

    def empty(self) -> Any:
        return self._slot.empty()

    def button(self, label: str, *args: Any, **kwargs: Any) -> Any:
        del label
        if kwargs.get("disabled"):
            self._slot.caption(
                "Choose the recipe inputs, then select Review changes to enable Apply."
            )
            return False
        kwargs["icon"] = ":material/publish:"
        kwargs["width"] = "stretch"
        return self._slot.button("Apply to workspace", *args, **kwargs)


def _claim_fragment_action_slots(save_slot: Any, draft_slot: Any) -> None:
    """Reserve external action regions during every fragment's initial run."""

    # A discard button callback only stages cleanup. Consume it here, before
    # this fragment creates any editor widgets, so their state can be safely
    # removed and rebuilt without invoking Streamlit commands from a callback.
    _consume_builder_post_apply_cleanup()
    save_slot.empty()
    draft_slot.empty()
    _claim_page_alert_region()


def _opened_form_hash(widget: str, baseline: Any) -> str:
    """Keep the original version as long as this editor's input remains mounted."""
    key = f"{widget}_opened_hash"
    if widget not in st.session_state or key not in st.session_state:
        st.session_state[key] = config_canonical.config_hash(baseline)
    return str(st.session_state[key])


def _render_editor_primary_action(
    *,
    save_slot: Any,
    draft_slot: Any,
    status: builder.BuilderDraftStatus,
    valid: bool,
    widget_prefixes: tuple[str, ...],
    help_text: str,
    preserve_widget_keys: tuple[str, ...] = (),
    invalid_reason: str | None = None,
    hide_invalid_apply: bool = False,
    opened_hash: str | None = None,
) -> bool:
    """Render one canonical draft status and the single active apply action."""
    registered = builder.registered_builder_draft(st.session_state, status.key)
    draft_slot.empty()
    # A full rerun may refresh the catalog while widgets retain an older proposal.
    original_hash = registered.get("baseline_hash") if registered else opened_hash
    stale_form = (
        opened_hash is not None
        and original_hash is not None
        and original_hash != status.baseline_hash
    )
    if status.dirty and (not stale_form or not registered):
        # Another author may have written between opening the form and the first edit.
        proposal = status
        if stale_form and original_hash is not None:
            proposal = replace(status, baseline_hash=original_hash)
        builder.update_builder_draft_registry(
            st.session_state, proposal, widget_prefixes=widget_prefixes
        )
        _persist_builder_checkpoint()
        if stale_form:
            registered = builder.registered_builder_draft(st.session_state, status.key)
    if not status.dirty or stale_form:
        save_slot.empty()
        if registered is not None:
            _render_registered_draft(
                draft_slot=draft_slot,
                status=status,
                registered=registered,
                widget_prefixes=widget_prefixes,
                preserve_widget_keys=preserve_widget_keys,
            )
        return False

    if valid:
        _record_builder_valid_proposal()
    restored = st.session_state.pop("builder_restored_draft_key", None) == status.key

    with draft_slot.container(border=True):
        message_col, discard_col = st.columns([0.71, 0.29], vertical_alignment="center")
        with message_col:
            st.write(f"**Editing draft · revision `{status.revision}`**")
            st.caption(
                ("Restored from this session. " if restored else "Stored for this session. ")
                + (
                    "Ready to apply."
                    if valid
                    else (invalid_reason or "Resolve the highlighted issue before applying.")
                )
            )
        discard_col.button(
            "Discard draft",
            icon=":material/delete_sweep:",
            width="stretch",
            key=f"builder_discard_{builder.widget_key_fragment(status.key)}",
            on_click=_discard_registered_builder_draft,
            args=(status.key, widget_prefixes, preserve_widget_keys),
        )

    if not valid and hide_invalid_apply:
        save_slot.empty()
        return False

    apply_requested = save_slot.button(
        "Apply to workspace",
        type="primary",
        icon=":material/publish:",
        disabled=not valid,
        help=help_text if valid else (invalid_reason or help_text),
        width="stretch",
        key=(
            f"{_builder_primary_action_key()}_{status.key}_{status.revision}"
            if status.key.startswith(("report:", "report-delete:"))
            else _builder_primary_action_key()
        ),
    )
    if apply_requested:
        _record_builder_reviewed()
    return bool(apply_requested)


def _render_registered_draft(
    *,
    draft_slot: Any,
    status: builder.BuilderDraftStatus,
    registered: Mapping[str, Any],
    widget_prefixes: tuple[str, ...],
    preserve_widget_keys: tuple[str, ...],
) -> None:
    """Offer an explicit restore when Streamlit cleaned step-local widget state."""
    if status.key.startswith("report:"):
        draft_slot.button(
            "Review saved report draft",
            key=f"builder_resume_{status.key}",
            on_click=_open_saved_report,
            args=(status.key,),
        )
        return
    revision = str(registered.get("revision", "saved") or "saved")
    same_baseline = registered.get("baseline_hash") == status.baseline_hash
    widget_state = registered.get("widget_state")
    can_restore = same_baseline and isinstance(widget_state, Mapping) and bool(widget_state)
    with draft_slot.container(border=True):
        message_col, restore_col, discard_col = st.columns(
            [0.46, 0.27, 0.27], vertical_alignment="center"
        )
        with message_col:
            st.write(f"**Unapplied draft available · revision `{revision}`**")
            st.caption(
                "Restore the exact session draft before applying it."
                if same_baseline
                else "The persisted object changed after this draft was stored. Discard it to continue."
            )
        if not same_baseline:
            kind = status.key.partition(":")[0]
            with st.expander(f"Compare saved {kind} and draft"):
                if kind == "chat":
                    st.caption("Copy your local guidance before discarding the draft.")
                    st.code(registered["draft_payload"]["agent_prompt"], language="text")
                saved = yaml.safe_dump(status.baseline_payload, allow_unicode=True)
                draft = yaml.safe_dump(registered.get("draft_payload"), allow_unicode=True)
                changes = unified_diff(
                    saved.splitlines(), draft.splitlines(), "Saved", "Draft", lineterm=""
                )
                st.code("\n".join(changes), language="diff")
        restore_col.button(
            "Restore draft",
            icon=":material/restore:",
            disabled=not can_restore,
            width="stretch",
            key=f"builder_restore_{builder.widget_key_fragment(status.key)}",
            on_click=_restore_registered_builder_draft,
            args=(status.key,),
        )
        discard_col.button(
            "Discard draft",
            icon=":material/delete_sweep:",
            width="stretch",
            key=f"builder_discard_available_{builder.widget_key_fragment(status.key)}",
            on_click=_discard_registered_builder_draft,
            args=(status.key, widget_prefixes, preserve_widget_keys),
        )


def _restore_registered_builder_draft(key: str) -> None:
    """Restore shadow widget values in the callback prefix before rerendering."""
    if builder.restore_builder_draft(st.session_state, key):
        st.session_state["builder_restored_draft_key"] = key


_METRIC_DRAFT_PRESERVE_KEYS = (
    "builder_metric_mode",
    "builder_metric_creation_method",
    "builder_metric_pending_refresh",
    "builder_metric_create_counter",
)


def _offer_unfinished_metric_draft(draft_slot: Any) -> None:
    """Surface an in-progress create-metric draft before the form is reopened.

    Leaving the step drops the scratch form's widget values, so on return the
    editor renders empty and the registered draft would only resurface after
    the user re-picked the same processor and kind.  Offering the restore up
    front keeps the "unapplied draft preserved" promise honest.
    """

    raw_registry = st.session_state.get(builder.BUILDER_DRAFTS_KEY)
    registry = raw_registry if isinstance(raw_registry, Mapping) else {}
    key = st.session_state.pop("builder_requested_creation_draft", None)
    if key == _RECIPE_DRAFT:
        return
    if key not in registry:
        key = next((str(k) for k in registry if str(k).startswith("metric:new:")), None)
    if key is None:
        return
    registered = builder.registered_builder_draft(st.session_state, key)
    if registered is None:
        return
    widget_state = registered.get("widget_state")
    can_restore = isinstance(widget_state, Mapping) and bool(widget_state)
    revision = str(registered.get("revision", "saved") or "saved")
    with draft_slot.container(border=True):
        message_col, restore_col, discard_col = st.columns(
            [0.46, 0.27, 0.27], vertical_alignment="center"
        )
        with message_col:
            st.write(f"**Unapplied metric draft available · revision `{revision}`**")
            st.caption("Restore the in-progress metric draft from this session, or discard it.")
        restore_col.button(
            "Restore draft",
            icon=":material/restore:",
            disabled=not can_restore,
            width="stretch",
            key=f"builder_restore_{builder.widget_key_fragment(key)}",
            on_click=_restore_registered_builder_draft,
            args=(key,),
        )
        discard_col.button(
            "Discard draft",
            icon=":material/delete_sweep:",
            width="stretch",
            key=f"builder_discard_available_{builder.widget_key_fragment(key)}",
            on_click=_discard_registered_builder_draft,
            args=(key, ("builder_metric_",), _METRIC_DRAFT_PRESERVE_KEYS),
        )


def _discard_registered_builder_draft(
    key: str,
    widget_prefixes: tuple[str, ...],
    preserve_widget_keys: tuple[str, ...] = (),
) -> None:
    """Stage proposal cleanup for the fragment pass before widgets render."""
    _queue_builder_widget_cleanup(
        draft_key=key,
        widget_prefixes=widget_prefixes,
        preserve_widget_keys=preserve_widget_keys,
        state_updates=(
            {"builder_source_mode": SOURCE_ACTION_CREATE} if key == "source:new" else None
        ),
    )


def _queue_builder_widget_cleanup(
    *,
    draft_key: str,
    widget_prefixes: tuple[str, ...] = (),
    preserve_widget_keys: tuple[str, ...] = (),
    state_updates: Mapping[str, Any] | None = None,
) -> None:
    """Queue a second cleanup before widgets render on the next full run."""

    st.session_state[BUILDER_POST_APPLY_CLEANUP_KEY] = {
        "draft_key": draft_key,
        "widget_prefixes": tuple(widget_prefixes),
        "preserve_widget_keys": tuple(preserve_widget_keys),
        "state_updates": dict(state_updates or {}),
    }


def _queue_builder_post_apply_cleanup(
    *,
    status: builder.BuilderDraftStatus,
    widget_prefixes: tuple[str, ...] = (),
    preserve_widget_keys: tuple[str, ...] = (),
    state_updates: Mapping[str, Any] | None = None,
) -> None:
    """Queue widget cleanup for the full rerun after a successful apply."""

    _queue_builder_widget_cleanup(
        draft_key=status.key,
        widget_prefixes=widget_prefixes,
        preserve_widget_keys=preserve_widget_keys,
        state_updates=state_updates,
    )


def _consume_builder_post_apply_cleanup() -> None:
    """Re-baseline the next full render after apply or explicit discard."""

    raw = st.session_state.pop(BUILDER_POST_APPLY_CLEANUP_KEY, None)
    if not isinstance(raw, Mapping):
        return
    draft_key = str(raw.get("draft_key", ""))
    builder.discard_builder_draft(
        st.session_state,
        draft_key,
        widget_prefixes=tuple(raw.get("widget_prefixes", ())),
        preserve_widget_keys=tuple(raw.get("preserve_widget_keys", ())),
    )
    if draft_key == "source:new":
        st.session_state.pop(VS_SOURCE_SAMPLE_SCHEMAS_KEY, None)
        st.session_state[VS_SOURCE_CREATE_TOKEN_KEY] = (
            int(st.session_state.get(VS_SOURCE_CREATE_TOKEN_KEY, 0)) + 1
        )
    updates = raw.get("state_updates")
    if isinstance(updates, Mapping):
        st.session_state.update(updates)
    _persist_builder_checkpoint()


def _complete_builder_apply(
    *,
    status: builder.BuilderDraftStatus,
    scope: str,
    label: str,
    source_ids: list[str] | tuple[str, ...] = (),
    message: str,
    widget_prefixes: tuple[str, ...] = (),
    preserve_widget_keys: tuple[str, ...] = (),
    state_updates: Mapping[str, Any] | None = None,
) -> None:
    """Record a safe outcome and refresh the catalog after a successful apply."""
    requires_data_run = builder.builder_requires_data_run(
        scope,
        status.baseline_payload,
        status.draft_payload,
    )
    outcome = builder.builder_apply_outcome(
        label,
        source_ids=source_ids,
        requires_data_run=requires_data_run,
    )
    tile_path = (state_updates or {}).get("builder_tile_selection_override")
    _store_builder_apply_outcome(outcome, tile_path=tile_path if scope == "report" else None)
    _record_builder_applied(outcome)
    raw = st.session_state.get(builder.BUILDER_DRAFTS_KEY)
    registry = dict(raw) if isinstance(raw, dict) else {}
    registry.pop(status.key, None)
    st.session_state[builder.BUILDER_DRAFTS_KEY] = registry
    _persist_builder_checkpoint()
    _queue_builder_post_apply_cleanup(
        status=status,
        widget_prefixes=widget_prefixes,
        preserve_widget_keys=preserve_widget_keys,
        state_updates=state_updates,
    )
    st.session_state["builder_apply_notice"] = message
    st.rerun(scope="app")


def _record_builder_valid_proposal() -> None:
    """Emit the first structurally ready Builder proposal without draft details."""
    record_event(
        st.session_state,
        event=AuthoringEvent.VALID_PROPOSAL,
        workflow=AuthoringWorkflow.BUILDER,
        stage=AuthoringStage.DRAFT,
        outcome=AuthoringOutcome.SUCCESS,
        once=True,
    )


def _record_builder_reviewed() -> None:
    """Record the explicit review decision represented by the apply click."""
    record_event(
        st.session_state,
        event=AuthoringEvent.REVIEWED,
        workflow=AuthoringWorkflow.BUILDER,
        stage=AuthoringStage.REVIEW,
        outcome=AuthoringOutcome.SUCCESS,
        once=True,
    )


def _record_builder_apply_failed(exc: Exception) -> None:
    """Emit an allowlisted apply failure without exception or catalog payloads."""
    if isinstance(exc, TimeoutError):
        outcome = AuthoringOutcome.TIMEOUT
    elif isinstance(exc, (PermissionError, ValueError)):
        outcome = AuthoringOutcome.BLOCKED
    else:
        outcome = AuthoringOutcome.ERROR
    record_event(
        st.session_state,
        event=AuthoringEvent.FAILED,
        workflow=AuthoringWorkflow.BUILDER,
        stage=AuthoringStage.APPLY,
        outcome=outcome,
    )


def _render_apply_failure(exc: Exception) -> None:
    """Surface a rolled-back apply at the top of the page.

    Apply buttons sit at the bottom of a long step body, so rendering the
    failure in place puts the reason for the rollback below the fold while the
    page scrolls back to the top. Dialogs keep their own inline errors — the
    modal covers this region.
    """

    _emit_page_alert(str(exc))


def _record_builder_applied(outcome: builder.BuilderApplyOutcome) -> None:
    """Emit the bounded Builder apply event without catalog or sample details."""
    record_event(
        st.session_state,
        event=AuthoringEvent.APPLIED,
        workflow=AuthoringWorkflow.BUILDER,
        stage=AuthoringStage.APPLY,
        outcome=AuthoringOutcome.SUCCESS,
        requires_data_run=outcome.requires_data_run,
    )


def _store_builder_apply_outcome(
    outcome: builder.BuilderApplyOutcome,
    *,
    metric_id: str | None = None,
    tile_path: str | None = None,
) -> None:
    """Keep an unresolved data-refresh requirement ahead of later report-only work."""
    previous = st.session_state.get(BUILDER_LAST_OUTCOME_KEY)
    if isinstance(previous, Mapping) and previous.get("action") == "run_data":
        if not outcome.requires_data_run:
            # Keep the new destination even when an earlier computation is pending.
            saved = dict(previous)
            if tile_path or metric_id:
                saved.update(metric_id=metric_id, tile_path=tile_path)
            st.session_state[BUILDER_LAST_OUTCOME_KEY] = saved
            return
        previous_sources = previous.get("source_ids")
        previous_source_ids = previous_sources if isinstance(previous_sources, list | tuple) else ()
        source_ids = {
            *outcome.source_ids,
            *(str(source_id) for source_id in previous_source_ids),
        }
        outcome = builder.builder_apply_outcome(
            "Workspace changes",
            source_ids=source_ids,
            requires_data_run=True,
        )
    saved = asdict(outcome)
    if metric_id:
        saved["metric_id"] = metric_id
    if tile_path:
        saved["tile_path"] = tile_path
    st.session_state[BUILDER_LAST_OUTCOME_KEY] = saved


def _render_apply_notice(ctx: ValueStreamContext | None = None) -> None:
    notice = st.session_state.pop("builder_apply_notice", None)
    if notice:
        st.success(str(notice), icon=":material/check_circle:")
        outcome = st.session_state.get(BUILDER_LAST_OUTCOME_KEY)
        if isinstance(outcome, Mapping):
            _render_outcome_handoff(ctx)


def _technical_yaml(label: str, text: str) -> None:
    """Keep exact YAML and expression AST available without leading with it."""
    with st.expander(f"Technical details · {label}", expanded=False):
        st.code(text or "{}", language="yaml")


@dataclass(frozen=True)
class MetricReviewSummary:
    """Business-facing explanation of one metric draft."""

    label: str
    processor: str
    kind: str
    description: str
    formula: str
    formula_latex: str
    formula_note: str
    inputs: tuple[str, ...]
    aggregate_basis: str
    presentation: str


def _render_metric_review(metric_name: str, metric_def: Mapping[str, Any]) -> None:
    """Lead metric review with meaning and calculation; keep YAML secondary."""

    summary = _metric_review_summary(metric_name or "metric_id", metric_def)
    st.write("### Review")
    st.caption(
        "Review the business definition and calculation first. Exact generated YAML "
        "remains available below."
    )
    with st.container(border=True):
        st.caption(f"{summary.processor} · {summary.kind}")
        st.write(f"#### {summary.label}")
        st.write(summary.description)
        st.divider()
        st.markdown(_metric_review_markdown(summary))
    _technical_yaml(
        "Generated metric YAML",
        builder.metric_yaml(metric_name or "metric_id", dict(metric_def)),
    )


def _report_destination(
    ctx: ValueStreamContext, outcome: Mapping[str, Any]
) -> tuple[str, str] | None:
    """Resolve the first matching page with aggregate coverage for the changed object."""
    metric_id = outcome.get("metric_id")
    tile_path = outcome.get("tile_path")
    checked: set[tuple[str, str]] = set()
    for dashboard in ctx.catalog.dashboards.dashboards:
        for page in dashboard.pages:
            for tile in page.tiles:
                if metric_id and tile.metric != metric_id:
                    continue
                if tile_path and f"{dashboard.id}/{page.id}/{tile.id}" != tile_path:
                    continue
                metric = ctx.catalog.metrics.metrics.get(tile.metric)
                if metric is None:
                    continue
                grain = freshness_grain_for_metric(metric, grain_for_tile(tile_to_dict(tile)))
                # Coverage is shared by metrics on the same processor and grain.
                pair = (metric.processor, grain)
                if pair in checked:
                    continue
                checked.add(pair)
                fresh = cached_metric_freshness(
                    ctx.workspace, ctx.catalog, tile.metric, grain=grain
                )
                if fresh.latest_period:
                    params = urlencode(
                        {"from": "builder", "dashboard": dashboard.id, "page": page.id}
                    )
                    return page.title, f"/reports?{params}"
    return None


def _start_report_for_metric(metric_id: str | None) -> None:
    st.session_state.pop("builder_saved_report_keys", None)
    _start_new_tile_editor(st.session_state)
    if metric_id:
        st.session_state["builder_tile_seed"] = (None, None, {"metric": metric_id})
    st.session_state["builder_tile_selection_override"] = NEW_TILE_KEY
    _set_builder_step("Reports / Tiles")


def _refresh_outstanding_sources(
    ctx: ValueStreamContext, outcome: Mapping[str, Any]
) -> dict[str, Any]:
    """Reconcile a prior Apply with successful runs, including runs from another tab."""
    sources = set(outcome.get("source_ids") or ())
    if not sources:
        return dict(outcome)
    remaining = []
    for source in ctx.catalog.pipelines.sources:
        if source.id not in sources:
            continue
        run = latest_run(ctx.workspace, source_id=source.id)
        expected = config_canonical.source_computation_hash(ctx.catalog, source.id)
        if run.get("status") != "ok" or run.get("config_hash") != expected:
            remaining.append(source.id)
    updated = builder.builder_apply_outcome(
        str(outcome["label"]), source_ids=remaining, requires_data_run=bool(remaining)
    )
    return {**outcome, **asdict(updated)}


def _render_outcome_handoff(ctx: ValueStreamContext | None = None) -> None:
    """Recommend a concrete report only if its current aggregates are available."""
    raw = st.session_state.get(BUILDER_LAST_OUTCOME_KEY)
    if not isinstance(raw, Mapping):
        return
    if raw.get("action") == "run_data" and ctx is not None:
        if not ctx.catalog.processors.processors:
            if not st.session_state.get("builder_setup_return"):
                st.button(
                    "Create processor",
                    on_click=_setup_step,
                    args=("Processors", "Processors"),
                    key="builder_after_source_add_processor",
                    type="primary",
                )
            return
        try:
            raw = _refresh_outstanding_sources(ctx, raw)
            st.session_state[BUILDER_LAST_OUTCOME_KEY] = raw
        except Exception:
            logger.exception("Could not verify the latest source runs")
            st.warning(
                "Could not verify the latest runs. Check Data Load before starting another run."
            )
            st.link_button(
                "Check Data Load", "/data_load?from=builder", icon=":material/database_upload:"
            )
            return
    if raw.get("action") == "run_data":
        st.warning(f"**Data refresh required · {raw['label']}**\n\n{raw['message']}")
    elif ctx is not None:
        try:
            target = _report_destination(ctx, raw)
            if target:
                title, url = target
                st.link_button("Open report", url, help=title, icon=":material/area_chart:")
                return
            metric_id = raw.get("metric_id")
            referenced = any(
                not metric_id or tile.metric == metric_id
                for dashboard in ctx.catalog.dashboards.dashboards
                for page in dashboard.pages
                for tile in page.tiles
            )
            if not referenced:
                metric = ctx.catalog.metrics.metrics.get(str(metric_id))
                proc = next(
                    (
                        p
                        for p in ctx.catalog.processors.processors
                        if metric and p.id == metric.processor
                    ),
                    None,
                )
                if (
                    not proc
                    or cached_metric_freshness(
                        ctx.workspace, ctx.catalog, str(metric_id), grain=proc.time.grain
                    ).latest_period
                ):
                    st.button(
                        "Create report tile", on_click=_start_report_for_metric, args=(metric_id,)
                    )
                    return
            st.caption("No matching aggregates yet. Load data before opening the report.")
        except Exception:
            logger.exception("Could not check report coverage after Apply")
            st.caption("Could not verify report data. Check Data Load.")
    else:
        return
    st.link_button("Run data", "/data_load?from=builder", icon=":material/database_upload:")


def _report_inventory_tab(catalog: model.Catalog) -> None:
    rows = _report_inventory_rows(catalog)
    if not rows:
        st.info("No report tiles configured yet.")
        return
    components.dataframe_with_search(
        rows,
        key="builder_report_inventory",
        search_columns=["Dashboard", "Page", "Report", "Metric", "Chart"],
        height=520,
        column_order=["Dashboard", "Page", "Report", "Metric", "Chart"],
    )
    if st.toggle(
        "Show technical IDs",
        value=False,
        key="builder_report_inventory_technical_ids",
    ):
        st.dataframe(
            _report_inventory_rows(catalog, technical=True),
            hide_index=True,
            width="stretch",
            height=360,
        )


def _report_inventory_rows(
    catalog: model.Catalog,
    *,
    technical: bool = False,
) -> list[dict[str, str]]:
    """Return searchable report inventory rows with human labels first."""
    rows: list[dict[str, str]] = []
    for dashboard in catalog.dashboards.dashboards:
        for page in dashboard.pages:
            for tile in page.tiles:
                if technical:
                    rows.append(
                        {
                            "Dashboard ID": dashboard.id,
                            "Page ID": page.id,
                            "Tile ID": tile.id,
                            "Metric ID": tile.metric,
                            "Chart kind": tile.chart,
                        }
                    )
                    continue
                metric = catalog.metrics.metrics.get(tile.metric)
                display_label = (
                    str(metric.display.label or "")
                    if metric is not None and metric.display is not None
                    else ""
                )
                rows.append(
                    {
                        "Dashboard": dashboard.title or humanize_identifier(dashboard.id),
                        "Page": page.title or humanize_identifier(page.id),
                        "Report": tile.title or humanize_identifier(tile.id),
                        "Metric": display_label or humanize_identifier(tile.metric),
                        "Chart": builder.chart_kind_label(tile.chart),
                    }
                )
    return rows


def _render_immediate_config_warnings(ctx: ValueStreamContext) -> None:
    warnings = _funnel_stage_warnings(ctx.catalog)
    if not warnings:
        return
    with components.bordered_panel(
        "Processor Configuration Warnings",
        "These issues block valid aggregates and should be fixed before running sources.",
    ):
        for warning in warnings:
            st.warning(warning)


def _funnel_stage_warnings(catalog: model.Catalog) -> list[str]:
    warnings: list[str] = []
    for processor in catalog.processors.processors:
        if not isinstance(processor, model.FunnelProcessor):
            continue
        stages = [stage.model_dump(mode="json") for stage in processor.stages]
        missing = builder.stage_names_missing_when(stages)
        if missing:
            warnings.append(
                f"`{processor.id}` has funnel stage(s) without a `when` expression: "
                f"{', '.join(missing)}. Add a Boolean `when` expression to each stage."
            )
    return warnings


def _health(ctx: ValueStreamContext) -> None:
    _render_catalog_search(ctx)
    _render_draft_links(ctx)
    _begin_source_inspection_scope()
    _render_validation_sample_panel(ctx)
    validation = _builder_catalog_validation(ctx)
    components.key_value_strip(
        [{"label": key, "value": value} for key, value in catalog_counts(ctx).items()],
    )
    components.render_validation_summary(validation.issues, ok=validation.ok)

    with components.bordered_panel(
        "Review Progress", "Configuration areas to check before export."
    ):
        areas = [
            ("Sources", "ready" if ctx.catalog.pipelines.sources else "warning"),
            ("Processors", "ready" if ctx.catalog.processors.processors else "warning"),
            ("Metrics", "ready" if ctx.catalog.metrics.metrics else "warning"),
            ("Reports", "ready" if ctx.catalog.dashboards.dashboards else "warning"),
        ]
        cols = st.columns(len(areas))
        for col, (label, status) in zip(cols, areas, strict=True):
            with col:
                components.status_badge(label, status)


def _builder_catalog_validation(ctx: ValueStreamContext) -> CatalogValidationResult:
    """Validate against physical columns observed from samples in this session."""

    _prune_observed_schemas(ctx)
    observed = _observed_source_columns()
    if not observed:
        return ctx.validation
    return validate_catalog(ctx.catalog, source_columns_by_id=observed)


def catalog_validation_with_observed_sources(
    ctx: ValueStreamContext,
) -> CatalogValidationResult:
    """Return catalog validation enriched by source schemas observed this session."""

    return _builder_catalog_validation(ctx)


def _render_validation_sample_panel(ctx: ValueStreamContext) -> None:
    """Keep bounded sample loading available beside catalog validation."""

    sources = list(ctx.catalog.pipelines.sources)
    if not sources:
        return
    with components.bordered_panel(
        "Validation Sample",
        "Load or reload a bounded source sample before reviewing Catalog Health.",
    ):
        st.caption(
            "Sample-backed validation checks transforms against observed physical fields. "
            "It does not ingest data; observed field names remain available while you move "
            "between Builder steps."
        )
        source = st.selectbox(
            "Validation Source",
            sources,
            format_func=_source_choice_label_edit,
            key="builder_validation_sample_source",
        )
        observed = _observed_source_columns()
        columns = observed.get(source.id, [])
        if st.button(
            "Reload sample" if columns else "Load sample",
            icon=":material/database_search:",
            key=f"builder_validation_load_sample_{source.id}",
        ):
            result = _source_inspection(ctx, source)
            columns = [name for name, _dtype in result.raw_schema] if not result.error_kind else []
            if columns:
                st.rerun()

        if not columns:
            st.caption(
                f"No sample-backed fields are active for `{source.id}`. "
                "Catalog-only validation remains conservative."
            )
            return
        preview = ", ".join(f"`{field}`" for field in columns[:8])
        if len(columns) > 8:
            preview = f"{preview}, +{len(columns) - 8} more"
        st.success(f"Using {len(columns)} observed fields from `{source.id}` for validation.")
        st.caption(f"Observed fields: {preview}")


def render_validation_sample_panel(ctx: ValueStreamContext) -> CatalogValidationResult:
    """Render sample controls and return validation with any observed schemas."""

    _begin_source_inspection_scope()
    _prune_observed_schemas(ctx)
    _render_validation_sample_panel(ctx)
    return catalog_validation_with_observed_sources(ctx)


def _render_default_values_editor(
    rows_key: str,
    editor_key: str,
    field_options: list[str],
) -> None:
    picker_key = f"{editor_key}_field_picker"
    picker_col, action_col = st.columns([0.78, 0.22], vertical_alignment="bottom")
    selected_fields = picker_col.multiselect(
        "Add Field",
        field_options,
        accept_new_options=True,
        key=picker_key,
        placeholder="Select existing or type new",
        help=config_help.field_help("default.field"),
    )
    action_col.button(
        "Add",
        icon=":material/add:",
        disabled=not selected_fields,
        key=f"{picker_key}_add",
        on_click=components.add_default_fields_from_picker,
        args=(rows_key, picker_key, editor_key),
    )
    default_frame = builder.editor_frame(
        st.session_state.get(rows_key, []),
        ["Field", "Default Value", "Enabled"],
        builder.blank_default_row,
    )
    if default_frame.is_empty():
        st.info("No default values yet — choose a field above or add a row below.")
    edited_defaults = st.data_editor(
        components.pinned_editor_input(editor_key, default_frame),
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key=editor_key,
        column_config={
            "Field": st.column_config.TextColumn(
                "Field", width="medium", help=config_help.field_help("default.field")
            ),
            "Default Value": st.column_config.TextColumn(
                "Default Value",
                width="medium",
                help=config_help.field_help("default.value"),
            ),
            "Enabled": st.column_config.CheckboxColumn(
                "Enabled",
                width="small",
                default=True,
                help=config_help.field_help("row.enabled"),
            ),
        },
    )
    st.session_state[rows_key] = builder.normalize_editor_rows(edited_defaults)


_FILTER_LOGIC_MODES = ["Basic", "Advanced"]
_FILTER_COMBINE_OPTIONS = ["AND", "OR"]


def _filter_logic_mode(rows_key: str) -> str:
    mode = str(st.session_state.get(f"{rows_key}_logic_mode") or "Basic")
    return mode if mode in _FILTER_LOGIC_MODES else "Basic"


def _seed_filter_editor_state(rows_key: str, state: dict[str, Any] | None) -> None:
    """Seed rows and logic keys once per editor from decompiled catalog state."""

    if rows_key in st.session_state:
        return
    resolved = state or {"rows": [], "mode": "Basic", "combine": "AND", "formula": ""}
    st.session_state[rows_key] = list(resolved["rows"])
    st.session_state[f"{rows_key}_logic_mode"] = resolved["mode"]
    st.session_state[f"{rows_key}_combine"] = resolved["combine"]
    st.session_state[f"{rows_key}_formula"] = resolved["formula"]


def _compiled_filter_expression(rows_key: str) -> dict[str, Any] | None:
    """Compile the filter editor's rows honoring its Basic/Advanced logic."""

    rows = builder.normalize_editor_rows(st.session_state.get(rows_key, []))
    if _filter_logic_mode(rows_key) == "Advanced":
        formula = str(st.session_state.get(f"{rows_key}_formula", "") or "")
        if not formula.strip() and builder.compile_condition_rows(rows, combine="all") is None:
            return None
        return builder.compile_condition_formula(rows, formula)
    combine = "any" if str(st.session_state.get(f"{rows_key}_combine", "AND")) == "OR" else "all"
    return builder.compile_condition_rows(rows, combine=combine)


def _render_filter_logic_controls(rows_key: str) -> None:
    """Render the Basic/Advanced switch plus its combine or formula input."""

    mode_key = f"{rows_key}_logic_mode"
    mode_widget = f"{mode_key}_control"
    mode_kwargs: dict[str, Any] = {"key": mode_widget}
    if mode_widget not in st.session_state:
        mode_kwargs["default"] = _filter_logic_mode(rows_key)
    mode = st.segmented_control(
        "Condition logic",
        _FILTER_LOGIC_MODES,
        help=config_help.field_help("filter.logic_mode"),
        **mode_kwargs,
    ) or _filter_logic_mode(rows_key)
    st.session_state[mode_key] = mode
    combine_key = f"{rows_key}_combine"
    if mode == "Basic":
        combine_widget = f"{combine_key}_control"
        combine_kwargs: dict[str, Any] = {"key": combine_widget}
        if combine_widget not in st.session_state:
            combine_kwargs["index"] = builder.option_index(
                _FILTER_COMBINE_OPTIONS, st.session_state.get(combine_key, "AND")
            )
        combine = st.selectbox(
            "Combine condition rows",
            _FILTER_COMBINE_OPTIONS,
            help=config_help.field_help("filter.combine"),
            **combine_kwargs,
        )
        st.session_state[combine_key] = combine
        return
    formula_key = f"{rows_key}_formula"
    if not str(st.session_state.get(formula_key, "") or "").strip():
        rows = builder.normalize_editor_rows(st.session_state.get(rows_key, []))
        joiner = " OR " if str(st.session_state.get(combine_key, "AND")) == "OR" else " AND "
        st.session_state[formula_key] = joiner.join(f"E{index + 1}" for index in range(len(rows)))
        st.session_state.pop(f"{formula_key}_input", None)
    formula_widget = f"{formula_key}_input"
    formula_kwargs: dict[str, Any] = {"key": formula_widget}
    if formula_widget not in st.session_state:
        formula_kwargs["value"] = str(st.session_state.get(formula_key, "") or "")
    formula = st.text_input(
        "Logic formula",
        help=config_help.field_help("filter.formula"),
        **formula_kwargs,
    )
    st.session_state[formula_key] = formula


def _render_filter_rows_editor(
    rows_key: str,
    editor_key: str,
    filter_frame: Any,
    field_options: list[str],
    *,
    value_width: Literal["medium", "large"] = "large",
) -> None:
    if getattr(filter_frame, "is_empty", lambda: False)():
        st.info("No filters yet — add a row below when the source needs one.")
    pinned_filters: pl.DataFrame = components.pinned_editor_input(editor_key, filter_frame)
    edited_filters = st.data_editor(
        pinned_filters,
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key=editor_key,
        column_config={
            "Ref": st.column_config.TextColumn(
                "Ref",
                width="small",
                disabled=True,
                help=config_help.field_help("filter.ref"),
            ),
            "Field": st.column_config.SelectboxColumn(
                "Field",
                options=field_options,
                required=False,
                width="medium",
                help=config_help.field_help("filter.field"),
            ),
            "Operator": st.column_config.SelectboxColumn(
                "Operator",
                options=builder.FILTER_OPERATORS,
                required=False,
                width="small",
                help=config_help.field_help("filter.operator"),
            ),
            "Value": st.column_config.TextColumn(
                "Value", width=value_width, help=config_help.field_help("filter.value")
            ),
            "Enabled": st.column_config.CheckboxColumn(
                "Enabled",
                width="small",
                default=True,
                help=config_help.field_help("row.enabled"),
            ),
        },
    )
    rows = builder.normalize_editor_rows(edited_filters)
    displayed_refs = [str(row.get("Ref", "") or "") for row in rows]
    rows = builder.label_condition_rows(rows)
    st.session_state[rows_key] = rows
    if displayed_refs != [row["Ref"] for row in rows]:
        # A row was added or removed, so rebuild the pinned frame — visible
        # E-labels must keep matching the formula's row references.
        components.clear_pinned_editor(editor_key)
        st.rerun()
    _render_filter_logic_controls(rows_key)
    try:
        _compiled_filter_expression(rows_key)
    except ValueError as exc:
        st.error(f"Filter logic: {exc}")


def _render_calculated_rows_editor(
    calc_key: str,
    editor_key: str,
    calculation_frame: Any,
    field_options: list[str],
) -> bool:
    if getattr(calculation_frame, "is_empty", lambda: False)():
        st.info("No calculated fields yet — add a row below when you need one.")
    edited_calcs = st.data_editor(
        components.pinned_editor_input(editor_key, calculation_frame),
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key=editor_key,
        column_config={
            "Name": st.column_config.TextColumn(
                "Name", width="small", help=config_help.field_help("calculation.name")
            ),
            "Mode": st.column_config.SelectboxColumn(
                "Mode",
                options=builder.CALCULATION_MODES,
                default="AST YAML",
                width="medium",
                help=config_help.field_help("calculation.mode"),
            ),
            "Left": st.column_config.TextColumn(
                "Left", width="medium", help=config_help.field_help("calculation.left")
            ),
            "Right Kind": st.column_config.SelectboxColumn(
                "Right Kind",
                options=["Field", "Literal"],
                default="Field",
                width="small",
                help=config_help.field_help("calculation.right_kind"),
            ),
            "Right": st.column_config.TextColumn(
                "Right", width="medium", help=config_help.field_help("calculation.right")
            ),
            "Expression": st.column_config.TextColumn(
                "Expression preview",
                width="large",
                disabled=True,
                help=config_help.field_help("calculation.expression"),
            ),
            "Enabled": st.column_config.CheckboxColumn(
                "Enabled",
                width="small",
                default=True,
                help=config_help.field_help("row.enabled"),
            ),
        },
    )
    rows = builder.normalize_editor_rows(edited_calcs)
    st.session_state[calc_key] = rows
    excluded = [
        str(row.get("Name", "")).strip() or f"row {index + 1}"
        for index, row in enumerate(rows)
        if not builder.editor_row_enabled(row.get("Enabled"))
    ]
    if excluded:
        st.caption("Excluded from generated YAML: " + ", ".join(excluded))

    validations = _calculated_expression_validations(rows)
    active_index = _render_focused_calculated_expression_editor(
        calc_key,
        editor_key,
        rows,
        validations,
        field_options,
    )
    st.session_state[f"{calc_key}_expression_pending"] = any(
        _calculated_expression_has_pending_draft(editor_key, index, row)
        for index, row in enumerate(rows)
    )
    for row_index, validation in validations.items():
        if validation.valid or row_index == active_index:
            continue
        label = str(rows[row_index].get("Name", "")).strip() or f"row {row_index + 1}"
        for message in validation.messages:
            st.error(f"{label}: {message}")

    valid = all(validation.valid for validation in validations.values())
    if valid:
        _technical_yaml(
            "Generated calculated transforms",
            yaml.safe_dump(
                {"transforms": builder.build_derive_column_transforms(rows)},
                sort_keys=False,
            ),
        )
    return valid


def _calculated_expression_validations(
    rows: list[dict[str, Any]],
) -> dict[int, builder.CalculatedExpressionValidation]:
    """Validate enabled custom-expression rows that have a field name."""

    return {
        index: builder.validate_calculated_expression(
            str(row.get("Mode", "") or "AST YAML"),
            str(row.get("Expression", "") or ""),
        )
        for index, row in enumerate(rows)
        if builder.editor_row_enabled(row.get("Enabled"))
        and str(row.get("Name", "")).strip()
        and str(row.get("Mode", "") or "AST YAML") in {"AST YAML", "Polars"}
    }


def _render_focused_calculated_expression_editor(  # noqa: PLR0912, PLR0915
    calc_key: str,
    editor_key: str,
    rows: list[dict[str, Any]],
    validations: Mapping[int, builder.CalculatedExpressionValidation],
    field_options: list[str],
) -> int | None:
    """Render a multiline, explicit-commit editor for custom expressions."""

    expression_rows = [
        index
        for index, row in enumerate(rows)
        if str(row.get("Mode", "") or "AST YAML") in {"AST YAML", "Polars"}
    ]
    if not expression_rows:
        st.caption("Choose AST YAML or Polars mode on a row to open its expression editor.")
        return None

    notice_key = f"{editor_key}_expression_notice"
    notice = st.session_state.pop(notice_key, None)
    if isinstance(notice, tuple) and len(notice) == 2:
        level, message = notice
        if level == "success":
            st.success(str(message), icon=":material/check_circle:")
        else:
            st.error(str(message))

    selection_key = f"{editor_key}_expression_row"
    if st.session_state.get(selection_key) not in expression_rows:
        st.session_state.pop(selection_key, None)
    first_invalid = next(
        (
            index
            for index in expression_rows
            if index in validations and not validations[index].valid
        ),
        expression_rows[0],
    )
    pending_count = sum(
        _calculated_expression_has_pending_draft(editor_key, index, row)
        for index, row in enumerate(rows)
    )
    with st.container(border=True):
        st.write("#### Focused expression editor")
        st.caption(
            "Work here is preserved across reruns and "
            "changes the calculated row only when you choose Apply expression."
        )
        if pending_count:
            st.warning(
                f"{pending_count} unapplied expression edit"
                f"{'s are' if pending_count != 1 else ' is'} preserved in this step."
            )
        selection_has_state = selection_key in st.session_state
        active_index = st.selectbox(
            "Calculated field",
            expression_rows,
            index=None if selection_has_state else expression_rows.index(first_invalid),
            format_func=lambda index: _calculated_expression_row_label(index, rows[index]),
            key=selection_key,
            help="Choose the row whose AST YAML or Polars expression you want to edit.",
        )
        if active_index is None:
            return None
        active_row_index = int(active_index)
        row = rows[active_row_index]
        mode = str(row.get("Mode", "") or "AST YAML")
        draft_key = _calculated_expression_draft_key(editor_key, active_row_index)
        input_key = f"{draft_key}_input"
        current_expression = str(row.get("Expression", "") or "")
        if draft_key not in st.session_state:
            st.session_state[draft_key] = current_expression
        if input_key not in st.session_state:
            st.session_state[input_key] = st.session_state[draft_key]

        if mode == "AST YAML":
            _render_visual_case_builder(
                draft_key=draft_key,
                input_key=input_key,
                notice_key=notice_key,
                field_options=_condition_field_options(field_options, rows, active_row_index),
            )
        with st.expander("Manual Editor", expanded=False):
            working_expression = st.text_area(
                f"{mode} expression direct editor",
                height=260,
                key=input_key,
                placeholder=builder.calculated_expression_example(mode),
                help=config_help.field_help("calculation.expression"),
                on_change=_capture_calculated_expression_draft,
                args=(input_key, draft_key),
            )
            validation = builder.validate_calculated_expression(mode, working_expression)
            changed = str(working_expression) != current_expression
            if changed:
                st.warning("Working expression is not applied yet. Apply it or cancel explicitly.")
            if validation.valid:
                st.success(
                    "Expression is valid and ready to apply."
                    if changed
                    else "The applied expression is valid.",
                    icon=":material/check_circle:",
                )
            else:
                for message in validation.messages:
                    st.error(message)
                if validation.technical_details:
                    with st.expander("Technical details", expanded=False):
                        st.code(validation.technical_details, language="text")

        st.caption("Copy-ready example")
        st.code(
            builder.calculated_expression_example(mode),
            language="python" if mode == "Polars" else "yaml",
        )
        cancel_col, apply_col = st.columns(2)
        cancel_col.button(
            "Cancel changes",
            icon=":material/close:",
            disabled=not changed,
            width="stretch",
            key=f"{editor_key}_expression_cancel_{active_index}",
            on_click=_cancel_calculated_expression_draft,
            args=(draft_key, input_key),
        )
        apply_col.button(
            "Apply expression",
            type="primary",
            icon=":material/check:",
            disabled=not changed or not validation.valid,
            width="stretch",
            key=f"{editor_key}_expression_apply_{active_index}",
            on_click=_apply_calculated_expression_draft,
            args=(calc_key, editor_key, active_row_index),
            kwargs={"draft_key": draft_key, "input_key": input_key, "notice_key": notice_key},
        )
    return active_row_index


def _calculated_expression_row_label(index: int, row: Mapping[str, Any]) -> str:
    name = str(row.get("Name", "")).strip() or f"Untitled row {index + 1}"
    mode = str(row.get("Mode", "") or "AST YAML")
    status = "excluded" if not builder.editor_row_enabled(row.get("Enabled")) else mode
    return f"{name} · {status}"


def _calculated_expression_draft_key(editor_key: str, row_index: int) -> str:
    return f"{editor_key}_expression_draft_{row_index}"


def _calculated_expression_has_pending_draft(
    editor_key: str,
    row_index: int,
    row: Mapping[str, Any],
) -> bool:
    draft_key = _calculated_expression_draft_key(editor_key, row_index)
    return draft_key in st.session_state and str(st.session_state[draft_key]) != str(
        row.get("Expression", "") or ""
    )


def _capture_calculated_expression_draft(input_key: str, draft_key: str) -> None:
    """Shadow the textarea value so navigation cannot trigger widget cleanup loss."""

    st.session_state[draft_key] = str(st.session_state.get(input_key, "") or "")


def _cancel_calculated_expression_draft(draft_key: str, input_key: str) -> None:
    """Discard only the focused textarea's working value."""

    st.session_state.pop(draft_key, None)
    st.session_state.pop(input_key, None)


def _apply_calculated_expression_draft(
    calc_key: str,
    editor_key: str,
    row_index: int,
    *,
    draft_key: str,
    input_key: str,
    notice_key: str,
) -> None:
    """Commit one validated textarea draft to the calculated-row overview."""

    rows = builder.normalize_editor_rows(st.session_state.get(calc_key, []))
    if row_index < 0 or row_index >= len(rows):
        st.session_state[notice_key] = (
            "error",
            "That calculated row no longer exists. Reopen the intended row and try again.",
        )
        return
    row = rows[row_index]
    mode = str(row.get("Mode", "") or "AST YAML")
    working_expression = str(st.session_state.get(draft_key, "") or "")
    validation = builder.validate_calculated_expression(mode, working_expression)
    if not validation.valid:
        st.session_state[notice_key] = (
            "error",
            "The expression is still invalid. Resolve the highlighted issue before applying it.",
        )
        return
    row["Expression"] = working_expression
    row["Enabled"] = builder.editor_row_enabled(row.get("Enabled"))
    st.session_state[calc_key] = rows
    st.session_state.pop(editor_key, None)
    st.session_state.pop(draft_key, None)
    st.session_state.pop(input_key, None)
    st.session_state[notice_key] = ("success", "Expression applied to the calculated row.")


_VISUAL_SHAPE_CASE = "Case / when value"
_VISUAL_SHAPE_CONDITION = "Boolean condition (true/false)"
_VISUAL_COMBINE_ALL = "All condition rows (AND)"
_VISUAL_COMBINE_ANY = "Any condition row (OR)"
_VISUAL_VALUE_KINDS = ["Literal", "Field"]


def _condition_field_options(
    field_options: list[str],
    rows: list[dict[str, Any]],
    active_index: int,
) -> list[str]:
    """Source fields plus the other calculated-field names, for condition rows."""

    calculated_names = [
        str(row.get("Name", "")).strip()
        for index, row in enumerate(rows)
        if index != active_index and str(row.get("Name", "")).strip()
    ]
    return builder.dedupe([*field_options, *calculated_names])


def _sync_visual_builder_with_draft(base: str, draft_key: str) -> bool:
    """Mirror the working draft expression into the visual-builder widgets.

    Runs whenever the draft text changes from outside the builder (first
    render, row apply/cancel, manual-editor edits) and seeds every visual
    widget from the decompiled AST. YAML the builder itself generated is
    skipped so Generate does not renormalize in-progress rows. Returns
    ``False`` when a non-empty draft cannot be represented, so the caller can
    say the builder does not reflect the working expression.
    """

    text = str(st.session_state.get(draft_key, "") or "")
    signature_key = f"{base}_signature"
    mirrors_key = f"{base}_mirrors_draft"
    # Widget-bound values (shape, branches, kinds) are cleaned up whenever the
    # row is not rendered for one rerun, so a matching signature alone is not
    # enough — the shape key doubles as the widgets-still-alive sentinel.
    widgets_alive = f"{base}_shape" in st.session_state
    if st.session_state.get(signature_key) == text and widgets_alive:
        return bool(st.session_state.get(mirrors_key, True))
    freshly_generated = widgets_alive and text == st.session_state.get(
        f"{base}_generated_signature"
    )
    st.session_state[signature_key] = text
    mirrors = True
    if text.strip() and not freshly_generated:
        state = builder.visual_case_state_from_expression(text)
        if state is None:
            mirrors = False
        else:
            _apply_visual_builder_state(base, state)
    st.session_state[mirrors_key] = mirrors
    return mirrors


def _apply_visual_builder_state(base: str, state: dict[str, Any]) -> None:
    """Replace every visual-builder widget value with decompiled state."""

    branches = list(state.get("branches", []))
    st.session_state[f"{base}_shape"] = (
        _VISUAL_SHAPE_CONDITION if state.get("shape") == "condition" else _VISUAL_SHAPE_CASE
    )
    st.session_state[f"{base}_branches"] = max(1, len(branches))
    for index in range(builder.VISUAL_CASE_MAX_BRANCHES):
        components.clear_pinned_editor(f"{base}_b{index}_editor")
        if index >= len(branches):
            for suffix in ("rows", "combine", "then_kind", "then_value"):
                st.session_state.pop(f"{base}_b{index}_{suffix}", None)
            continue
        branch = branches[index]
        st.session_state[f"{base}_b{index}_rows"] = [dict(row) for row in branch.get("rows", [])]
        st.session_state[f"{base}_b{index}_combine"] = (
            _VISUAL_COMBINE_ANY if branch.get("combine") == "any" else _VISUAL_COMBINE_ALL
        )
        st.session_state[f"{base}_b{index}_then_kind"] = str(branch.get("then_kind") or "Literal")
        st.session_state[f"{base}_b{index}_then_value"] = str(branch.get("then_value") or "")
    st.session_state[f"{base}_else_kind"] = str(state.get("else_kind") or "Literal")
    st.session_state[f"{base}_else_value"] = str(state.get("else_value") or "")


def _render_visual_case_builder(
    *,
    draft_key: str,
    input_key: str,
    notice_key: str,
    field_options: list[str],
) -> None:
    """Structured case/when and condition-chain authoring for AST YAML rows."""

    base = f"{draft_key}_visual"
    mirrors_draft = _sync_visual_builder_with_draft(base, draft_key)
    with st.expander("Visual builder · conditions and case/when", expanded=True):
        st.caption(
            "Compose the expression from condition rows and result values — no YAML typing. "
            "Generate expression fills the editor above; review the YAML and choose "
            "Apply expression to commit it."
        )
        if not mirrors_draft:
            st.info(
                "The working expression uses features beyond this builder (nested "
                "logic, computed values, or unsupported operations), so it is not "
                "mirrored here. Generate expression replaces it after review.",
                icon=":material/info:",
            )
        if f"{base}_branches" not in st.session_state:
            st.session_state[f"{base}_branches"] = 1
        shape = st.selectbox(
            "Build",
            [_VISUAL_SHAPE_CASE, _VISUAL_SHAPE_CONDITION],
            key=f"{base}_shape",
            help=config_help.field_help("calculation.visual_shape"),
        )
        boolean_only = shape == _VISUAL_SHAPE_CONDITION
        if boolean_only:
            branch_count = 1
        else:
            branch_count = int(
                st.number_input(
                    "Branches",
                    min_value=1,
                    max_value=builder.VISUAL_CASE_MAX_BRANCHES,
                    key=f"{base}_branches",
                    help=config_help.field_help("calculation.visual_branches"),
                )
            )
        for index in range(branch_count):
            _render_visual_case_branch(
                base,
                index,
                field_options=field_options,
                boolean_only=boolean_only,
            )
        if not boolean_only:
            st.write("**Else**")
            kind_col, value_col = st.columns([0.3, 0.7], vertical_alignment="bottom")
            kind_col.selectbox(
                "Else kind",
                _VISUAL_VALUE_KINDS,
                key=f"{base}_else_kind",
                help=config_help.field_help("calculation.visual_value_kind"),
            )
            value_col.text_input(
                "Else value",
                key=f"{base}_else_value",
                help=config_help.field_help("calculation.visual_else_value"),
            )
        st.button(
            "Generate expression",
            icon=":material/magic_button:",
            key=f"{base}_generate",
            on_click=_generate_visual_case_expression,
            args=(base, branch_count, boolean_only),
            kwargs={"draft_key": draft_key, "input_key": input_key, "notice_key": notice_key},
        )


def _render_visual_case_branch(
    base: str,
    index: int,
    *,
    field_options: list[str],
    boolean_only: bool,
) -> None:
    rows_key = f"{base}_b{index}_rows"
    if rows_key not in st.session_state:
        st.session_state[rows_key] = [builder.blank_filter_row()]
    st.write("**Condition**" if boolean_only else f"**Branch {index + 1}**")
    condition_frame = builder.editor_frame(
        st.session_state[rows_key],
        ["Field", "Operator", "Value", "Enabled"],
        builder.blank_filter_row,
    )
    edited = st.data_editor(
        components.pinned_editor_input(f"{base}_b{index}_editor", condition_frame),
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key=f"{base}_b{index}_editor",
        column_config={
            "Field": st.column_config.SelectboxColumn(
                "Field",
                options=field_options,
                required=False,
                width="medium",
                help=config_help.field_help("filter.field"),
            ),
            "Operator": st.column_config.SelectboxColumn(
                "Operator",
                options=builder.FILTER_OPERATORS,
                required=False,
                width="small",
                help=config_help.field_help("filter.operator"),
            ),
            "Value": st.column_config.TextColumn(
                "Value", width="large", help=config_help.field_help("filter.value")
            ),
            "Enabled": st.column_config.CheckboxColumn(
                "Enabled",
                width="small",
                default=True,
                help=config_help.field_help("row.enabled"),
            ),
        },
    )
    st.session_state[rows_key] = builder.normalize_editor_rows(edited)
    if boolean_only:
        st.selectbox(
            "Combine condition rows",
            [_VISUAL_COMBINE_ALL, _VISUAL_COMBINE_ANY],
            key=f"{base}_b{index}_combine",
            help=config_help.field_help("calculation.visual_combine"),
        )
        return
    combine_col, kind_col, value_col = st.columns([0.4, 0.25, 0.35], vertical_alignment="bottom")
    combine_col.selectbox(
        "Combine condition rows",
        [_VISUAL_COMBINE_ALL, _VISUAL_COMBINE_ANY],
        key=f"{base}_b{index}_combine",
        help=config_help.field_help("calculation.visual_combine"),
    )
    kind_col.selectbox(
        "Then kind",
        _VISUAL_VALUE_KINDS,
        key=f"{base}_b{index}_then_kind",
        help=config_help.field_help("calculation.visual_value_kind"),
    )
    value_col.text_input(
        "Then value",
        key=f"{base}_b{index}_then_value",
        help=config_help.field_help("calculation.visual_value"),
    )


def _visual_branch_combine(base: str, index: int) -> str:
    label = str(st.session_state.get(f"{base}_b{index}_combine", "") or "")
    return "any" if label == _VISUAL_COMBINE_ANY else "all"


def _compile_visual_builder_state(
    base: str,
    branch_count: int,
    boolean_only: bool,
) -> dict[str, Any]:
    if boolean_only:
        condition = builder.compile_condition_rows(
            builder.normalize_editor_rows(st.session_state.get(f"{base}_b0_rows", [])),
            combine=_visual_branch_combine(base, 0),
        )
        if condition is None:
            raise ValueError("add at least one complete condition row (field and operator)")
        return condition
    branches = [
        {
            "conditions": builder.normalize_editor_rows(
                st.session_state.get(f"{base}_b{index}_rows", [])
            ),
            "combine": _visual_branch_combine(base, index),
            "then_kind": str(st.session_state.get(f"{base}_b{index}_then_kind", "") or "Literal"),
            "then_value": st.session_state.get(f"{base}_b{index}_then_value", ""),
        }
        for index in range(branch_count)
    ]
    return builder.compile_case_expression(
        branches,
        else_kind=str(st.session_state.get(f"{base}_else_kind", "") or "Literal"),
        else_value=st.session_state.get(f"{base}_else_value", ""),
    )


def _generate_visual_case_expression(
    base: str,
    branch_count: int,
    boolean_only: bool,
    *,
    draft_key: str,
    input_key: str,
    notice_key: str,
) -> None:
    """Compile the visual-builder state into AST YAML for the focused editor."""

    try:
        expression = _compile_visual_builder_state(base, branch_count, boolean_only)
    except ValueError as exc:
        st.session_state[notice_key] = ("error", f"Visual builder: {exc}")
        return
    text = builder.expression_yaml(expression)
    st.session_state[draft_key] = text
    st.session_state[input_key] = text
    st.session_state[f"{base}_generated_signature"] = text
    st.session_state[notice_key] = (
        "success",
        "Generated expression inserted into the working editor. Review the YAML and "
        "choose Apply expression to commit it.",
    )


def _canonical_kind_states(
    kind: str,
    kind_settings: dict[str, Any],
    existing_definition: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return the fixed state contract for a kind that owns one, else ``None``.

    An authored canonical subset in the stored definition is preserved.
    """

    del kind_settings  # the canonical contract does not depend on live settings
    if kind != "frequency_response":
        return None
    return builder.frequency_response_states_for_edit(existing_definition)


def _render_canonical_states_panel(
    kind_settings: dict[str, Any],
    canonical_states: Mapping[str, Any],
    editor_key: str,
) -> None:
    """Render a canonical state contract in place of the editable grid."""

    raw_outcome = kind_settings.get("outcome")
    definition = {"outcome": raw_outcome if isinstance(raw_outcome, dict) else {}}
    # Leave nothing pinned for this kind, so switching back to an authored kind
    # rebuilds its editable grid from that kind's own rows.
    components.clear_pinned_editor(editor_key)
    with components.bordered_panel(
        "Processor Sketches",
        "Aggregate states this processor materializes — canonical for this kind.",
    ):
        _render_canonical_state_grid(
            builder.frequency_response_state_frame(definition, canonical_states)
        )
        st.caption(builder.FREQUENCY_STATE_PANEL_CAPTION)


def _render_canonical_state_grid(state_frame: Any) -> None:
    """Show a kind's fixed state contract with its definitions, read-only.

    Canonical kinds fix every available state's name, type, and binding while
    allowing a catalog to publish a subset, so the grid explains the selected
    contract instead of offering edits.
    """

    st.dataframe(
        state_frame,
        hide_index=True,
        width="stretch",
        column_config={
            "State": st.column_config.TextColumn(
                "State", width="medium", help=config_help.field_help("state.name")
            ),
            "Type": st.column_config.TextColumn(
                "Type", width="small", help=config_help.field_help("state.type")
            ),
            "Source Column": st.column_config.TextColumn(
                "Source Column",
                width="medium",
                help=config_help.field_help("state.source_column"),
            ),
            "Derived From": st.column_config.TextColumn(
                "Derived From",
                width="medium",
                help=config_help.field_help("state.derived_from"),
            ),
            "Explanation": st.column_config.TextColumn(
                "Explanation",
                width="large",
                help=config_help.field_help("state.explanation"),
            ),
        },
    )


def _render_state_rows_editor(
    state_key: str,
    editor_key: str,
    state_frame: Any,
) -> None:
    with st.popover("Add state", icon=":material/add_circle:", width="stretch"):
        with st.form(
            f"{editor_key}_add_form",
            border=False,
            clear_on_submit=True,
        ):
            state_name = st.text_input(
                "State",
                key=f"{editor_key}_add_name",
                help=config_help.field_help("state.name"),
            )
            state_type = st.selectbox(
                "Type",
                builder.STATE_TYPES,
                key=f"{editor_key}_add_type",
                help=config_help.field_help("state.type"),
            )
            source_column = st.text_input(
                "Source Column",
                key=f"{editor_key}_add_source_column",
                help=config_help.field_help("state.source_column"),
            )
            parameters = st.text_area(
                "Parameters YAML",
                key=f"{editor_key}_add_parameters",
                height=100,
                placeholder="{lg_k: 11}",
                help=config_help.field_help("state.parameters"),
            )
            add_state = st.form_submit_button(
                "Add state",
                icon=":material/add:",
                type="primary",
                width="stretch",
            )
        if add_state:
            normalized_name = state_name.strip()
            rows = builder.normalize_editor_rows(st.session_state.get(state_key, []))
            existing_names = {str(row.get("State", "")).strip() for row in rows if row.get("State")}
            if not normalized_name:
                st.warning("State is required.")
            elif normalized_name in existing_names:
                st.warning(f"State `{normalized_name}` already exists.")
            else:
                try:
                    _parse_state_parameters(
                        parameters,
                        state_name=normalized_name,
                        state_type=state_type,
                    )
                except ValueError as exc:
                    st.warning(str(exc))
                else:
                    rows.append(
                        {
                            "State": normalized_name,
                            "Type": state_type,
                            "Source Column": source_column.strip(),
                            "Parameters": parameters.strip(),
                            "Derived From": "custom state",
                            "Enabled": True,
                        }
                    )
                    st.session_state[state_key] = rows
                    components.clear_pinned_editor(editor_key)
                    st.rerun()

    edited_states = st.data_editor(
        components.pinned_editor_input(editor_key, state_frame),
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key=editor_key,
        column_config={
            "State": st.column_config.TextColumn(
                "State", width="medium", help=config_help.field_help("state.name")
            ),
            "Type": st.column_config.SelectboxColumn(
                "Type",
                options=builder.STATE_TYPES,
                width="medium",
                help=config_help.field_help("state.type"),
            ),
            "Source Column": st.column_config.TextColumn(
                "Source Column",
                width="medium",
                help=config_help.field_help("state.source_column"),
            ),
            "Parameters": st.column_config.TextColumn(
                "Parameters YAML",
                width="large",
                help=config_help.field_help("state.parameters"),
            ),
            "Derived From": st.column_config.TextColumn(
                "Derived From",
                width="large",
                disabled=True,
                help=config_help.field_help("state.derived_from"),
            ),
            "Enabled": st.column_config.CheckboxColumn(
                "Enabled",
                width="small",
                default=True,
                help=config_help.field_help("row.enabled"),
            ),
        },
    )
    st.session_state[state_key] = builder.normalize_editor_rows(edited_states)


@st.dialog(
    "Delete source and dependencies",
    width="medium",
    icon=":material/delete_forever:",
    on_dismiss="rerun",
)
def _delete_source_dialog(ctx: ValueStreamContext, source_id: str) -> None:
    try:
        plan = builder.source_cascade_plan(ctx.catalog, source_id)
    except ValueError as exc:
        st.error(str(exc))
        return

    st.warning(
        f"Source `{plan.source_id}` and every catalog definition that depends on it "
        "will be removed from the active workspace."
    )
    components.metric_cards(
        [
            {"label": "Processors", "value": len(plan.processor_ids)},
            {"label": "Metrics", "value": len(plan.metric_ids)},
            {"label": "Report tiles", "value": len(plan.tile_locations)},
            {"label": "Page filters", "value": len(plan.page_filter_locations)},
        ],
        columns=4,
    )
    with st.expander("Definitions to remove", expanded=True):
        st.markdown("**Processors**")
        st.code("\n".join(plan.processor_ids) or "None")
        st.markdown("**Metrics**")
        st.code("\n".join(plan.metric_ids) or "None")
        st.markdown("**Report tiles** (`dashboard/page/tile`)")
        st.code("\n".join(plan.tile_locations) or "None")
        if plan.page_filter_locations:
            st.markdown("**Unsupported page filters** (`dashboard/page/field`)")
            st.code("\n".join(plan.page_filter_locations))
    st.caption(
        "Dashboard and page containers are kept. Related Chat descriptions are removed. "
        "Aggregate Parquet files and run history are not deleted by this catalog action."
    )
    confirmed = st.checkbox(
        f"I understand that `{plan.source_id}` and the definitions listed above will be deleted.",
        key=f"builder_delete_source_confirm_{plan.source_id}",
        help="Confirm the catalog cascade before enabling the permanent delete action.",
    )
    if st.button(
        "Delete source and dependencies",
        type="primary",
        icon=":material/delete_forever:",
        disabled=not confirmed,
        width="stretch",
        key=f"builder_delete_source_confirm_action_{plan.source_id}",
    ):
        try:
            deleted = builder.delete_source_cascade(
                ctx.workspace, plan.source_id, reviewed_catalog=ctx.catalog
            )
        except Exception as exc:  # pragma: no cover - Streamlit display path
            _record_builder_apply_failed(exc)
            logger.exception("Failed to delete source cascade: source=%s", plan.source_id)
            st.error(str(exc))
            return
        _clear_deleted_source_editor_state(plan.source_id)
        st.session_state["builder_source_delete_notice"] = (
            f"Deleted source `{deleted.source_id}`, {len(deleted.processor_ids)} processor(s), "
            f"{len(deleted.metric_ids)} metric(s), and {len(deleted.tile_locations)} tile(s)."
        )
        st.rerun()


def _clear_deleted_source_editor_state(source_id: str) -> None:
    """Remove widget and inspection state that belonged to a deleted source."""

    builder.discard_builder_draft(
        st.session_state,
        f"source:{source_id}",
        widget_prefixes=("builder_source_",),
    )
    for state_key in (
        VS_SOURCE_SAMPLE_SCHEMAS_KEY,
        VS_OBSERVED_SOURCE_COLUMNS_KEY,
        VS_OBSERVED_SOURCE_KEYS,
    ):
        stored = st.session_state.get(state_key)
        if isinstance(stored, dict):
            stored.pop(source_id, None)
    st.session_state.pop(f"vs_source_load_sample_{source_id}", None)
    _persist_builder_checkpoint()


@st.dialog(
    "Delete processor and dependencies",
    width="medium",
    icon=":material/delete_forever:",
    on_dismiss="rerun",
)
def _delete_processor_dialog(ctx: ValueStreamContext, processor_id: str) -> None:
    try:
        plan = builder.processor_cascade_plan(ctx.catalog, processor_id)
    except ValueError as exc:
        st.error(str(exc))
        return

    processor = next(
        (
            candidate
            for candidate in ctx.catalog.processors.processors
            if candidate.id == plan.processor_id
        ),
        None,
    )
    label = _processor_choice_label_human(processor) if processor is not None else plan.processor_id
    st.warning(
        f"Processor **{label}** and every catalog definition that depends on it will be "
        "removed from the active workspace."
    )
    components.metric_cards(
        [
            {"label": "Metrics", "value": len(plan.metric_ids)},
            {"label": "Report tiles", "value": len(plan.tile_locations)},
            {"label": "Page filters", "value": len(plan.page_filter_locations)},
        ],
        columns=3,
    )
    with st.expander("Definitions to remove", expanded=True):
        st.markdown("**Dependent metrics**")
        metric_labels = [
            f"{_metric_choice_label(ctx.catalog, metric_id)} (`{metric_id}`)"
            for metric_id in plan.metric_ids
        ]
        st.code("\n".join(metric_labels) or "None")
        st.markdown("**Report tiles** (`dashboard/page/tile`)")
        st.code("\n".join(plan.tile_locations) or "None")
        if plan.page_filter_locations:
            st.markdown("**Unsupported page filters** (`dashboard/page/field`)")
            st.code("\n".join(plan.page_filter_locations))
    st.caption(
        "The selected source and every other processor are kept. Related Chat descriptions "
        "are removed. Aggregate folders and run history remain until a separate `valuestream "
        "vacuum` operation removes eligible files."
    )
    confirmed = st.checkbox(
        f"I understand that processor `{plan.processor_id}` and the definitions above "
        "will be deleted.",
        key=f"builder_delete_processor_confirm_{plan.processor_id}",
    )
    cancel_col, delete_col = st.columns(2)
    if cancel_col.button(
        "Cancel",
        width="stretch",
        key=f"builder_delete_processor_cancel_{plan.processor_id}",
    ):
        st.rerun()
    if delete_col.button(
        "Delete processor and dependencies",
        type="primary",
        icon=":material/delete_forever:",
        disabled=not confirmed,
        width="stretch",
        key=f"builder_delete_processor_action_{plan.processor_id}",
    ):
        try:
            deleted = builder.delete_processor_cascade(
                ctx.workspace,
                plan.processor_id,
                reviewed_catalog=ctx.catalog,
                source_columns_by_id=_observed_source_columns(),
            )
        except Exception as exc:  # pragma: no cover - Streamlit display path
            _record_builder_apply_failed(exc)
            logger.exception("Failed to delete processor cascade: processor=%s", plan.processor_id)
            st.error(str(exc))
            return
        st.session_state["builder_processor_delete_notice"] = (
            f"Deleted processor `{deleted.processor_id}`, {len(deleted.metric_ids)} metric(s), "
            f"and {len(deleted.tile_locations)} tile(s)."
        )
        st.session_state.pop("builder_processor_select", None)
        st.rerun()


@st.dialog(
    "Delete metric",
    width="medium",
    icon=":material/delete_forever:",
    on_dismiss="rerun",
)
def _delete_metric_dialog(workspace: Path, catalog: model.Catalog, metric_id: str) -> None:
    try:
        plan = builder.metric_delete_plan(catalog, metric_id)
    except ValueError as exc:
        st.error(str(exc))
        return

    label = _metric_choice_label(catalog, plan.metric_id)
    st.warning(f"Delete **{label}** (`{plan.metric_id}`) from the active workspace?")
    if plan.dependent_metric_ids:
        st.error(
            "This metric cannot be deleted yet because other metrics depend on it. "
            "Edit or delete those metrics first."
        )
        st.markdown("**Blocking dependent metrics**")
        st.code(
            "\n".join(
                f"{_metric_choice_label(catalog, name)} (`{name}`)"
                for name in plan.dependent_metric_ids
            )
        )

    cascade_tiles = False
    if plan.tile_locations:
        st.markdown("**Dependent report tiles** (`dashboard/page/tile`)")
        st.code("\n".join(plan.tile_locations))
        cascade_tiles = st.checkbox(
            f"Also delete these {len(plan.tile_locations)} dependent report tile(s).",
            key=f"builder_delete_metric_tiles_{plan.metric_id}",
            help="Tiles are never removed implicitly when deleting a metric.",
        )
    else:
        st.info("No report tiles use this metric.")
    if plan.page_filter_locations:
        st.caption(
            "The tile cascade also removes these filters because no remaining tile supports "
            "them: " + ", ".join(f"`{path}`" for path in plan.page_filter_locations)
        )
    st.caption(
        "The metric's processor, other metrics, aggregate folders, and run history are kept."
    )
    confirmed = st.checkbox(
        f"I understand that metric `{plan.metric_id}` will be deleted.",
        key=f"builder_delete_metric_confirm_{plan.metric_id}",
    )
    delete_enabled = bool(
        confirmed and not plan.dependent_metric_ids and (not plan.tile_locations or cascade_tiles)
    )
    cancel_col, delete_col = st.columns(2)
    if cancel_col.button(
        "Cancel",
        width="stretch",
        key=f"builder_delete_metric_cancel_{plan.metric_id}",
    ):
        st.rerun()
    if delete_col.button(
        "Delete metric" + (" and tiles" if plan.tile_locations else ""),
        type="primary",
        icon=":material/delete_forever:",
        disabled=not delete_enabled,
        width="stretch",
        key=f"builder_delete_metric_action_{plan.metric_id}",
    ):
        try:
            deleted = builder.delete_metric_definition(
                workspace,
                plan.metric_id,
                cascade_tiles=cascade_tiles,
                reviewed_catalog=catalog,
                source_columns_by_id=_observed_source_columns(),
            )
        except Exception as exc:  # pragma: no cover - Streamlit display path
            _record_builder_apply_failed(exc)
            logger.exception("Failed to delete metric: metric=%s", plan.metric_id)
            st.error(str(exc))
            return
        st.session_state["builder_metric_delete_notice"] = (
            f"Deleted metric `{deleted.metric_id}` and {len(deleted.tile_locations)} tile(s)."
        )
        st.session_state.pop("builder_metric_selected_id", None)
        st.rerun()


@st.fragment()
def _source_builder(  # noqa: PLR0912, PLR0915
    ctx: ValueStreamContext,
    save_slot: Any,
    draft_slot: Any,
) -> None:
    _claim_fragment_action_slots(save_slot, draft_slot)
    _begin_source_inspection_scope()
    delete_notice = st.session_state.pop("builder_source_delete_notice", None)
    if delete_notice:
        st.session_state.pop("builder_source_select", None)
        st.toast(str(delete_notice), icon=":material/delete_sweep:")
    sources = ctx.catalog.pipelines.sources
    mode_options = [SOURCE_ACTION_CREATE]
    if sources:
        mode_options.append(SOURCE_ACTION_EDIT)
    mode = _mode_button_selector(
        "builder_source_mode",
        mode_options,
        default=mode_options[-1],
        help_key="source.mode",
    )
    creating = mode == SOURCE_ACTION_CREATE
    previous_mode = st.session_state.get(VS_SOURCE_LAST_MODE_KEY)
    if previous_mode != mode:
        st.session_state[VS_SOURCE_LAST_MODE_KEY] = mode
        if creating:
            st.session_state[VS_SOURCE_CREATE_TOKEN_KEY] = (
                int(st.session_state.get(VS_SOURCE_CREATE_TOKEN_KEY, 0)) + 1
            )
            st.session_state.pop(VS_SOURCE_SAMPLE_SCHEMAS_KEY, None)

    if creating:
        source = _new_source_template(ctx)
        st.caption(
            "Configure the source here, then apply it to the workspace. "
            "Data loading remains a separate step."
        )
    else:
        with st.container(key="vs_source_picker"):
            source_col, delete_col = st.columns([8, 2], vertical_alignment="bottom")
            picked = source_col.selectbox(
                "Source",
                sources,
                format_func=_source_choice_label_edit,
                key="builder_source_select",
                help=config_help.field_help("source.selector"),
            )
            # Streamlit may retain an older model instance for the same selected ID.
            current = next((item for item in sources if item.id == picked.id), None)
            if current is None:
                st.warning("The selected source no longer exists. Reload the catalog.")
                return
            source = current
            if delete_col.button(
                "Delete source",
                icon=":material/delete_forever:",
                width="stretch",
                key="builder_delete_source",
                help=(
                    "Preview and remove this Source together with its dependent "
                    "catalog definitions."
                ),
            ):
                st.session_state[f"builder_delete_source_confirm_{source.id}"] = False
                _delete_source_dialog(ctx, source.id)
    widget_source_id = (
        f"{source.id}_{int(st.session_state.get(VS_SOURCE_CREATE_TOKEN_KEY, 0))}"
        if creating
        else source.id
    )
    rename_key = f"builder_source_rename_capitalize_{widget_source_id}"
    if rename_key not in st.session_state:
        st.session_state[rename_key] = _source_has_transform(
            source,
            "rename_capitalize",
        )
    use_rename_capitalize = bool(st.session_state[rename_key])
    source_dict = builder.source_to_dict(source)
    opened_hash = (
        None
        if creating
        else _opened_form_hash(f"builder_source_id_{widget_source_id}", source_dict)
    )
    reader_dict = dict(source_dict.get("reader", {}))

    with components.bordered_panel("Runtime Settings", "Edit file loading and grouping settings."):
        source_id = st.text_input(
            "Source ID",
            value=source.id,
            key=f"builder_source_id_{widget_source_id}",
            help=config_help.field_help("source.id"),
        )
        description = st.text_area(
            "Description",
            value=source.description,
            key=f"builder_source_desc_{widget_source_id}",
            height=80,
            help=config_help.field_help("source.description"),
        )
        c1, c2, c3 = st.columns(3)
        reader_kind = c1.selectbox(
            "Reader",
            ["pega_ds_export", "parquet", "csv", "xlsx"],
            index=["pega_ds_export", "parquet", "csv", "xlsx"].index(source.reader.kind),
            key=f"builder_source_reader_{widget_source_id}",
            help=config_help.field_help("source.reader"),
        )
        file_pattern = c2.text_input(
            "File Pattern",
            value=source.reader.file_pattern,
            key=f"builder_source_pattern_{widget_source_id}",
            help=config_help.field_help("source.file_pattern"),
        )
        group_by_filename = c3.text_input(
            "Group Pattern",
            value=source.reader.group_by_filename or "",
            key=f"builder_source_group_{widget_source_id}",
            help=config_help.field_help("source.group_pattern"),
        )
        c4, c5, c6 = st.columns(3)
        root = c4.text_input(
            "Root",
            value=str(reader_dict.get("root", reader_dict.get("base_dir", ""))),
            key=f"builder_source_root_{widget_source_id}",
            help=config_help.field_help("source.root"),
        )
        streaming = c5.checkbox(
            "Streaming",
            value=bool(source.reader.streaming),
            key=f"builder_source_streaming_{widget_source_id}",
            help=config_help.field_help("source.streaming"),
        )
        hive_partitioning = c6.checkbox(
            "Hive Partitioning",
            value=bool(reader_dict.get("hive_partitioning", False)),
            key=f"builder_source_hive_{widget_source_id}",
            help=config_help.field_help("source.hive_partitioning"),
        )
        use_rename_capitalize_col, materialize = st.columns([2, 1])
        use_rename_capitalize = use_rename_capitalize_col.toggle(
            "Use Rename / Capitalize Transform",
            key=rename_key,
            help=config_help.field_help("source.rename_capitalize"),
        )
        if use_rename_capitalize:
            use_rename_capitalize_col.caption(
                "`rename_capitalize` converts source columns to the legacy Pega-aware "
                "capitalized schema, for example `pyName` to `Name`."
            )
        materialize_key = f"builder_source_materialize_{widget_source_id}"
        materialize_kwargs: dict[str, Any] = {"key": materialize_key}
        if materialize_key not in st.session_state:
            materialize_kwargs["value"] = bool(source.materialize_transforms)
        materialize_transforms = materialize.toggle(
            "Materialize Transforms",
            help=config_help.field_help("source.materialize_transforms"),
            **materialize_kwargs,
        )

    sample_columns: list[str] | None = None
    if creating:
        sample_candidate = _source_inspection_candidate(
            source=source,
            reader_kind=reader_kind,
            file_pattern=file_pattern.strip(),
            group_by_filename=group_by_filename.strip() or None,
            root=root.strip(),
            streaming=streaming,
            hive_partitioning=hive_partitioning,
        )
        sample_columns = _render_source_sample_schema_step(
            ctx,
            source,
            sample_candidate,
            rename_capitalize=use_rename_capitalize,
        )

    _sync_source_rename_capitalize_state(
        ctx,
        source,
        use_rename_capitalize,
        sample_columns=sample_columns,
        widget_source_id=widget_source_id,
    )
    field_mapping = (
        _source_rename_mapping(
            ctx,
            source,
            True,
            sample_columns=sample_columns,
        )
        if use_rename_capitalize
        else {}
    )
    field_options = _source_field_options(
        ctx,
        source,
        rename_capitalize=use_rename_capitalize,
        sample_columns=(
            _rename_capitalize_fields(sample_columns, use_rename_capitalize)
            if sample_columns is not None
            else None
        ),
        include_processor_fields=not creating,
    )

    with components.bordered_panel(
        "Schema",
        "Choose identity, time, and excluded fields from the loaded sample or enter them manually.",
    ):
        ts_key = f"builder_source_ts_{widget_source_id}"
        ts_kwargs: dict[str, Any] = {"key": ts_key}
        if ts_key not in st.session_state:
            ts_kwargs["value"] = field_remap.remap_field_name(
                source.schema_.timestamp_column or "",
                field_mapping,
            )
        if field_options:
            current_ts = st.session_state.get(ts_key, ts_kwargs.get("value", ""))
            options = builder.dedupe([*field_options, *([current_ts] if current_ts else [])])
            timestamp_column = (
                st.selectbox(
                    "Timestamp Column",
                    options,
                    index=options.index(current_ts) if current_ts else None,
                    placeholder="No time field · select or type a column",
                    accept_new_options=True,
                    key=ts_key,
                    help=config_help.field_help("source.timestamp_column"),
                )
                or ""
            )
            if not timestamp_column and (suggested := suggested_timestamp(options)):
                st.caption(
                    f"Suggested time field · `{suggested}`. Choose a time field for time-based reports. Leave blank for a summary."
                )
        else:
            timestamp_column = st.text_input(
                "Timestamp Column",
                help=config_help.field_help("source.timestamp_column"),
                **ts_kwargs,
            )
        natural_key_key = f"builder_source_natural_{widget_source_id}"
        natural_key_kwargs: dict[str, Any] = {
            "accept_new_options": True,
            "key": natural_key_key,
        }
        if natural_key_key not in st.session_state:
            natural_key_kwargs["default"] = [
                field
                for field in field_remap.remap_field_list(source.schema_.natural_key, field_mapping)
                if field in field_options
            ]
        natural_key = st.multiselect(
            "Natural Key",
            field_options,
            help=config_help.field_help("source.natural_key"),
            **natural_key_kwargs,
        )
        drop_columns_key = f"builder_source_drop_{widget_source_id}"
        drop_columns_kwargs: dict[str, Any] = {
            "accept_new_options": True,
            "key": drop_columns_key,
        }
        if drop_columns_key not in st.session_state:
            drop_columns_kwargs["default"] = [
                field
                for field in field_remap.remap_field_list(
                    source.schema_.drop_columns, field_mapping
                )
                if field in field_options
            ]
        drop_columns = st.multiselect(
            "Drop Columns",
            field_options,
            help=config_help.field_help("source.drop_columns"),
            **drop_columns_kwargs,
        )

    defaults_key = f"builder_source_defaults_{widget_source_id}"
    if defaults_key not in st.session_state:
        default_values = field_remap.remap_default_values(
            builder.source_defaults(source), field_mapping
        )
        st.session_state[defaults_key] = builder.default_rows_from_values(default_values)
    with components.bordered_panel(
        "Default Values", "Defaults run before source filters and derived fields."
    ):
        _render_default_values_editor(
            defaults_key,
            f"builder_source_defaults_editor_{widget_source_id}",
            field_options,
        )

    filter_expression = builder.first_filter_expression(source)
    if filter_expression and field_mapping:
        filter_expression = field_remap.remap_expression_fields(filter_expression, field_mapping)
    filter_state = builder.condition_state_from_expression(filter_expression)
    filter_mode_key = f"builder_source_filter_mode_{widget_source_id}"
    if filter_mode_key not in st.session_state:
        st.session_state[filter_mode_key] = "Rules" if filter_state is not None else "Raw AST"
    with components.bordered_panel(
        "Source Filter", "Define dataset-level filters with rule rows or raw AST YAML."
    ):
        filter_valid = True
        mode = st.segmented_control(
            "Filter Mode",
            ["Rules", "Raw AST"],
            default=st.session_state[filter_mode_key],
            key=f"{filter_mode_key}_control",
            help=config_help.field_help("source.filter_mode"),
        ) or str(st.session_state[filter_mode_key])
        st.session_state[filter_mode_key] = mode
        if mode == "Rules":
            rows_key = f"builder_source_filter_rows_{widget_source_id}"
            _seed_filter_editor_state(rows_key, filter_state)
            filter_frame = builder.editor_frame(
                st.session_state[rows_key],
                ["Ref", "Field", "Operator", "Value", "Enabled"],
                builder.blank_filter_row,
            )
            _render_filter_rows_editor(
                rows_key,
                f"builder_source_filter_editor_{widget_source_id}",
                filter_frame,
                field_options,
            )
            try:
                compiled_filter = _compiled_filter_expression(rows_key)
            except ValueError as exc:
                logger.exception("Failed to compile source filter rows: source=%s", source.id)
                compiled_filter = None
                filter_valid = False
                st.error(str(exc))
        else:
            raw_key = f"builder_source_raw_filter_{widget_source_id}"
            editor_key = f"{raw_key}_editor"
            if raw_key not in st.session_state:
                st.session_state[raw_key] = builder.expression_yaml(filter_expression)
            raw_kwargs: dict[str, Any] = {
                "height": 220,
                "key": editor_key,
            }
            if editor_key not in st.session_state:
                raw_kwargs["value"] = str(st.session_state[raw_key])
            raw_filter = st.text_area(
                "Filter AST YAML",
                help=config_help.field_help("source.filter_ast"),
                **raw_kwargs,
            )
            st.session_state[raw_key] = raw_filter
            try:
                compiled_filter = (
                    builder.parse_expression_yaml(raw_filter) if raw_filter.strip() else None
                )
            except ValueError as exc:
                compiled_filter = None
                filter_valid = False
                st.error(f"Filter AST YAML is invalid: {exc}")

    with components.bordered_panel(
        "Calculated Fields",
        "Create `derive_column` transforms with builder rows, AST YAML, or Polars.",
    ):
        calc_key = f"builder_source_calcs_{widget_source_id}"
        if calc_key not in st.session_state:
            st.session_state[calc_key] = field_remap.remap_calculation_row_values(
                builder.calculated_rows_from_source(source),
                field_mapping,
            )
        calc_rows = st.session_state[calc_key]
        calc_rows = builder.calculated_rows_for_editor(calc_rows)
        st.session_state[calc_key] = calc_rows
        calculation_frame = builder.editor_frame(
            calc_rows,
            ["Name", "Enabled", "Mode", "Expression", "Left", "Right Kind", "Right"],
            builder.blank_calculated_row,
        )
        with st.popover("Examples", icon=":material/flare:"):
            st.code(
                "Name: Margin\nMode: Subtract\nLeft: Revenue\nRight Kind: Field\nRight: Cost",
                language="yaml",
            )
            st.code(
                "op: date_diff\nunit: seconds\nend: {col: OutcomeTime}\nstart: {col: DecisionTime}",
                language="yaml",
            )
            st.code(
                'pl.col("Revenue") - pl.col("Cost")',
                language="python",
            )
        calculated_rows_valid = _render_calculated_rows_editor(
            calc_key,
            f"builder_source_calcs_editor_{widget_source_id}",
            calculation_frame,
            field_options,
        )
        calculated_expression_pending = bool(
            st.session_state.get(f"{calc_key}_expression_pending", False)
        )

    source_def = _build_source_definition(
        source=source,
        source_id=source_id.strip(),
        description=description.strip(),
        reader_kind=reader_kind,
        file_pattern=file_pattern.strip(),
        group_by_filename=group_by_filename.strip() or None,
        root=root.strip(),
        streaming=streaming,
        hive_partitioning=hive_partitioning,
        materialize_transforms=materialize_transforms,
        timestamp_column=timestamp_column.strip() or None,
        natural_key=natural_key,
        drop_columns=drop_columns,
        default_rows=st.session_state[defaults_key],
        use_rename_capitalize=use_rename_capitalize,
        filter_expression=compiled_filter,
        calculated_rows=st.session_state[calc_key] if calculated_rows_valid else [],
        automatic_outcome_transforms=creating,
        available_fields=field_options,
    )
    with components.bordered_panel(
        "Generated configuration",
    ):
        _technical_yaml(
            "Generated source YAML",
            yaml.safe_dump({"sources": [source_def]}, sort_keys=False),
        )
    if creating:
        draft_status = builder.builder_template_draft_status(
            st.session_state,
            "source:new",
            f"builder_source_template_baseline_{widget_source_id}",
            source_def,
        )
    else:
        draft_status = builder.builder_draft_status(
            f"source:{source.id}",
            builder.source_to_dict(source),
            source_def,
        )
    proposed_source_id = source_id.strip()
    conflicting_source_ids = {
        candidate.id for candidate in sources if creating or candidate.id != source.id
    }
    source_id_changed = creating or proposed_source_id != source.id
    invalid_reason: str | None = None
    if not proposed_source_id:
        invalid_reason = "Enter a Source ID before applying."
    elif source_id_changed and not builder.catalog_id_is_safe(proposed_source_id):
        invalid_reason = (
            "Source ID must start with a letter and contain only ASCII letters, "
            "numbers, and underscores."
        )
    elif proposed_source_id in conflicting_source_ids:
        invalid_reason = (
            f"Source ID {proposed_source_id!r} already exists. Choose a unique Source ID."
        )
    elif not file_pattern.strip():
        invalid_reason = "Enter a File Pattern before applying."
    elif not filter_valid:
        invalid_reason = "Resolve the source-filter issue before applying."
    elif not calculated_rows_valid or calculated_expression_pending:
        invalid_reason = "Resolve the calculated-field issue before applying."
    if creating and not draft_status.dirty:
        st.info("Choose a time column for trends or edit the source settings to enable Apply.")
    if _render_editor_primary_action(
        save_slot=save_slot,
        draft_slot=draft_slot,
        status=draft_status,
        valid=invalid_reason is None,
        opened_hash=opened_hash,
        widget_prefixes=("builder_source_",),
        preserve_widget_keys=("builder_source_mode",),
        help_text=f"Validate and apply source {proposed_source_id!r} to the active workspace.",
        invalid_reason=invalid_reason,
    ):
        try:
            if proposed_source_id in conflicting_source_ids:
                raise ValueError(
                    f"Source ID {proposed_source_id!r} already exists. Choose a unique Source ID."
                )
            source_columns_by_id = _source_columns_for_apply(ctx, source_def)
            with builder.validated_catalog_transaction(
                ctx.workspace, source_columns_by_id=source_columns_by_id
            ):
                builder.require_definition_baseline(
                    ctx.workspace,
                    kind="source",
                    target_id=proposed_source_id,
                    original_id=None if creating else source.id,
                    expected_hash=draft_status.baseline_hash,
                )
                builder.write_source_definition(ctx.workspace, source_def)
            if creating:
                sample_schemas = st.session_state.get(VS_SOURCE_SAMPLE_SCHEMAS_KEY)
                if isinstance(sample_schemas, dict):
                    sample_schemas.pop(source.id, None)
            _complete_builder_apply(
                status=draft_status,
                scope="source",
                label=description.strip() or humanize_identifier(proposed_source_id),
                source_ids=[proposed_source_id],
                message="Source created." if creating else "Source applied to the workspace.",
                widget_prefixes=("builder_source_",),
                preserve_widget_keys=("builder_source_mode",),
                state_updates={"builder_source_mode": SOURCE_ACTION_EDIT},
            )
        except Exception as exc:  # pragma: no cover - Streamlit display path
            _record_builder_apply_failed(exc)
            logger.exception("Failed to write source definition: source=%s", proposed_source_id)
            _render_apply_failure(exc)


WORKSPACE_DIMENSIONS_KEY = "builder_dimension_common"


@st.fragment()
def _dimensions_builder(ctx: ValueStreamContext, save_slot: Any, draft_slot: Any) -> None:
    """Author the workspace-level common business dimensions.

    The step is processor-independent: it edits ``defaults.dimensions`` in
    ``pipelines.yaml``. New processors start from this list automatically and
    each processor can extend or trim its own group-by afterwards.
    """
    _claim_fragment_action_slots(save_slot, draft_slot)
    _begin_source_inspection_scope()
    sources = ctx.catalog.pipelines.sources
    if not sources:
        st.info("No sources configured. Common dimensions are picked from source fields.")
        save_slot.empty()
        return

    baseline_dimensions = builder.workspace_dimension_defaults(ctx.catalog)
    baseline = {"dimensions": baseline_dimensions, "processors": {}}
    opened_hash = _opened_form_hash(WORKSPACE_DIMENSIONS_KEY, baseline)
    if WORKSPACE_DIMENSIONS_KEY not in st.session_state:
        st.session_state[WORKSPACE_DIMENSIONS_KEY] = list(baseline_dimensions)
    options_by_source = {source.id: _source_field_options(ctx, source) for source in sources}
    all_field_options = sorted(
        builder.dedupe([field for options in options_by_source.values() for field in options]),
        key=lambda field: (field.casefold(), field),
    )

    # The shared list leads the step so it is clear which dimensions already
    # exist; the pack and promotion panels below extend it via callbacks.
    with components.bordered_panel(
        "Common Business Dimensions",
        "One shared list applied automatically to processors as group-by fields.",
    ):
        selected = st.multiselect(
            "Common Dimensions",
            builder.dedupe(
                [
                    *all_field_options,
                    *[
                        str(value)
                        for value in st.session_state.get(WORKSPACE_DIMENSIONS_KEY, [])
                        if str(value)
                    ],
                ]
            ),
            accept_new_options=True,
            key=WORKSPACE_DIMENSIONS_KEY,
            help=config_help.field_help("dimension.common"),
        )
        st.caption(
            "New processors start from the dimensions their source actually provides. "
            "Extend or trim any single processor in the Processors step."
        )
    selected = builder.dedupe([str(value).strip() for value in selected if str(value).strip()])

    _dimension_pack_panel(all_field_options, WORKSPACE_DIMENSIONS_KEY)
    profile_source, profile_sample, profile_rows = _dimension_profile_panel(ctx, sources)
    if profile_source is not None and profile_rows:
        _dimension_promotion_panel(
            profile_source,
            options_by_source.get(profile_source.id, []),
            profile_sample,
            profile_rows,
        )

    extend_processors, processor_updates = _dimension_processor_coverage_panel(
        ctx, options_by_source, selected
    )
    applied_updates = processor_updates if extend_processors else {}

    generated: dict[str, Any] = {"defaults": {"dimensions": selected}}
    if applied_updates:
        generated["processors"] = list(applied_updates.values())
    _technical_yaml(
        "Generated dimension YAML",
        yaml.safe_dump(generated, sort_keys=False),
    )
    draft_status = builder.builder_draft_status(
        "dimensions:workspace",
        baseline,
        {"dimensions": selected, "processors": applied_updates},
    )
    if _render_editor_primary_action(
        save_slot=save_slot,
        draft_slot=draft_slot,
        status=draft_status,
        valid=True,
        opened_hash=opened_hash,
        widget_prefixes=("builder_dimension_",),
        help_text=("Validate and apply the common dimensions. Data is not run from this action."),
    ):
        try:
            with builder.validated_catalog_transaction(
                ctx.workspace, source_columns_by_id=_observed_source_columns()
            ):
                builder.require_catalog_revision(
                    ctx.workspace, config_canonical.catalog_config_hash(ctx.catalog)
                )
                builder.write_workspace_dimensions(ctx.workspace, selected)
                for processor_def in applied_updates.values():
                    builder.write_processor_definition(ctx.workspace, processor_def)
            message = (
                "Common dimensions applied and "
                f"{len(applied_updates)} processor(s) extended. "
                "Use Data Load to refresh affected aggregates."
                if applied_updates
                else "Common dimensions applied. New processors will start from this list."
            )
            _complete_builder_apply(
                status=draft_status,
                scope="dimensions",
                label="Common dimensions",
                source_ids=builder.dedupe(
                    [
                        str(processor_def.get("source", ""))
                        for processor_def in applied_updates.values()
                        if processor_def.get("source")
                    ]
                ),
                message=message,
                widget_prefixes=("builder_dimension_",),
            )
        except Exception as exc:  # pragma: no cover - Streamlit display path
            _record_builder_apply_failed(exc)
            logger.exception("Failed to write workspace dimensions")
            _render_apply_failure(exc)


def _dimension_identity_key(value: str) -> str:
    """Dimension identity is the exact transformed aggregate column name."""

    return value


def _processor_auto_persisted_columns(processor: model.Processor) -> list[str]:
    """Catalog v2 persists no implicit business dimensions."""

    return []


def _dimension_processor_coverage_panel(
    ctx: ValueStreamContext,
    options_by_source: dict[str, list[str]],
    selected: list[str],
) -> tuple[bool, dict[str, dict[str, Any]]]:
    """Show how the shared dimensions map onto existing processors.

    Returns the extend-on-apply choice and, per processor that would gain
    fields, its full updated definition.
    """
    processors = ctx.catalog.processors.processors
    if not processors:
        st.caption(
            "No processors exist yet. New processors created in the next step start "
            "from the common dimensions automatically."
        )
        return False, {}
    sources_by_id = {source.id: source for source in ctx.catalog.pipelines.sources}
    coverage_rows: list[dict[str, str]] = []
    updates: dict[str, dict[str, Any]] = {}
    for processor in processors:
        options = options_by_source.get(processor.source, [])
        applicable = dimension_profile.applicable_dimensions(selected, options)
        source = sources_by_id.get(processor.source)
        field_mapping = _source_rename_mapping(ctx, source, True) if source else {}
        covered = {_dimension_identity_key(str(field)) for field in processor.group_by}
        covered.update(
            _dimension_identity_key(str(field))
            for field in field_remap.remap_field_list(processor.group_by, field_mapping)
        )
        # The variant column is persisted as a dimension automatically, and
        # validation rejects repeating it in group_by — count it as covered.
        covered.update(
            _dimension_identity_key(column)
            for column in _processor_auto_persisted_columns(processor)
        )
        missing = [field for field in applicable if _dimension_identity_key(field) not in covered]
        coverage_rows.append(
            {
                "Processor": processor.id,
                "Source": processor.source,
                "Kind": processor.kind,
                "Group By": ", ".join(processor.group_by),
                "Missing Common": ", ".join(missing) if missing else "None",
            }
        )
        if missing:
            processor_def = builder.processor_to_dict(processor)
            processor_def["group_by"] = builder.dedupe(
                [*[str(field) for field in processor.group_by], *missing]
            )
            updates[processor.id] = processor_def
    with components.bordered_panel(
        "Processor Coverage",
        "How the shared dimensions map onto existing processors.",
    ):
        st.dataframe(coverage_rows, hide_index=True, width="stretch", height=240)
        extend = st.toggle(
            "Extend existing processors with their missing common dimensions on apply",
            key="builder_dimension_extend_processors",
            disabled=not updates,
            help=config_help.field_help("dimension.extend_processors"),
        )
        if updates and extend:
            st.caption(
                f"{len(updates)} processor(s) gain new group-by fields on apply. "
                "Their sources need a data re-run afterwards."
            )
        elif not updates:
            st.caption("Every existing processor already covers its applicable common dimensions.")
    return bool(extend and updates), updates


def _dimension_profile_panel(
    ctx: ValueStreamContext,
    sources: list[model.Source],
) -> tuple[model.Source | None, pl.DataFrame | None, list[dimension_profile.DimensionProfileRow]]:
    with components.bordered_panel(
        "Dimension Profiler",
        "Profile source fields before promoting them into the shared dimension list.",
    ):
        sources_by_id = {source.id: source for source in sources}
        source_id = st.selectbox(
            "Profile Source",
            list(sources_by_id),
            format_func=lambda value: _source_choice_label_edit(sources_by_id[value]),
            key="builder_dimension_profile_source",
            help=config_help.field_help("dimension.profile_source"),
        )
        source = sources_by_id[source_id]
        sample = _source_profile_sample(ctx, source)
        if sample is None or sample.is_empty():
            st.info(
                "No source sample is available. Add source files or use Data Load before profiling."
            )
            return source, None, []
        rows = dimension_profile.source_dimension_profile_rows(ctx, source, sample)
        if not rows:
            st.info("No fields found in the sampled source.")
            return source, sample, []
        profile_frame = dimension_profile.profile_frame(rows).rename(
            {"Current Usage": "Current Processors"}
        )
        components.key_value_strip(
            [
                {"label": "Profiled fields", "value": len(rows)},
                {
                    "label": "Recommended",
                    "value": sum(row.recommendation == "Recommended" for row in rows),
                },
                {
                    "label": "Needs review",
                    "value": sum(row.recommendation == "Review" for row in rows),
                },
                {
                    "label": "Already active",
                    "value": sum(row.recommendation == "Active" for row in rows),
                },
            ]
        )
        filter_choice = st.segmented_control(
            "Profile Filter",
            ["All", "Recommended", "Review", "Avoid", "Active"],
            default="All",
            key=f"builder_dimension_profile_filter_{source.id}",
            help=config_help.field_help("dimension.profile_filter"),
        )
        filtered = profile_frame
        if filter_choice and filter_choice != "All":
            filtered = filtered.filter(pl.col("Recommendation") == filter_choice)
        st.dataframe(filtered, hide_index=True, width="stretch", height=360)
        recommended = dimension_profile.recommended_fields(
            rows,
            existing_fields=_workspace_dimension_selection(),
        )
        if recommended:
            st.caption(
                "Recommended fields are low-cardinality, non-identity fields in the transformed "
                "sample. Add them to Common Dimensions, then apply."
            )
            st.button(
                "Add recommended to selection",
                icon=":material/add:",
                key=f"builder_dimension_add_recommended_{source.id}",
                on_click=_set_workspace_dimensions,
                args=(builder.dedupe([*_workspace_dimension_selection(), *recommended]),),
            )
    return source, sample, rows


def _workspace_dimension_selection() -> list[str]:
    """Return the current common-dimension selection from session state."""

    return [
        str(value)
        for value in st.session_state.get(WORKSPACE_DIMENSIONS_KEY, [])
        if str(value).strip()
    ]


def _dimension_pack_summary(
    pack_fields: list[str],
    current_fields: list[str],
    missing_fields: list[str],
) -> dict[str, tuple[str, ...]]:
    """Return stable field groups for the Dimension Pack presentation."""

    return {
        "Available in source": tuple(pack_fields),
        "Already selected": tuple(field for field in pack_fields if field in current_fields),
        "Missing from source": tuple(missing_fields),
    }


def _render_dimension_field_badges(
    label: str,
    fields: tuple[str, ...],
    *,
    color: str,
) -> None:
    """Render a responsive, non-interactive field-chip group."""

    st.caption(label)
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        if fields:
            for field in fields:
                st.badge(field, color=color)  # type: ignore[arg-type]
        else:
            st.badge("None", color="gray")


def _dimension_promotion_summary(
    row: dimension_profile.DimensionProfileRow,
) -> dict[str, str | int]:
    """Return the compact business summary shown before dimension promotion."""

    return {
        "Recommendation": row.recommendation,
        "Group-by safety": row.safe_for_group_by,
        "Cardinality": row.cardinality,
        "Null values": f"{row.null_rate * 100:.1f}%",
        "Reason": row.reason,
    }


def _set_workspace_dimensions(dimensions: list[str]) -> None:
    """Apply a new common-dimension list from a button callback.

    The list binds the Common Dimensions multiselect, which now renders above
    the pack and promotion panels — widget state may only be written from a
    callback once the widget has been instantiated in the run.
    """

    st.session_state[WORKSPACE_DIMENSIONS_KEY] = list(dimensions)


def _dimension_pack_panel(
    options: list[str],
    group_key: str,
) -> None:
    with components.bordered_panel(
        "Default Dimension Packs",
        "Apply common industry dimensions without editing YAML.",
    ):
        pack_names = dimension_profile.dimension_pack_names()
        if not pack_names:
            st.info("No dimension packs are available.")
            return
        pack_name = st.selectbox(
            "Dimension Pack",
            pack_names,
            key="builder_dimension_pack",
            help=config_help.field_help("dimension.pack"),
        )
        pack_fields = dimension_profile.dimension_pack_fields(options, pack_name)
        current = builder.dedupe([str(value) for value in st.session_state.get(group_key, [])])
        missing = [
            field
            for field in dimension_profile.DIMENSION_PACKS.get(pack_name, ())
            if field.casefold() not in {option.casefold() for option in options}
        ]
        summary = _dimension_pack_summary(pack_fields, current, missing)
        _render_dimension_field_badges(
            "Available in source",
            summary["Available in source"],
            color="blue",
        )
        _render_dimension_field_badges(
            "Already selected",
            summary["Already selected"],
            color="green",
        )
        _render_dimension_field_badges(
            "Missing from source",
            summary["Missing from source"],
            color="orange",
        )
        with st.expander("Technical details · Dimension pack", expanded=False):
            st.code(
                json.dumps({"pack": pack_name, **summary}, indent=2),
                language="json",
            )
        st.button(
            f"Add {pack_name} dimensions",
            icon=":material/library_add:",
            disabled=not pack_fields,
            key="builder_dimension_apply_pack",
            on_click=_set_workspace_dimensions,
            args=(builder.dedupe([*current, *pack_fields]),),
        )


def _dimension_promotion_panel(
    source: model.Source,
    options: list[str],
    sample: pl.DataFrame | None,
    rows: list[dimension_profile.DimensionProfileRow],
) -> None:
    with components.bordered_panel(
        "One-Click Dimension Promotion",
        "Add a source field to the shared dimensions, preview aggregate growth, then backfill.",
    ):
        current = _workspace_dimension_selection()
        profile_by_field = {row.field: row for row in rows}
        candidates = _dimension_promotion_candidates(options, current, rows)
        if not candidates:
            st.info("Every profiled field is already selected as a common dimension.")
            return
        default_index = (
            0
            if profile_by_field[candidates[0]].recommendation in {"Recommended", "Review"}
            else None
        )
        field = st.selectbox(
            "Field To Promote",
            candidates,
            index=default_index,
            placeholder="Choose a reviewed field",
            format_func=lambda value: f"Add {value} as a common dimension",
            key=f"builder_dimension_promote_field_{source.id}",
            help=config_help.field_help("dimension.promote_field"),
        )
        if field is None:
            st.info(
                "Only fields marked Avoid remain. Choose one explicitly after reviewing its risk."
            )
            return
        row = profile_by_field[field]
        summary = _dimension_promotion_summary(row)
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            components.status_badge(
                row.recommendation,
                {
                    "Recommended": "ready",
                    "Review": "warning",
                    "Avoid": "blocked",
                    "Active": "ok",
                }.get(row.recommendation, "unknown"),
            )
            components.status_badge(
                f"Group-by: {row.safe_for_group_by}",
                {
                    "Yes": "ready",
                    "Review": "warning",
                    "No": "blocked",
                }.get(row.safe_for_group_by, "unknown"),
            )
        components.key_value_strip(
            [
                {"label": label, "value": value}
                for label, value in summary.items()
                if label != "Reason"
            ]
        )
        st.caption(f"Why: {summary['Reason']}")
        with st.expander("Technical details · Field profile", expanded=False):
            st.code(
                json.dumps(
                    {
                        "field": row.field,
                        "dtype": row.dtype,
                        "recommendation": row.recommendation,
                        "safe_for_group_by": row.safe_for_group_by,
                        "cardinality": row.cardinality,
                        "cardinality_rate": row.cardinality_rate,
                        "null_rate": row.null_rate,
                        "reason": row.reason,
                    },
                    indent=2,
                ),
                language="json",
            )
        if row.safe_for_group_by == "No":
            st.warning(
                "This field is flagged before promotion because it can explode aggregates or expose sensitive detail."
            )
        elif row.safe_for_group_by == "Review":
            st.info(
                "Review this field before promotion; aggregate growth or privacy risk may be material."
            )
        if sample is not None and not sample.is_empty():
            preview = dimension_profile.aggregate_size_preview(sample, current, [field])
            components.key_value_strip(
                [
                    {"label": "Current groups", "value": preview.current_rows},
                    {"label": "Projected groups", "value": preview.projected_rows},
                    {"label": "Added groups", "value": preview.added_rows},
                    {"label": "Expansion", "value": f"{preview.expansion_factor:.1f}x"},
                ]
            )
        next_dimensions = builder.dedupe([*current, field])
        st.button(
            f"Add {field} as common dimension",
            icon=":material/add:",
            key=f"builder_dimension_promote_add_{source.id}",
            on_click=_set_workspace_dimensions,
            args=(next_dimensions,),
        )


def _dimension_promotion_candidates(
    options: list[str],
    current: list[str],
    rows: list[dimension_profile.DimensionProfileRow],
) -> list[str]:
    """Rank safe dimension candidates first without preselecting Avoid fields."""
    profile_by_field = {row.field: row for row in rows}
    rank = {"Recommended": 0, "Review": 1, "Avoid": 2, "Active": 3}
    candidates = [
        field
        for field in options
        if field not in current and profile_by_field.get(field) is not None
    ]
    return sorted(
        candidates,
        key=lambda field: (
            rank.get(profile_by_field[field].recommendation, 4),
            field.casefold(),
            field,
        ),
    )


def _sketch_states_panel(
    ctx: ValueStreamContext,
    source: model.Source,
    processor: model.Processor,
    options: list[str],
    state_key: str,
) -> None:
    """Recommend sketch states and append them to the Processor Sketches grid.

    The sketches join the processor's own state rows, so they inherit its
    group-by, filter, and time grains — no separate exploration processor.
    """

    with components.bordered_panel(
        "Sketch Helper",
        "Answer high-cardinality questions with sketches instead of exploding "
        "dimensions. Added sketches become Processor Sketches rows and use this "
        "processor's own group-by and filter.",
    ):
        if not options:
            st.info("No source fields are available for sketch suggestions.")
            return
        sample = _source_profile_sample(ctx, source)
        rows = (
            dimension_profile.source_dimension_profile_rows(ctx, source, sample)
            if sample is not None and not sample.is_empty()
            else []
        )
        recommendations = dimension_profile.sketch_recommendations(rows)
        if recommendations:
            st.dataframe(recommendations, hide_index=True, width="stretch", height=180)
        profile_by_field = {row.field: row for row in rows}
        topk_options = sorted(
            builder.dedupe(options),
            key=lambda field: (
                profile_by_field.get(field) is None
                or profile_by_field[field].recommendation == "Avoid",
                field.casefold(),
                field,
            ),
        )
        safe_topk_options = [
            field
            for field in topk_options
            if field in profile_by_field
            and profile_by_field[field].recommendation in {"Recommended", "Review"}
        ]
        default_topk = _default_topk_field(safe_topk_options) if safe_topk_options else None
        entity_default = _default_entity_field(options, source)
        include_topk = st.checkbox(
            "Top frequent values",
            value=False,
            key=f"builder_sketch_include_topk_{processor.id}",
            help=config_help.field_help("dimension.topk_enabled"),
        )
        topk_field = st.selectbox(
            "Top-K Field",
            topk_options,
            index=builder.option_index(topk_options, default_topk) if default_topk else None,
            placeholder="Select a field explicitly",
            disabled=not include_topk,
            key=f"builder_sketch_topk_field_{processor.id}",
            help=config_help.field_help("dimension.topk_field"),
        )
        include_cpc = st.checkbox(
            "Unique entity count",
            value=True,
            key=f"builder_sketch_include_cpc_{processor.id}",
            help=config_help.field_help("dimension.cpc_enabled"),
        )
        include_theta = st.checkbox(
            "Theta set state for overlap",
            value=True,
            key=f"builder_sketch_include_theta_{processor.id}",
            help=config_help.field_help("dimension.theta_enabled"),
        )
        entity_field = st.selectbox(
            "Entity Field",
            options,
            index=builder.option_index(options, entity_default),
            key=f"builder_sketch_entity_field_{processor.id}",
            help=config_help.field_help("dimension.entity_field"),
        )
        new_rows = _sketch_state_rows(
            topk_field=str(topk_field or "") if include_topk else "",
            entity_field=str(entity_field or ""),
            include_cpc=include_cpc,
            include_theta=include_theta,
        )
        existing_names = {
            str(row.get("State", "")).strip()
            for row in builder.normalize_editor_rows(st.session_state.get(state_key, []))
        }
        additions = [row for row in new_rows if row["State"] not in existing_names]
        duplicates = [row["State"] for row in new_rows if row["State"] in existing_names]
        if duplicates:
            st.caption("Already in Processor Sketches: " + ", ".join(duplicates))
        _technical_yaml(
            "Sketch states to add",
            yaml.safe_dump(
                {
                    row["State"]: {"type": row["Type"], "source_column": row["Source Column"]}
                    for row in additions
                },
                sort_keys=False,
            ),
        )
        if st.button(
            "Add to Processor Sketches",
            icon=":material/add:",
            disabled=not additions,
            key=f"builder_sketch_add_{processor.id}",
        ):
            state_rows = builder.normalize_editor_rows(st.session_state.get(state_key, []))
            st.session_state[state_key] = [*state_rows, *additions]
            components.clear_pinned_editor(f"builder_proc_state_editor_{processor.id}")
            st.rerun()
        st.caption(
            "Added sketches apply with the processor. Build metrics over them "
            "(approx distinct, top-k items, set operations) in the Metrics step."
        )
        _exploration_lifecycle_controls(ctx, source.id)


def _sketch_state_rows(
    *,
    topk_field: str,
    entity_field: str,
    include_cpc: bool,
    include_theta: bool,
) -> list[dict[str, Any]]:
    """Build Processor Sketches rows for the selected sketch helpers."""

    rows: list[dict[str, Any]] = []
    if topk_field:
        rows.append(
            {
                "State": _state_name("Top", topk_field, "topk"),
                "Type": "topk",
                "Source Column": topk_field,
                "Derived From": f"top values of {topk_field}",
                "Enabled": True,
            }
        )
    if include_cpc and entity_field:
        rows.append(
            {
                "State": _state_name("Unique", entity_field, "cpc"),
                "Type": "cpc",
                "Source Column": entity_field,
                "Derived From": f"approx distinct {entity_field}",
                "Enabled": True,
            }
        )
    if include_theta and entity_field:
        rows.append(
            {
                "State": _state_name("Audience", entity_field, "theta"),
                "Type": "theta",
                "Source Column": entity_field,
                "Derived From": f"approx distinct {entity_field}",
                "Enabled": True,
            }
        )
    return rows


def _exploration_lifecycle_controls(ctx: ValueStreamContext, source_id: str) -> None:
    exploration_processors = [
        processor
        for processor in ctx.catalog.processors.processors
        if processor.source == source_id and _exploration_meta(processor)
    ]
    if not exploration_processors:
        return
    st.write("#### Existing Explorations")
    st.dataframe(
        [
            {
                "Processor": processor.id,
                "Base": _exploration_meta(processor).get("base_processor", ""),
                "Dimensions": ", ".join(processor.group_by),
                "Status": _exploration_status(processor),
                "Expires": _exploration_meta(processor).get("expires_at", ""),
            }
            for processor in exploration_processors
        ],
        hide_index=True,
        width="stretch",
        height=180,
    )
    selected = st.selectbox(
        "Exploration To Promote",
        exploration_processors,
        format_func=lambda item: f"{item.id} ({_exploration_status(item)})",
        key=f"builder_exploration_promote_select_{source_id}",
        help=config_help.field_help("dimension.exploration_selector"),
    )
    if st.button(
        "Promote to permanent",
        icon=":material/publish:",
        key=f"builder_exploration_promote_{source_id}",
    ):
        processor_def = builder.processor_to_dict(selected)
        metadata = dict(processor_def.get("exploration", {}))
        metadata["temporary"] = False
        metadata["promoted"] = True
        metadata["promoted_at"] = _utc_now().isoformat()
        metadata.pop("expires_at", None)
        processor_def["exploration"] = metadata
        try:
            with builder.validated_catalog_transaction(
                ctx.workspace, source_columns_by_id=_observed_source_columns()
            ):
                builder.require_definition_baseline(
                    ctx.workspace,
                    kind="processor",
                    target_id=selected.id,
                    original_id=selected.id,
                    expected_hash=config_canonical.config_hash(builder.processor_to_dict(selected)),
                )
                builder.write_processor_definition(ctx.workspace, processor_def)
        except Exception as exc:  # pragma: no cover - Streamlit display path
            _record_builder_apply_failed(exc)
            logger.exception("Failed to promote exploration: processor=%s", selected.id)
            _render_apply_failure(exc)
        else:
            st.session_state["builder_apply_notice"] = (
                f"Exploration `{selected.id}` promoted to a permanent processor."
            )
            st.rerun(scope="app")


def _exploration_meta(processor: model.Processor) -> dict[str, Any]:
    del processor
    return {}


def _exploration_status(processor: model.Processor) -> str:
    metadata = _exploration_meta(processor)
    if metadata.get("promoted"):
        return "Promoted"
    expires_at = _parse_datetime(str(metadata.get("expires_at", "") or ""))
    if expires_at is not None and expires_at < _utc_now():
        return "Expired"
    return "Temporary"


def _default_entity_field(options: list[str], source: model.Source) -> str:
    for field in source.schema_.natural_key:
        if field in options:
            return str(field)
    for field in options:
        compact = field.casefold().replace("_", "").replace("-", "").replace(" ", "")
        if compact in {"customerid", "subjectid", "accountid", "entityid"}:
            return field
    for field in options:
        if dimension_profile.looks_like_identity_field(field):
            return field
    return options[0] if options else ""


def _default_topk_field(options: list[str]) -> str:
    preferred = ("Campaign", "CampaignName", "Issue", "Channel", "Treatment")
    for field in preferred:
        for option in options:
            if option.casefold() == field.casefold():
                return option
    return options[0] if options else ""


def _state_name(prefix: str, field: str, suffix: str) -> str:
    token = _slug_token(field).title().replace("_", "")
    return f"{prefix}{token}_{suffix}"


def _slug_token(value: str) -> str:
    text = str(value).strip().lower()
    chars = [char if char.isalnum() else "_" for char in text]
    return "_".join("".join(chars).split("_")).strip("_")


def _parse_datetime(value: str) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@st.fragment()
def _processor_builder(  # noqa: PLR0912, PLR0915
    ctx: ValueStreamContext, save_slot: Any, draft_slot: Any
) -> None:
    _claim_fragment_action_slots(save_slot, draft_slot)
    _begin_source_inspection_scope()
    processors = ctx.catalog.processors.processors
    delete_notice = st.session_state.pop("builder_processor_delete_notice", None)
    if delete_notice:
        st.toast(str(delete_notice), icon=":material/delete_sweep:")
    if not ctx.catalog.pipelines.sources:
        st.info("No sources configured.")
        save_slot.empty()
        return

    mode_options = ["Create New Processor"]
    if processors:
        mode_options.append("Edit Existing Processor")
    mode = _mode_button_selector(
        "builder_processor_mode",
        mode_options,
        default=mode_options[-1],
        help_key="processor.mode",
    )
    creating = mode == "Create New Processor"
    processor: model.Processor
    if creating:
        processor = _new_processor_template(ctx, _selected_new_processor_source_id(ctx))
    else:
        with st.container(key="vs_processor_picker"):
            processor_col, delete_col = st.columns([8, 2], vertical_alignment="bottom")
            picked = processor_col.selectbox(
                "Processor",
                processors,
                format_func=_processor_choice_label_edit,
                key="builder_processor_select",
                help=config_help.field_help("processor.selector"),
            )
            # Streamlit may retain an older model instance for the same selected ID.
            current = next((item for item in processors if item.id == picked.id), None)
            if current is None:
                st.warning("The selected processor no longer exists. Reload the catalog.")
                return
            processor = current
            if delete_col.button(
                "Delete processor",
                icon=":material/delete_forever:",
                width="stretch",
                key="builder_delete_processor",
                help=(
                    "Preview and remove only this processor together with its dependent "
                    "metrics and report definitions."
                ),
            ):
                st.session_state[f"builder_delete_processor_confirm_{processor.id}"] = False
                _delete_processor_dialog(ctx, processor.id)
    source = next(
        (
            candidate
            for candidate in ctx.catalog.pipelines.sources
            if candidate.id == processor.source
        ),
        None,
    )
    field_options = (
        _source_field_options(ctx, source, include_processor_fields=not creating)
        if source
        else list(processor.group_by)
    )
    field_mapping = (
        _source_rename_mapping(ctx, source, True)
        if source and _source_has_transform(source, "rename_capitalize")
        else {}
    )
    processor_def = builder.processor_to_dict(processor)
    opened_hash = (
        None if creating else _opened_form_hash(f"builder_proc_id_{processor.id}", processor_def)
    )

    with components.bordered_panel(
        "Processor Editor", "Configure the processor identity, source binding, and grain shape."
    ):
        identity_col, source_col, kind_col, description_col = st.columns(
            [1, 1, 1, 1],
            gap="xsmall",
            vertical_alignment="bottom",
        )
        processor_id = identity_col.text_input(
            "Processor ID",
            value=processor.id,
            key=f"builder_proc_id_{processor.id}",
            help=config_help.field_help("processor.id"),
        )
        source_ids = [source.id for source in ctx.catalog.pipelines.sources]
        sources_by_id = {source.id: source for source in ctx.catalog.pipelines.sources}
        source_key = (
            "builder_processor_new_source" if creating else f"builder_proc_source_{processor.id}"
        )
        source_id = source_col.selectbox(
            "Source",
            source_ids,
            index=source_ids.index(processor.source),
            format_func=lambda value: _source_choice_label_edit(sources_by_id[value]),
            key=source_key,
            help=config_help.field_help("processor.source"),
        )
        kind = kind_col.selectbox(
            "Kind",
            PROCESSOR_KINDS,
            index=PROCESSOR_KINDS.index(processor.kind),
            key=f"builder_proc_kind_{processor.id}",
            help=config_help.field_help("processor.kind"),
        )
        if creating:
            _seed_kind_description(processor.id, kind)
        description = description_col.text_input(
            "Description",
            value=processor.description,
            key=f"builder_proc_desc_{processor.id}",
            help=config_help.field_help("processor.description"),
        )
        _render_processor_kind_guide(kind)
        time_col, grain_col = st.columns(2)
        time_column = time_col.text_input(
            "Time Column",
            value=field_remap.remap_field_name(
                processor.time.column if processor.time and processor.time.column else "",
                field_mapping,
            ),
            key=f"builder_proc_time_{processor.id}",
            help=config_help.field_help("processor.time_column"),
        )
        base_grain = grain_col.selectbox(
            "Base Grain",
            list(forms.PROCESSOR_GRAIN_OPTIONS),
            index=builder.option_index(
                forms.PROCESSOR_GRAIN_OPTIONS,
                builder.display_grain(processor.time.grain),
            ),
            key=f"builder_proc_grain_{processor.id}",
            help=(
                "Finest stored time grain. Calendar dimensions at this grain and above "
                "are available for Group By and report fields."
            ),
        )
        calendar_dimensions = builder.calendar_dimensions_for_grain(base_grain)
        configured_frequency_column = str(processor_def.get("frequency_column") or "")
        group_options = builder.dedupe(
            [
                *field_options,
                *calendar_dimensions,
                *builder.frequency_group_options(kind, configured_frequency_column),
            ]
        )
        seeded_group_by = builder.group_by_for_kind_transition(
            field_remap.remap_field_list(processor.group_by, field_mapping),
            previous_kind=processor.kind,
            kind=kind,
            configured_frequency_column=configured_frequency_column,
        )
        group_by = st.multiselect(
            "Group By",
            group_options,
            default=[field for field in seeded_group_by if field in group_options],
            accept_new_options=True,
            key=f"builder_proc_group_{processor.id}",
            help=(
                "Persisted report dimensions. Selecting a daily grain makes Day, Week, "
                "Month, Quarter, and Year available here."
            ),
        )
        if creating and processor.group_by:
            st.caption(
                "Pre-filled from the workspace common dimensions (Dimensions step). "
                "Extend or trim freely for this processor."
            )
        dedup_keys: list[str] = []
        if builder.processor_supports_dedup(kind):
            seed_dedup_keys = [
                field
                for field in field_remap.remap_field_list(
                    [str(value) for value in getattr(processor, "dedup_keys", [])],
                    field_mapping,
                )
                if field
            ]
            dedup_keys = st.multiselect(
                "Dedup Keys",
                builder.dedupe([*field_options, *seed_dedup_keys]),
                default=seed_dedup_keys,
                accept_new_options=True,
                key=f"builder_proc_dedup_{processor.id}",
                help=(
                    "Rows sharing these column values within one load chunk are counted once. "
                    "Leave empty to aggregate every row."
                ),
            )
        kind_settings = _processor_kind_settings(
            processor,
            kind,
            field_options,
            field_mapping,
        )
        entities = kind_settings.get("entities")
        subject = str(entities.get("subject", "") or "") if isinstance(entities, dict) else ""
        if creating and kind in ENTITY_SUBJECT_PROCESSOR_KINDS and not subject:
            st.warning(
                "No subject/entity field could be inferred from the selected source's natural "
                "key or observed sample schema. The field is intentionally empty; choose an "
                "existing source field before applying if this processor uses entity identity."
            )

    state_key = f"builder_proc_states_{processor.id}"
    state_editor_key = f"builder_proc_state_editor_{processor.id}"
    editor_kind_key = f"{state_key}_selected_kind"
    previous_editor_kind = str(st.session_state.get(editor_kind_key, processor.kind))
    st.session_state[editor_kind_key] = kind
    leaving_frequency = (
        previous_editor_kind == "frequency_response" and kind != "frequency_response"
    )
    canonical_states = _canonical_kind_states(kind, kind_settings, processor_def)
    if canonical_states is not None:
        _render_canonical_states_panel(kind_settings, canonical_states, state_editor_key)
    states_baseline: model.Processor = processor
    if leaving_frequency:
        st.session_state[state_key] = _state_rows_from_definitions(
            builder.default_processor_state_definitions(kind, kind_settings)
        )
        st.session_state.pop(f"{state_key}_kind_signature", None)
        st.session_state.pop(f"{state_key}_kind_defaults", None)
        components.clear_pinned_editor(state_editor_key)
    elif creating and canonical_states is None:
        states_baseline = _kind_candidate_processor(processor, kind, kind_settings)
        _reseed_state_rows_for_kind(states_baseline, state_key, processor.id, field_mapping)
    if canonical_states is None and state_key not in st.session_state:
        st.session_state[state_key] = _state_rows(states_baseline, field_mapping)
    if canonical_states is None:
        if kind == "numeric_distribution":
            current_rows = builder.normalize_editor_rows(st.session_state[state_key])
            synced_rows = _with_numeric_property_state_rows(
                current_rows,
                builder.string_list(kind_settings.get("properties")),
                str(kind_settings.get("quantile_engine") or "tdigest"),
            )
            if synced_rows != current_rows:
                st.session_state[state_key] = synced_rows
                components.clear_pinned_editor(state_editor_key)
        state_frame = builder.editor_frame(
            st.session_state[state_key],
            ["State", "Type", "Source Column", "Parameters", "Derived From", "Enabled"],
            _blank_state_row,
        )
        with components.bordered_panel(
            "Processor Sketches",
            "Aggregate states this processor materializes — counters and sketches. "
            "Edit them here; the Sketch Helper below can add recommended sketches.",
        ):
            _render_state_rows_editor(
                state_key,
                state_editor_key,
                state_frame,
            )
            st.caption(
                "Sketch parameters omitted from the YAML use these effective defaults: "
                + "; ".join(
                    f"{sketch_type}: "
                    + ", ".join(f"{name}={value}" for name, value in params.items())
                    for sketch_type, params in model.DEFAULT_STATE_PARAMETERS.items()
                )
                + "."
            )
            st.caption(
                "Applying a public t-digest or KLL state also creates its distribution "
                "metric automatically. Numeric variance states also create a standard "
                "deviation metric as sqrt(variance). Positive/negative outcome digests "
                "remain inputs for curve and calibration metrics."
            )

    filter_expression = builder.first_filter_expression(processor)
    filter_state = builder.condition_state_from_expression(filter_expression)
    filter_mode_key = f"builder_proc_filter_mode_{processor.id}"
    if filter_mode_key not in st.session_state:
        st.session_state[filter_mode_key] = "Rules" if filter_state is not None else "Raw AST"
    with components.bordered_panel(
        "Processor Filter", "Optional pre-aggregation filter for this processor."
    ):
        mode = st.segmented_control(
            "Filter Mode",
            ["Rules", "Raw AST"],
            default=st.session_state[filter_mode_key],
            key=f"{filter_mode_key}_control",
            help=config_help.field_help("processor.filter_mode"),
        ) or str(st.session_state[filter_mode_key])
        st.session_state[filter_mode_key] = mode
        if mode == "Rules":
            rows_key = f"builder_proc_filter_rows_{processor.id}"
            _seed_filter_editor_state(rows_key, filter_state)
            filter_frame = builder.editor_frame(
                st.session_state[rows_key],
                ["Ref", "Field", "Operator", "Value", "Enabled"],
                builder.blank_filter_row,
            )
            _render_filter_rows_editor(
                rows_key,
                f"builder_proc_filter_editor_{processor.id}",
                filter_frame,
                field_options,
                value_width="medium",
            )
            try:
                compiled_filter = _compiled_filter_expression(rows_key)
            except ValueError:
                logger.exception(
                    "Failed to compile processor filter rows: processor=%s", processor.id
                )
                compiled_filter = None
        else:
            raw_key = f"builder_proc_raw_filter_{processor.id}"
            raw_filter = st.text_area(
                "Filter AST YAML",
                value=st.session_state.setdefault(
                    raw_key, builder.expression_yaml(filter_expression)
                ),
                height=220,
                key=f"{raw_key}_editor",
                help=config_help.field_help("processor.filter_ast"),
            )
            compiled_filter = (
                builder.parse_expression_yaml(raw_filter) if raw_filter.strip() else None
            )

    if source is not None and not creating and kind == "entity_set":
        _sketch_states_panel(ctx, source, processor, field_options, state_key)

    existing_time = processor.time.model_dump(mode="json", exclude_none=True)
    time_def = {
        "property": time_column.strip(),
        "grain": model.normalize_grain_name(base_grain),
        "calendar": existing_time.get("calendar", {}),
    }
    processor_def.update(
        {
            "id": processor_id.strip(),
            "source": source_id,
            "kind": kind,
            "description": description.strip(),
            "group_by": group_by,
            "time": time_def,
        }
    )
    cleaned_dedup_keys = builder.dedupe(
        [str(value).strip() for value in dedup_keys if str(value).strip()]
    )
    if cleaned_dedup_keys:
        processor_def["dedup_keys"] = cleaned_dedup_keys
    else:
        processor_def.pop("dedup_keys", None)
    for managed_key in forms.PROCESSOR_KIND_MANAGED_FIELDS:
        processor_def.pop(managed_key, None)
    processor_def.update(kind_settings)
    processor_def["group_by"] = builder.group_by_for_kind_transition(
        group_by,
        previous_kind=processor.kind,
        kind=kind,
        configured_frequency_column=str(
            builder.processor_to_dict(processor).get("frequency_column") or ""
        ),
        frequency_column=str(kind_settings.get("frequency_column") or ""),
    )
    state_rows_valid = True
    if canonical_states is not None:
        processor_def["states"] = canonical_states
    else:
        try:
            processor_def["states"] = _build_state_defs(
                states_baseline,
                st.session_state.get(state_key, _state_rows(states_baseline, field_mapping)),
            )
        except ValueError as exc:
            state_rows_valid = False
            st.warning(str(exc))
            processor_def["states"] = {
                name: spec.model_dump(mode="json", exclude_none=True)
                for name, spec in model.effective_processor_states(states_baseline).items()
            }
    if compiled_filter:
        processor_def["filter"] = compiled_filter
    else:
        processor_def.pop("filter", None)
    if not creating:
        processor_def = _preserve_untouched_processor_definition(processor, processor_def)
    _technical_yaml(
        "Generated processor YAML",
        yaml.safe_dump({"processors": [processor_def]}, sort_keys=False),
    )
    if creating:
        draft_status = builder.builder_template_draft_status(
            st.session_state,
            "processor:new",
            f"builder_proc_template_baseline_{processor.id}",
            processor_def,
        )
    else:
        draft_status = builder.builder_draft_status(
            f"processor:{processor.id}",
            builder.processor_to_dict(processor),
            processor_def,
        )
    if _render_editor_primary_action(
        save_slot=save_slot,
        draft_slot=draft_slot,
        status=draft_status,
        opened_hash=opened_hash,
        valid=bool(processor_id.strip()) and state_rows_valid,
        invalid_reason="Enter a Processor ID."
        if not processor_id.strip()
        else "Correct the state definitions.",
        widget_prefixes=("builder_processor_", "builder_proc_"),
        preserve_widget_keys=("builder_processor_mode",),
        help_text=(
            "Validate and apply this processor to the active workspace. "
            "Use Data Load separately to materialize aggregates."
        ),
    ):
        try:
            renamed = not creating and processor_id.strip() != processor.id
            created_metric_ids: list[str]
            if renamed:
                # An edited ID is a rename: keep one definition and retarget
                # metric sources instead of leaving the old id behind as a copy.
                created_metric_ids = builder.rename_processor_definition(
                    ctx.workspace,
                    processor.id,
                    processor_def,
                    expected_hash=draft_status.baseline_hash,
                    source_columns_by_id=_observed_source_columns(),
                )
            else:
                with builder.validated_catalog_transaction(
                    ctx.workspace, source_columns_by_id=_observed_source_columns()
                ):
                    builder.require_definition_baseline(
                        ctx.workspace,
                        kind="processor",
                        target_id=processor_id.strip(),
                        original_id=None if creating else processor.id,
                        expected_hash=draft_status.baseline_hash,
                    )
                    created_metric_ids = builder.write_processor_definition(
                        ctx.workspace,
                        processor_def,
                    )
            if creating:
                message = "Processor created."
            elif renamed:
                message = f"Processor renamed from `{processor.id}` to `{processor_id.strip()}`."
            else:
                message = "Processor written."
            if created_metric_ids:
                metric_list = ", ".join(f"`{metric_id}`" for metric_id in created_metric_ids)
                message += f" Added generated metrics automatically: {metric_list}."
            _complete_builder_apply(
                status=draft_status,
                scope="processor",
                label=description.strip() or humanize_identifier(processor_id.strip()),
                source_ids=[source_id],
                message=message + " Use Data Load to refresh matching aggregates.",
                widget_prefixes=("builder_processor_", "builder_proc_"),
                preserve_widget_keys=("builder_processor_mode",),
                state_updates={"builder_processor_mode": "Edit Existing Processor"},
            )
        except Exception as exc:  # pragma: no cover - Streamlit display path
            _record_builder_apply_failed(exc)
            logger.exception(
                "Failed to write processor definition: processor=%s", processor_id.strip()
            )
            _render_apply_failure(exc)


def _processor_kind_settings(
    processor: model.Processor,
    kind: str,
    field_options: list[str],
    field_mapping: dict[str, str],
) -> dict[str, Any]:
    processor_def = _remap_processor_def_fields(builder.processor_to_dict(processor), field_mapping)
    return forms.processor_kind_fields(
        processor_def,
        kind,
        field_options=field_options,
        key_prefix=f"builder_proc_{processor.id}",
    )


def _seed_kind_description(processor_id: str, kind: str) -> None:
    """Auto-fill a new processor's description with the kind definition.

    Text the user typed themselves is never overwritten; only an empty
    description or a previous kind's auto-generated text is replaced.
    """
    guide = forms.processor_kind_guide(kind)
    if guide is None:
        return
    description_key = f"builder_proc_desc_{processor_id}"
    seeded_kind_key = f"{description_key}_seeded_kind"
    if st.session_state.get(seeded_kind_key) == kind:
        return
    current = str(st.session_state.get(description_key, "") or "").strip()
    auto_texts = {entry.summary for entry in forms.PROCESSOR_KIND_GUIDE.values()}
    if current and current not in auto_texts:
        st.session_state[seeded_kind_key] = kind
        return
    st.session_state[description_key] = guide.summary
    st.session_state[seeded_kind_key] = kind


def _render_processor_kind_guide(kind: str) -> None:
    """Show the kind definition and its typical KPIs below Group By."""

    guide = forms.processor_kind_guide(kind)
    if guide is None:
        return
    st.caption(f"**{humanize_identifier(kind)}** — {guide.summary} {guide.purposes}")
    st.caption("Example KPIs: " + ", ".join(guide.example_kpis) + ".")


def _kind_candidate_processor(
    processor: model.Processor,
    kind: str,
    kind_settings: dict[str, Any],
) -> model.Processor:
    """Re-shape the creating template into the currently selected kind."""

    candidate_def = builder.processor_to_dict(processor)
    for managed_key in forms.PROCESSOR_KIND_MANAGED_FIELDS:
        candidate_def.pop(managed_key, None)
    if not builder.processor_supports_dedup(kind):
        candidate_def.pop("dedup_keys", None)
    candidate_def.update(kind_settings)
    candidate_def["kind"] = kind
    canonical_states = _canonical_kind_states(kind, kind_settings)
    candidate_def["states"] = builder.default_processor_state_definitions(kind, kind_settings)
    if canonical_states is not None:
        # States are required by the model, so a kind that owns its contract has
        # to seed it here or the reshape below can never validate.
        candidate_def["states"] = canonical_states
        candidate_def["group_by"] = builder.group_by_for_kind_transition(
            builder.string_list(candidate_def.get("group_by")),
            previous_kind=processor.kind,
            kind=kind,
            configured_frequency_column=str(
                builder.processor_to_dict(processor).get("frequency_column") or ""
            ),
            frequency_column=str(kind_settings.get("frequency_column") or ""),
        )
    try:
        return model.Processors.model_validate(
            {"catalog_version": 2, "processors": [candidate_def]}
        ).processors[0]
    except Exception:  # incomplete kind settings keep the prior shape
        return processor


def _reseed_state_rows_for_kind(
    states_baseline: model.Processor,
    state_key: str,
    processor_id: str,
    field_mapping: dict[str, str],
) -> None:
    """Refresh the Processor Sketches grid when the kind's default states change.

    Changing the kind (or a setting that alters its default states, such as
    the entity column) swaps in the new defaults, but rows the user added or
    edited are carried over instead of being wiped: any row that does not
    match one of the previously seeded defaults survives the reseed and wins
    over a new default with the same state name.
    """
    rows = _state_rows(states_baseline, field_mapping)
    signature = json.dumps([_editable_state_row_signature(row) for row in rows])
    signature_key = f"{state_key}_kind_signature"
    defaults_key = f"{state_key}_kind_defaults"
    if st.session_state.get(signature_key) == signature and state_key in st.session_state:
        return
    merged = list(rows)
    previous_defaults = st.session_state.get(defaults_key)
    current_rows = st.session_state.get(state_key)
    if isinstance(previous_defaults, list) and isinstance(current_rows, list):
        default_signatures = {
            _editable_state_row_signature(row) for row in previous_defaults if isinstance(row, dict)
        }
        custom_rows = [
            row
            for row in current_rows
            if isinstance(row, dict)
            and _editable_state_row_signature(row) not in default_signatures
        ]
        if custom_rows:
            custom_names = {row.get("State") for row in custom_rows}
            merged = [row for row in rows if row.get("State") not in custom_names]
            merged.extend(custom_rows)
    st.session_state[state_key] = merged
    st.session_state[signature_key] = signature
    st.session_state[defaults_key] = copy.deepcopy(rows)
    st.session_state.pop(f"builder_proc_state_editor_{processor_id}", None)


def _editable_state_row_signature(row: dict[str, Any]) -> tuple[Any, Any, Any, bool]:
    """Return the user-editable state values that distinguish a custom row."""

    return (
        row.get("State"),
        row.get("Type"),
        row.get("Source Column"),
        bool(row.get("Enabled", True)),
    )


def _remap_processor_def_fields(
    processor_def: dict[str, Any],
    field_mapping: dict[str, str],
) -> dict[str, Any]:
    """Remap source-field references in a processor definition copy."""
    if not field_mapping:
        return processor_def
    out: dict[str, Any] = yaml.safe_load(yaml.safe_dump(processor_def, sort_keys=False))
    entities = out.get("entities")
    if isinstance(entities, dict) and entities.get("subject"):
        entities["subject"] = field_remap.remap_field_name(str(entities["subject"]), field_mapping)
    outcome = out.get("outcome")
    if isinstance(outcome, dict) and outcome.get("column"):
        outcome["column"] = field_remap.remap_field_name(str(outcome["column"]), field_mapping)
    for key in ("variant_column",):
        if out.get(key):
            out[key] = field_remap.remap_field_name(str(out[key]), field_mapping)
    for key in ("properties", "scope_by"):
        values = out.get(key)
        if isinstance(values, list):
            out[key] = field_remap.remap_field_list([str(item) for item in values], field_mapping)
    score_properties = out.get("score_properties")
    if isinstance(score_properties, list):
        for item in score_properties:
            if isinstance(item, dict) and item.get("column"):
                item["column"] = field_remap.remap_field_name(str(item["column"]), field_mapping)
    # frequency_response binds raw source columns by role; without remapping
    # them the pickers would seed values no longer present in the source.
    columns = out.get("columns")
    if isinstance(columns, dict):
        out["columns"] = _remapped_column_bindings(columns, field_mapping)
    return out


def _remapped_column_bindings(
    columns: dict[str, Any],
    field_mapping: dict[str, str],
) -> dict[str, Any]:
    """Return role-keyed column bindings with their source fields remapped."""

    return {
        role: field_remap.remap_field_name(str(column), field_mapping) if column else column
        for role, column in columns.items()
    }


def _repair_metric_processors(
    workspace: Path,
    catalog: model.Catalog,
    missing: dict[str, str],
    save_slot: Any,
    draft_slot: Any,
) -> None:
    """Repair orphaned bindings together so a partial fix never publishes an invalid catalog."""
    st.warning(
        "Missing processors. Choose a replacement for each affected metric. Calculations and report bindings will be preserved."
    )
    processors = {proc.id: proc for proc in catalog.processors.processors}
    candidate = catalog.model_copy(deep=True)
    proposed = dict(missing)
    for name, old_id in missing.items():
        metric = candidate.metrics.metrics[name]
        replacement = st.selectbox(
            f"Replacement processor for {name}",
            [
                pid
                for pid, proc in processors.items()
                if metric.kind in builder.metric_kind_options(proc)
            ],
            index=None,
            placeholder=f"Missing: {old_id}",
            key=f"builder_repair_processor_{name}",
        )
        if replacement:
            proposed[name] = replacement
            candidate.metrics.metrics[name] = metric.model_copy(update={"processor": replacement})
            st.caption(f"{name} · {old_id} → {replacement}")
    status = builder.builder_draft_status("metric:repair:processors", missing, proposed)
    columns = _observed_source_columns()
    result = validate_catalog(candidate, source_columns_by_id=columns)
    if status.dirty:
        components.render_validation_summary(result.issues, ok=result.ok)
    if not _render_editor_primary_action(
        save_slot=save_slot,
        draft_slot=draft_slot,
        status=status,
        valid=result.ok,
        widget_prefixes=("builder_repair_processor_",),
        help_text="Apply the reviewed processor replacements together.",
        invalid_reason="Resolve the remaining processor and report errors before applying.",
        hide_invalid_apply=True,
    ):
        return
    try:
        with builder.validated_catalog_transaction(workspace, source_columns_by_id=columns):
            builder.require_catalog_revision(
                workspace, config_canonical.catalog_config_hash(catalog)
            )
            for name in proposed:
                builder.write_metric_definition(
                    workspace, name, builder.metric_to_dict(candidate.metrics.metrics[name])
                )
    except Exception as exc:
        _record_builder_apply_failed(exc)
        _render_apply_failure(exc)
        return
    _complete_builder_apply(
        status=status,
        scope="metric",
        label="Metric processors",
        message="Metric processor references repaired.",
        widget_prefixes=("builder_repair_processor_",),
    )


_RECIPE_DRAFT = "recipe:library"
_RECIPE_PREFIX = "builder_kpi_recipes_"


def _recipe_input(key: str) -> bool:
    """Only restore editable recipe values. Never replay a review or submit event."""
    return (
        key.startswith(_RECIPE_PREFIX)
        and (
            key.endswith(
                (
                    "_search",
                    "_recipe",
                    "_domain",
                    "_metric_id",
                    "_add_to_report",
                    "_report_target",
                    "_report_name",
                    "_choice",
                    "_population",
                    "_field",
                    "_algorithm",
                )
            )
            or key.startswith(f"{_RECIPE_PREFIX}processor_")
            or "_parameter_" in key
        )
        and not key.endswith(("_review", "_confirm", "_preview_fingerprint"))
    )


def _restore_recipe_inputs() -> None:
    if f"{_RECIPE_PREFIX}search" in st.session_state:
        return
    for key in list(st.session_state):
        if str(key).startswith(_RECIPE_PREFIX) and str(key).endswith("_preview_fingerprint"):
            st.session_state.pop(key, None)
    draft = builder.registered_builder_draft(st.session_state, _RECIPE_DRAFT)
    if draft:
        for key, value in draft["widget_state"].items():
            if _recipe_input(key):
                st.session_state[key] = value
        st.caption("Recipe draft restored. Review the current changes before applying.")


def _track_recipe_inputs() -> None:
    state = st.session_state
    values = {str(k): v for k, v in state.items() if _recipe_input(str(k))}
    initial = f"{_RECIPE_PREFIX}baseline"
    if initial not in state and builder.registered_builder_draft(state, _RECIPE_DRAFT):
        state[initial] = {}
    status = builder.builder_template_draft_status(state, _RECIPE_DRAFT, initial, values)
    existing = builder.update_builder_draft_registry(state, status, widget_prefixes=tuple(values))
    if status.dirty or existing:
        _persist_builder_checkpoint()
    if status.dirty:
        st.button(
            "Discard recipe draft",
            key="builder_discard_recipe_draft",
            on_click=_discard_registered_builder_draft,
            args=(_RECIPE_DRAFT, (_RECIPE_PREFIX,)),
        )


@st.fragment()
def _metric_builder(  # noqa: PLR0911, PLR0912, PLR0915
    workspace: Path,
    catalog: model.Catalog,
    save_slot: Any,
    draft_slot: Any,
) -> None:
    _claim_fragment_action_slots(save_slot, draft_slot)
    delete_notice = st.session_state.pop("builder_metric_delete_notice", None)
    if delete_notice:
        st.toast(str(delete_notice), icon=":material/delete_sweep:")
    processors = catalog.processors.processors
    if not processors and not catalog.metrics.metrics:
        st.info("No processors configured.")
        save_slot.empty()
        return

    metric_names = sorted(catalog.metrics.metrics)
    metric_defs_by_name = {
        name: builder.metric_to_dict(catalog.metrics.metrics[name]) for name in metric_names
    }
    feedback = _consume_pending_metric_refresh(st.session_state, metric_defs_by_name)
    if feedback:
        _render_metric_write_feedback(feedback)

    available = {proc.id for proc in processors}
    missing = {
        name: metric.processor
        for name, metric in catalog.metrics.metrics.items()
        if metric.processor not in available
    }
    if missing:
        st.warning("Metrics requiring processor repair: " + ", ".join(sorted(missing)))
    mode_options = _metric_mode_options(metric_names) if processors else [METRIC_ACTION_EDIT]
    with st.container(border=True):
        st.write("### Metric Workflow")
        st.caption(
            "Create a metric from a reviewed recipe or from scratch, then use the same "
            "editor to inspect and maintain catalog metrics."
        )
        mode = _mode_button_selector(
            "builder_metric_mode",
            mode_options,
            default=METRIC_ACTION_EDIT if not processors else mode_options[0],
            help_key="metric.action",
        )
        creation_method = METRIC_CREATE_LIBRARY
        if mode == METRIC_ACTION_CREATE:
            creation_method = (
                st.segmented_control(
                    "Create from",
                    [METRIC_CREATE_LIBRARY, METRIC_CREATE_SCRATCH],
                    default=None
                    if "builder_metric_creation_method" in st.session_state
                    else METRIC_CREATE_LIBRARY,
                    selection_mode="single",
                    key="builder_metric_creation_method",
                    help=config_help.field_help("metric.create_from"),
                )
                or METRIC_CREATE_LIBRARY
            )
            if creation_method == METRIC_CREATE_LIBRARY:
                st.caption(
                    "Choose a documented business KPI, bind it to processor fields and "
                    "algorithms, and add the generated metric to the catalog."
                )
            else:
                st.caption(
                    "Choose a processor and metric kind, then define the calculation directly."
                )
        else:
            st.caption(
                "Search for a metric directly, or use processor and kind to move through "
                "compatible metrics."
            )

    if mode == METRIC_ACTION_CREATE:
        pending_token = f"create_{int(st.session_state.get('builder_metric_create_counter', 0))}"
        scratch_started = bool(st.session_state.get(f"builder_metric_processor_{pending_token}"))
        if creation_method != METRIC_CREATE_SCRATCH or not scratch_started:
            _offer_unfinished_metric_draft(draft_slot)

    if mode == METRIC_ACTION_CREATE and creation_method == METRIC_CREATE_LIBRARY:
        _restore_recipe_inputs()
        recipe_request = recipe_library.render_recipe_library(
            catalog=catalog,
            key_prefix="builder_kpi_recipes",
            preserve_draft_inputs=True,
            submit_label="Add recipe to catalog",
            expanded=True,
            submit_placeholder=_ApplyActionSlot(save_slot),
        )
        _track_recipe_inputs()
        if recipe_request is None:
            return
        _record_builder_valid_proposal()
        _record_builder_reviewed()
        try:
            with builder.validated_catalog_transaction(
                workspace, source_columns_by_id=_observed_source_columns()
            ):
                builder.require_catalog_revision(
                    workspace, config_canonical.catalog_config_hash(catalog)
                )
                builder.require_metric_baseline(workspace, recipe_request.metric_id, None)
                # Write the explicitly authored metric first. Processor writing
                # then sees its digest binding and creates defaults only for
                # otherwise-unexposed digest states.
                builder.write_metric_definition(
                    workspace,
                    recipe_request.metric_id,
                    recipe_request.metric_def,
                )
                if recipe_request.processor_def:
                    builder.write_processor_definition(
                        workspace,
                        recipe_request.processor_def,
                    )
                if recipe_request.report_target and recipe_request.tile_def:
                    target = recipe_request.report_target
                    builder.write_tile_definition(
                        workspace,
                        dashboard_id=target.dashboard_id,
                        dashboard_title=target.dashboard_title,
                        page_id=target.page_id,
                        page_title=target.page_title,
                        tile=recipe_request.tile_def,
                    )
            outcome_scope = (
                "recipe_with_state" if recipe_request.materialization is not None else "metric"
            )
            outcome_sources = (
                [recipe_request.materialization.source_id]
                if recipe_request.materialization is not None
                else []
            )
            apply_outcome = builder.builder_apply_outcome(
                humanize_identifier(recipe_request.metric_id),
                source_ids=outcome_sources,
                requires_data_run=outcome_scope == "recipe_with_state",
            )
            _queue_builder_widget_cleanup(
                draft_key=_RECIPE_DRAFT, widget_prefixes=(_RECIPE_PREFIX,)
            )
            tile_path = None
            if recipe_request.report_target and recipe_request.tile_def:
                target = recipe_request.report_target
                tile_path = (
                    f"{target.dashboard_id}/{target.page_id}/{recipe_request.tile_def['id']}"
                )
            elif not any(
                page.tiles for board in catalog.dashboards.dashboards for page in board.pages
            ) and not any(
                key.startswith("report:")
                for key in st.session_state.get(builder.BUILDER_DRAFTS_KEY, {})
            ):
                # Prepare the visual editor without replacing an unfinished tile draft.
                _start_new_tile_editor(st.session_state)
                st.session_state["builder_tile_seed"] = (
                    None,
                    None,
                    {"metric": recipe_request.metric_id},
                )
            _store_builder_apply_outcome(
                apply_outcome, metric_id=recipe_request.metric_id, tile_path=tile_path
            )
            _record_builder_applied(apply_outcome)
            st.session_state["builder_apply_notice"] = (
                f"Metric {humanize_identifier(recipe_request.metric_id)!r} applied."
            )
            _queue_metric_refresh(
                st.session_state,
                metric_id=recipe_request.metric_id,
                metric_def=recipe_request.metric_def,
                message=(
                    f"Metric `{recipe_request.metric_id}` was added to "
                    "`catalog/metrics.yaml` and opened for editing."
                ),
                issues=[],
                materialization=recipe_request.materialization,
            )
            st.rerun(scope="app")
        except Exception as exc:  # pragma: no cover - Streamlit display path
            _record_builder_apply_failed(exc)
            logger.exception("Failed to add KPI recipe to the catalog")
            _render_apply_failure(exc)
            return

    left, right = st.columns([1.05, 1.2], gap="small")
    with left, st.container(border=True):
        editing = mode == METRIC_ACTION_EDIT
        st.write("### Edit Metric" if editing else "### Create Metric From Scratch")
        last_mode = st.session_state.get("builder_metric_last_mode")
        if last_mode != mode:
            st.session_state["builder_metric_last_mode"] = mode
            if mode == METRIC_ACTION_CREATE:
                st.session_state["builder_metric_create_counter"] = (
                    int(st.session_state.get("builder_metric_create_counter", 0)) + 1
                )
        selected_metric_name = ""
        opened_hash = None
        seed_metric_def: dict[str, Any] = {}
        seed_kind = ""
        metric_label = ""
        metric_name = ""
        if editing:
            editable_processors = _metric_processors_for_definitions(
                processors, metric_defs_by_name
            )
            editable_metric_names = _sync_metric_edit_controls(
                st.session_state,
                metric_defs_by_name,
                [processor.id for processor in editable_processors],
            )
            if not editable_metric_names:
                st.info("No editable metrics are available.")
                save_slot.empty()
                return
            metric_col, delete_col = st.columns([3, 1], vertical_alignment="bottom")
            option_labels = _metric_option_labels(catalog)
            selected_metric_name = metric_col.selectbox(
                "Metric",
                editable_metric_names,
                format_func=lambda name: (
                    (f"Repair · {name} · " if name in missing else "") + option_labels[name]
                ),
                key=METRIC_EDIT_SELECTOR_KEY,
                help=config_help.field_help("metric.selector"),
                on_change=_mark_metric_edit_sync,
                args=("metric",),
            )
            if delete_col.button(
                "Delete metric",
                icon=":material/delete_forever:",
                width="stretch",
                key="builder_delete_metric",
                help=(
                    "Preview this exact metric's dependent report tiles. Other metrics are "
                    "never selected implicitly."
                ),
            ):
                st.session_state[f"builder_delete_metric_confirm_{selected_metric_name}"] = False
                st.session_state[f"builder_delete_metric_tiles_{selected_metric_name}"] = False
                _delete_metric_dialog(workspace, catalog, selected_metric_name)
            st.caption(f"Metric ID: `{selected_metric_name}`")
            if selected_metric_name in missing:
                if not processors:
                    st.info("Create a processor in Processors before repairing these metrics.")
                    save_slot.empty()
                    return
                _repair_metric_processors(workspace, catalog, missing, save_slot, draft_slot)
                return
            editable_processors_by_id = {
                editable_processor.id: editable_processor
                for editable_processor in editable_processors
            }
            processor_id = st.selectbox(
                "Processor",
                list(editable_processors_by_id),
                format_func=lambda value: _processor_choice_label(value, editable_processors_by_id),
                key=METRIC_EDIT_PROCESSOR_KEY,
                help=config_help.field_help("metric.processor"),
                on_change=_mark_metric_edit_sync,
                args=("processor",),
            )
            processor = editable_processors_by_id[str(processor_id)]
            metric_kinds = _metric_kinds_for_source(metric_defs_by_name, processor.id)
            if not metric_kinds:
                st.info("Selected processor has no editable metric kinds.")
                save_slot.empty()
                return
            metric_kind = st.selectbox(
                "Metric Kind",
                metric_kinds,
                format_func=builder.metric_kind_label,
                key=METRIC_EDIT_KIND_KEY,
                help=config_help.field_help("metric.kind"),
                on_change=_mark_metric_edit_sync,
                args=("kind",),
            )
            st.caption(builder.metric_kind_help(metric_kind))
            st.session_state["builder_metric_selected_id"] = selected_metric_name
            seed_metric_def = metric_defs_by_name[selected_metric_name]
            seed_kind = metric_kind
            metric_name = selected_metric_name
            metric_token = f"edit_{selected_metric_name}"
        else:
            create_counter = int(st.session_state.get("builder_metric_create_counter", 0))
            create_token = f"create_{create_counter}"
            processors_by_id = {processor.id: processor for processor in processors}
            processor_ids = list(processors_by_id)
            processor_choice = st.selectbox(
                "Processor",
                processor_ids,
                index=None,
                placeholder="Select processor",
                format_func=lambda value: _processor_choice_label(value, processors_by_id),
                key=f"builder_metric_processor_{create_token}",
                help=config_help.field_help("metric.processor"),
            )
            if not processor_choice:
                st.info("Select a processor to create a metric.")
                save_slot.empty()
                return
            processor = processors_by_id[str(processor_choice)]
            metric_kind_options = builder.metric_kind_options(processor)
            if not metric_kind_options:
                st.warning("Selected processor has no executable metric kinds yet.")
                save_slot.empty()
                return
            selected_kind = st.selectbox(
                "Metric Kind",
                metric_kind_options,
                index=None,
                placeholder="Select metric kind",
                format_func=builder.metric_kind_label,
                key=f"builder_metric_kind_{create_token}_{processor.id}",
                help=config_help.field_help("metric.kind"),
            )
            if not selected_kind:
                st.info("Select a metric kind to continue.")
                save_slot.empty()
                return
            metric_kind = selected_kind
            st.caption(builder.metric_kind_help(metric_kind))
            metric_token = f"{create_token}_{processor.id}_{metric_kind}"
            metric_label = st.text_input(
                "Metric Display Name",
                value="",
                placeholder=builder.title_from_identifier(
                    builder.default_metric_name(processor, metric_kind)
                ),
                key=f"builder_metric_name_{metric_token}_{processor.id}_{metric_kind}",
                help="Human-readable name used in reports, confirmations, and selectors.",
            )
            suggested_metric_id = (
                builder.stable_catalog_id(
                    metric_label,
                    fallback="metric",
                    parent_id=processor.id,
                    existing_ids=metric_names,
                )
                if metric_label.strip()
                else ""
            )
            entered_metric_id = st.text_input(
                "Metric ID",
                value="",
                placeholder=suggested_metric_id or "Enter a display name to generate an ID",
                key=f"builder_metric_id_{metric_token}_{processor.id}_{metric_kind}",
                help=(
                    "Stable technical reference used in YAML. Leave blank to use the "
                    "readable suggestion; letters, numbers, and underscores are supported."
                ),
            )
            metric_name = entered_metric_id.strip() or suggested_metric_id
            if metric_name and not builder.catalog_id_is_safe(metric_name):
                st.error(
                    "Metric ID must start with an ASCII letter and contain only ASCII "
                    "letters, numbers, and underscores."
                )
        if editing:
            seed_display = seed_metric_def.get("display")
            seed_display = dict(seed_display) if isinstance(seed_display, Mapping) else {}
            label_key = f"builder_metric_label_{metric_token}_{processor.id}_{metric_kind}"
            opened_hash = _opened_form_hash(label_key, seed_metric_def)
            metric_label = st.text_input(
                "Metric Label",
                value=str(seed_display.get("label", "") or ""),
                placeholder=humanize_identifier(metric_name),
                key=label_key,
                help=(
                    "Human-readable name used in reports and selectors. "
                    "Leave blank to derive it from the Metric ID."
                ),
            )
        description = st.text_area(
            "Description",
            value=str(seed_metric_def.get("description", "") or ""),
            height=80,
            key=f"builder_metric_desc_{metric_token}_{processor.id}_{metric_kind}",
            help=config_help.field_help("metric.description"),
        )
        depends_on = st.text_input(
            "Depends On",
            value=", ".join(map(str, seed_metric_def.get("depends_on", []) or [])),
            key=f"builder_metric_depends_{metric_token}_{processor.id}_{metric_kind}",
            placeholder="metric_a, metric_b",
            help=config_help.field_help("metric.depends_on"),
        )
        display = _metric_display_controls(
            seed_metric_def.get("display"),
            label=metric_label,
            key_suffix=f"{metric_token}_{processor.id}_{metric_kind}",
        )
        metric_def = _metric_definition_form(
            processor,
            metric_kind,
            seed=seed_metric_def if seed_kind == metric_kind else {},
            key_suffix=f"{metric_token}_{processor.id}_{metric_kind}",
        )
        if metric_def is None:
            # Even a syntax error is an edit. Keep its exact widget text for Restore,
            # without letting an invalid expression reach validation or the writer.
            raw_key = (
                f"builder_metric_{metric_token}_{processor.id}_{metric_kind}_formula_expression"
            )
            if metric_kind == "formula" and raw_key in st.session_state:
                incomplete = {"unfinished_expression": st.session_state[raw_key]}
                if editing:
                    invalid_status = builder.builder_draft_status(
                        f"metric:{selected_metric_name}", seed_metric_def, incomplete
                    )
                else:
                    invalid_status = builder.builder_draft_status(
                        f"metric:new:{metric_token}",
                        st.session_state.get(
                            f"builder_metric_template_baseline_{metric_token}", {}
                        ),
                        incomplete,
                    )
                _render_editor_primary_action(
                    save_slot=save_slot,
                    draft_slot=draft_slot,
                    status=invalid_status,
                    opened_hash=opened_hash,
                    valid=False,
                    widget_prefixes=("builder_metric_",),
                    preserve_widget_keys=_METRIC_DRAFT_PRESERVE_KEYS,
                    help_text="Correct the expression before applying.",
                    invalid_reason="Correct Expression YAML before applying.",
                    hide_invalid_apply=True,
                )
            return
        if description.strip():
            metric_def["description"] = description.strip()
        dependencies = [item.strip() for item in depends_on.split(",") if item.strip()]
        if dependencies:
            metric_def["depends_on"] = dependencies
        if display:
            metric_def["display"] = display
        if not editing and metric_label.strip():
            metric_display = dict(metric_def.get("display", {}))
            metric_display.setdefault("label", metric_label.strip())
            metric_def["display"] = metric_display
        output_metric_name = metric_name.strip() or "metric_id"
        try:
            metric_outputs = builder.metric_outputs_from_definition(
                output_metric_name,
                metric_def,
            )
        except ValueError:
            metric_outputs = []
        st.text_input(
            "Outputs",
            value=", ".join(metric_outputs),
            disabled=True,
            key=(
                f"builder_metric_outputs_{metric_token}_"
                f"{builder.widget_key_fragment('|'.join(metric_outputs))}"
            ),
            help=(
                "Read-only columns produced by this metric. Report controls that consume "
                "a metric output can select only from this list."
            ),
        )
        if editing:
            metric_def = _preserve_untouched_metric_definition(seed_metric_def, metric_def)
        metric_display_name = str(
            (metric_def.get("display") or {}).get("label")
            or metric_label
            or humanize_identifier(metric_name)
        ).strip()
        metric_ready = (
            bool(metric_name.strip())
            and builder.catalog_id_is_safe(metric_name.strip())
            and (editing or bool(metric_label.strip()))
        )
        if editing:
            draft_status = builder.builder_draft_status(
                f"metric:{selected_metric_name}",
                seed_metric_def,
                metric_def,
            )
        else:
            # The baseline must be the pristine kind template: user-authored
            # identity fields may already hold text by the time the kind form
            # first completes (e.g. a state picked after typing the name), and
            # capturing them would make the finished draft compare clean.
            pristine_def = {
                field: value
                for field, value in metric_def.items()
                if field not in ("description", "depends_on", "display")
            }
            draft_status = builder.builder_template_draft_status(
                st.session_state,
                f"metric:new:{metric_token}",
                f"builder_metric_template_baseline_{metric_token}",
                {"metric": metric_def, "name": metric_name},
                baseline_draft={"metric": pristine_def, "name": ""},
            )
        if not metric_ready:
            if not editing and not metric_label.strip():
                metric_invalid_reason = "Enter a Metric Display Name before applying."
            elif not metric_name.strip():
                metric_invalid_reason = "Enter a Metric ID before applying."
            else:
                metric_invalid_reason = (
                    "Metric ID must start with an ASCII letter and contain only ASCII "
                    "letters, numbers, and underscores."
                )
        else:
            metric_invalid_reason = None
        if _render_editor_primary_action(
            save_slot=save_slot,
            draft_slot=draft_slot,
            status=draft_status,
            valid=metric_ready,
            opened_hash=opened_hash,
            widget_prefixes=("builder_metric_",),
            preserve_widget_keys=_METRIC_DRAFT_PRESERVE_KEYS,
            help_text=(
                "Validate and apply this metric to the active workspace. Existing aggregate "
                "states can be used without running data."
            ),
            invalid_reason=metric_invalid_reason,
            hide_invalid_apply=True,
        ):
            try:
                with builder.validated_catalog_transaction(
                    workspace, source_columns_by_id=_observed_source_columns()
                ):
                    builder.require_metric_baseline(
                        workspace,
                        metric_name.strip(),
                        draft_status.baseline_hash if editing else None,
                    )
                    builder.write_metric_definition(workspace, metric_name.strip(), metric_def)
                apply_outcome = builder.builder_apply_outcome(metric_display_name)
                _store_builder_apply_outcome(apply_outcome, metric_id=metric_name.strip())
                _record_builder_applied(apply_outcome)
                raw_registry = st.session_state.get(builder.BUILDER_DRAFTS_KEY)
                registry = dict(raw_registry) if isinstance(raw_registry, dict) else {}
                registry.pop(draft_status.key, None)
                st.session_state[builder.BUILDER_DRAFTS_KEY] = registry
                _persist_builder_checkpoint()
                st.session_state["builder_apply_notice"] = (
                    f"Metric {metric_display_name!r} applied."
                )
                _queue_builder_post_apply_cleanup(
                    status=draft_status,
                    widget_prefixes=("builder_metric_",),
                    preserve_widget_keys=(
                        "builder_metric_mode",
                        "builder_metric_creation_method",
                        "builder_metric_pending_refresh",
                    ),
                )
                _queue_metric_refresh(
                    st.session_state,
                    metric_id=metric_name.strip(),
                    metric_def=metric_def,
                    message=(
                        f"Metric `{metric_name.strip()}` was written to "
                        "`catalog/metrics.yaml` and opened for editing."
                    ),
                    issues=[],
                )
                st.rerun(scope="app")
            except Exception as exc:  # pragma: no cover - Streamlit display path
                _record_builder_apply_failed(exc)
                logger.exception(
                    "Failed to write metric definition: metric=%s", metric_name.strip()
                )
                _render_apply_failure(exc)

    with right, st.container(border=True):
        _render_metric_review(metric_name or "metric_id", metric_def)


def _metric_definition_form(
    processor: model.Processor,
    metric_kind: str,
    *,
    seed: dict[str, Any] | None = None,
    key_suffix: str | None = None,
) -> dict[str, Any] | None:
    seed = seed or {}
    suffix = key_suffix or f"{processor.id}_{metric_kind}"
    extra = model.processor_settings(processor)
    lifecycle_keys = model.entity_lifecycle_keys(processor)
    ctx = forms.MetricFormContext(
        state_options=lambda types: builder.state_columns_by_type(processor, *sorted(types)),
        digest_pairs=builder.digest_state_pair_options(processor),
        funnel_stages=builder.funnel_count_states(processor),
        default_variant_column=str(extra.get("variant_column", "") or ""),
        default_entity_column=str(lifecycle_keys.get("customer_id", "") or ""),
        state_label=lambda state: _digest_state_label(processor, state),
        default_digest_pair=lambda final: builder.default_curve_digest_states(
            processor, final=final
        ),
    )
    fields = forms.metric_kind_fields(
        metric_kind,
        seed,
        ctx,
        key_prefix=f"builder_metric_{suffix}",
    )
    if fields is None:
        return None
    return {"processor": processor.id, "kind": metric_kind, **fields}


def _metric_display_controls(
    raw: Any,
    *,
    label: str,
    key_suffix: str,
) -> dict[str, Any]:
    seed = dict(raw) if isinstance(raw, Mapping) else {}
    # A keyed expander keeps its open state across fragment reruns, so typing
    # the unit/format fields no longer fights an auto-collapsing section.
    with st.expander(
        "Report presentation",
        expanded=False,
        key=f"builder_metric_display_expander_{key_suffix}",
    ):
        unit = st.text_input(
            "Unit",
            value=str(seed.get("unit", "") or ""),
            key=f"builder_metric_display_unit_{key_suffix}",
            placeholder="orders, EUR, seconds",
            help=config_help.field_help("metric.unit"),
        )
        formats = ["", "percent", "integer", "number", "currency"]
        value_format = st.selectbox(
            "Default value format",
            formats,
            index=builder.option_index(formats, seed.get("value_format")),
            format_func=lambda value: "Unspecified" if not value else value.title(),
            key=f"builder_metric_display_format_{key_suffix}",
            help=config_help.field_help("metric.value_format"),
        )
        directions = ["neutral", "higher_is_better", "lower_is_better"]
        direction = st.selectbox(
            "Direction",
            directions,
            index=builder.option_index(directions, seed.get("direction") or "neutral"),
            format_func=lambda value: value.replace("_", " ").title(),
            key=f"builder_metric_display_direction_{key_suffix}",
            help=config_help.field_help("metric.direction"),
        )
    display = {
        "label": label.strip(),
        "unit": unit.strip(),
        "value_format": value_format or None,
        "direction": direction,
    }
    return {
        key: value
        for key, value in display.items()
        if value not in (None, "") and (key != "direction" or value != "neutral")
    }


def _preserve_untouched_metric_definition(
    seed_metric_def: dict[str, Any],
    metric_def: dict[str, Any],
) -> dict[str, Any]:
    """Retain recipe provenance while only presentation or wording changes."""

    try:
        baseline = model.Metrics.model_validate(
            {"catalog_version": 2, "metrics": {"metric": seed_metric_def}}
        ).metrics["metric"]
        candidate = model.Metrics.model_validate(
            {"catalog_version": 2, "metrics": {"metric": metric_def}}
        ).metrics["metric"]
    except ValueError:
        return metric_def
    # The visual form omits the recipe binding. A wording change alone leaves
    # the configured calculation and its binding intact.
    comparable = candidate.model_copy(
        update={
            "description": baseline.description,
            "display": baseline.display,
            "recipe": candidate.recipe if "recipe" in metric_def else baseline.recipe,
        }
    )
    status = builder.builder_draft_status(
        "metric-editor:metric",
        baseline.model_dump(mode="json", by_alias=True, exclude_none=True),
        comparable.model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    if status.dirty:
        return metric_def
    edited = dict(seed_metric_def)
    for field in ("description", "display"):
        if getattr(baseline, field) == getattr(candidate, field):
            continue
        if field in metric_def:
            edited[field] = metric_def[field]
        else:
            edited.pop(field, None)
    return edited


def _processor_index_by_id(processors: list[model.Processor], processor_id: str) -> int:
    for index, processor in enumerate(processors):
        if processor.id == processor_id:
            return index
    return 0


def _tile_editor_token(
    dashboard_id: str | None,
    page_id: str | None,
    tile: dict[str, Any],
) -> str:
    tile_id = str(tile.get("id", "active") or "active")
    return f"{dashboard_id or 'new'}__{page_id or 'new'}__{tile_id}"


def _start_new_tile_editor(session_state: MutableMapping[str, Any] | SessionStateProxy) -> None:
    session_state.pop("builder_tile_duplicate_origin", None)
    counter = int(session_state.get("builder_tile_new_counter", 0)) + 1
    session_state["builder_tile_new_counter"] = counter
    session_state["builder_tile_seed"] = (None, None, {})
    session_state["builder_tile_editor_token"] = f"new_{counter}"


TileOption = tuple[str, str, str, dict[str, Any]]


def _report_library_options(
    catalog: model.Catalog,
    *,
    search: str,
    metric_filter: str,
    chart_filter: str,
) -> list[TileOption]:
    """Return configured tiles matching the compact library controls."""

    options: list[TileOption] = []
    normalized_search = search.strip().casefold()
    for dashboard in catalog.dashboards.dashboards:
        for page in dashboard.pages:
            for tile in page.tiles:
                if metric_filter not in ("All", tile.metric):
                    continue
                if chart_filter not in ("All", _library_chart_kind(tile.chart)):
                    continue
                searchable = " ".join(
                    (
                        dashboard.id,
                        dashboard.title,
                        page.id,
                        page.title,
                        tile.id,
                        tile.title,
                        tile.metric,
                        tile.chart,
                    )
                ).casefold()
                if normalized_search and normalized_search not in searchable:
                    continue
                options.append(
                    (
                        dashboard.id,
                        page.id,
                        tile.id,
                        tile.model_dump(
                            mode="json",
                            by_alias=True,
                            exclude_none=True,
                            exclude_unset=True,
                        ),
                    )
                )
    return options


def _library_chart_kind(chart_kind: Any) -> str:
    """Return the strict catalog-v2 chart kind."""

    return str(chart_kind or "")


def _tile_option_key(option: TileOption) -> str:
    return f"{option[0]}/{option[1]}/{option[2]}"


def _report_library_tile_label(option: TileOption) -> str:
    tile = option[3]
    title = str(tile.get("title") or option[2])
    return f"{title} · {humanize_identifier(option[1])}"


def _report_library_tile_labels(
    catalog: model.Catalog,
    tile_options: list[TileOption],
) -> dict[str, str]:
    """Label tile options, adding the dashboard when title/page pairs collide.

    The same page (and even identical tile ids) can exist on more than one
    dashboard; without the dashboard suffix such pills are indistinguishable.
    """

    base = {_tile_option_key(option): _report_library_tile_label(option) for option in tile_options}
    counts = Counter(base.values())
    if all(count == 1 for count in counts.values()):
        return base
    dashboard_titles = {
        dashboard.id: dashboard.title or humanize_identifier(dashboard.id)
        for dashboard in catalog.dashboards.dashboards
    }
    labels = {
        _tile_option_key(option): (
            base[_tile_option_key(option)]
            if counts[base[_tile_option_key(option)]] == 1
            else (
                f"{base[_tile_option_key(option)]} · "
                f"{dashboard_titles.get(option[0], humanize_identifier(option[0]))}"
            )
        )
        for option in tile_options
    }
    seen = Counter(labels.values())
    return {key: f"{label} ({key})" if seen[label] > 1 else label for key, label in labels.items()}


def _tile_delete_button_label(option: TileOption | None) -> str:
    """Name the exact configured tile targeted by the library delete action."""

    if option is None:
        return "Delete tile"
    title = str(option[3].get("title") or option[2])
    return f"Delete {title!r}"


def _report_library_chart_label(chart_type: str) -> str:
    return builder.chart_kind_label(chart_type)


def _select_report_library_tile(widget_key: str) -> None:
    selected = st.session_state.get(widget_key)
    if selected:
        st.session_state["builder_tile_selection_override"] = selected


def _render_report_library_browser(
    catalog: model.Catalog,
    metric_names: list[str],
) -> tuple[list[TileOption], str]:
    """Render a purpose-led visual tile picker and return its visible selection."""

    st.write("### Report library")
    selectable_chart_types = sorted(
        REPORT_LIBRARY_GROUP_BY_CHART,
        key=lambda chart_type: _report_library_chart_label(chart_type).casefold(),
    )
    active_theme_base = str(dashboard_theme().get("base", "light"))
    if not any(page.tiles for board in catalog.dashboards.dashboards for page in board.pages):
        filtered_options = []
        search = ""
        metric_filter = metric_names[0] if len(metric_names) == 1 else "All"
        chart_filter = "All"
        theme_base = active_theme_base
        st.caption("Choose a chart for the first report.")
    else:
        filter_columns = st.columns([2, 1, 1, 1], vertical_alignment="bottom")
        with filter_columns[0]:
            search = st.text_input(
                "Search",
                key="builder_tile_search",
                placeholder="Title, dashboard, page, metric, or chart type",
                help=config_help.field_help("report.library_search"),
            )
        with filter_columns[1]:
            option_labels = _metric_option_labels(catalog)
            metric_filter = st.selectbox(
                "Filter by metric",
                ["All", *metric_names],
                format_func=lambda name: name if name == "All" else option_labels[name],
                key="builder_metric_filter",
                help=config_help.field_help("report.metric_filter"),
            )
        with filter_columns[2]:
            chart_filter = st.selectbox(
                "Chart type",
                ["All", *selectable_chart_types],
                key="builder_chart_filter",
                format_func=builder.chart_kind_selector_label,
                help=config_help.field_help("report.chart_filter"),
            )
        with filter_columns[3]:
            theme_base = st.selectbox(
                "Preview theme",
                ["dark", "light"],
                index=builder.option_index(["dark", "light"], active_theme_base),
                key="builder_chart_preview_theme",
                format_func=str.title,
                help=config_help.field_help("report.preview_theme"),
            )
        if chart_filter != "All":
            st.caption(
                f"{builder.chart_kind_purpose(chart_filter)} Technical chart kind: `{chart_filter}`."
            )

        filtered_options = _report_library_options(
            catalog,
            search=search,
            metric_filter=metric_filter,
            chart_filter=chart_filter,
        )
        if not filtered_options:
            st.caption(
                "No existing report tiles match these filters. Every chart type below "
                "can start a new report."
            )

    available_groups = list(REPORT_LIBRARY_GROUPS)
    selected_before_grouping = _selected_tile(
        filtered_options,
        st.session_state.get("builder_selected_tile_key"),
    )
    selected_group = (
        REPORT_LIBRARY_GROUP_BY_CHART.get(
            _library_chart_kind(selected_before_grouping[3].get("chart"))
        )
        if selected_before_grouping is not None
        else None
    )
    purpose_key = "builder_report_library_purpose"
    if st.session_state.get(purpose_key) not in available_groups:
        st.session_state[purpose_key] = (
            selected_group if selected_group in available_groups else available_groups[0]
        )
    purpose = st.segmented_control(
        "Purpose",
        available_groups,
        key=purpose_key,
        required=True,
        width="stretch",
        format_func=lambda group_id: (
            f"{REPORT_LIBRARY_GROUPS[group_id].icon} {REPORT_LIBRARY_GROUPS[group_id].label}"
        ),
        help=config_help.field_help("report.library_purpose"),
    )
    purpose = str(purpose or available_groups[0])
    group = REPORT_LIBRARY_GROUPS[purpose]
    st.caption(group.description)

    visible_options = [
        option
        for option in filtered_options
        if _library_chart_kind(option[3].get("chart")) in group.chart_types
    ]
    visible_keys = [_tile_option_key(option) for option in visible_options]
    selected_tile_key = str(st.session_state.get("builder_selected_tile_key", ""))
    if selected_tile_key != NEW_TILE_KEY and selected_tile_key not in visible_keys:
        selected_tile_key = visible_keys[0] if visible_keys else NEW_TILE_KEY
        st.session_state["builder_selected_tile_key"] = selected_tile_key

    visible_chart_types = [
        chart_type for chart_type in group.chart_types if chart_filter in ("All", chart_type)
    ]
    if search.strip():
        # A search targets existing tiles, so chart types without matches
        # stay hidden instead of rendering empty create affordances.
        visible_chart_types = [
            chart_type
            for chart_type in visible_chart_types
            if any(
                _library_chart_kind(option[3].get("chart")) == chart_type
                for option in visible_options
            )
        ]
    for chart_type in visible_chart_types:
        chart_options = [
            option
            for option in visible_options
            if _library_chart_kind(option[3].get("chart")) == chart_type
        ]
        _render_report_library_chart_group(
            catalog,
            chart_type,
            chart_options,
            selected_tile_key=selected_tile_key,
            theme_base=theme_base,
            metric_filter=metric_filter,
        )
    return visible_options, selected_tile_key


def _create_report_from_library(chart_type: str, metric_filter: str) -> None:
    """Open a new tile draft pre-seeded with the chosen chart kind."""

    _start_new_tile_editor(st.session_state)
    seed: dict[str, Any] = {"chart": chart_type}
    if metric_filter and metric_filter != "All":
        seed["metric"] = metric_filter
    st.session_state["builder_tile_seed"] = (None, None, seed)
    st.session_state["builder_tile_selection_override"] = NEW_TILE_KEY


def _library_draft_chart() -> str:
    """Return the chart kind seeded into the current new-tile draft, if any."""

    seed = st.session_state.get("builder_tile_seed")
    if isinstance(seed, tuple) and len(seed) == 3 and isinstance(seed[2], dict):
        return str(seed[2].get("chart", "") or "")
    return ""


def _render_report_library_chart_group(
    catalog: model.Catalog,
    chart_type: str,
    tile_options: list[TileOption],
    *,
    selected_tile_key: str,
    theme_base: str,
    metric_filter: str = "All",
) -> None:
    """Render one compact chart-type preview with selectable report tiles.

    Chart kinds without configured reports render a create affordance
    instead of vanishing, so the library doubles as the chart gallery.
    """

    with st.container(border=True):
        preview_column, report_column = st.columns([1, 4], vertical_alignment="top")
        with preview_column:
            st.plotly_chart(
                _chart_library_preview(chart_type, theme_base=theme_base),
                width="stretch",
                height=140,
                theme=None,
                key=f"builder_report_library_preview_{chart_type}",
                config={"displayModeBar": False, "staticPlot": True, "responsive": True},
            )
        with report_column:
            with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                st.markdown(f"**{_report_library_chart_label(chart_type)}**")
                st.badge(
                    f"{len(tile_options)} report{'s' if len(tile_options) != 1 else ''}"
                    if tile_options
                    else "No reports yet",
                    color="gray",
                )
                if chart_type == "model":
                    st.badge(
                        "customer lifecycle",
                        color="gray",
                        help="Requires entity-lifecycle aggregates. Technical chart kind: model.",
                    )
                else:
                    st.badge(
                        chart_type,
                        color="gray",
                        help="Technical chart kind",
                    )
            st.caption(
                REPORT_LIBRARY_CHART_DESCRIPTIONS.get(
                    chart_type,
                    "Use this chart type to present the selected metric.",
                )
            )
            if not tile_options:
                drafting = (
                    selected_tile_key == NEW_TILE_KEY and _library_draft_chart() == chart_type
                )
                if drafting:
                    st.caption(
                        ":material/edit_document: A new draft with this chart is open "
                        "in the **Tile Editor** below — choose a metric there."
                    )
                st.button(
                    (
                        "Restart draft"
                        if drafting
                        else f"Create {_report_library_chart_label(chart_type)} report"
                    ),
                    icon=":material/add_2:",
                    key=f"builder_report_library_create_{chart_type}",
                    help=(
                        "Open a new tile draft with this chart kind preselected. "
                        "Chart availability still depends on the chosen metric."
                    ),
                    on_click=_create_report_from_library,
                    args=(chart_type, metric_filter),
                )
                return
            tile_keys = [_tile_option_key(option) for option in tile_options]
            tile_labels = _report_library_tile_labels(catalog, tile_options)
            default = selected_tile_key if selected_tile_key in tile_keys else None
            # The widget key includes the current selection so a selection
            # change remounts the widget in the right state. Deleting the
            # session value of a live widget instead desyncs the frontend,
            # whose stale echo then fires on_change on the next unrelated
            # interaction and silently replaces an open new-tile draft.
            selection_token = builder.widget_key_fragment(default or "none", fallback="none")
            if len(tile_keys) > REPORT_LIBRARY_PILLS_MAX:
                widget_key = f"builder_report_library_select_{chart_type}_{selection_token}"
                st.selectbox(
                    f"Open {_report_library_chart_label(chart_type)} report",
                    tile_keys,
                    index=None if default is None else tile_keys.index(default),
                    key=widget_key,
                    format_func=lambda tile_key: tile_labels[tile_key],
                    placeholder=f"Choose from {len(tile_keys)} reports",
                    help="Choose a configured report tile to open in the editor below.",
                    on_change=_select_report_library_tile,
                    args=(widget_key,),
                )
            else:
                widget_key = f"builder_report_library_pills_{chart_type}_{selection_token}"
                st.pills(
                    f"Open {_report_library_chart_label(chart_type)} report",
                    tile_keys,
                    key=widget_key,
                    default=default,
                    format_func=lambda tile_key: tile_labels[tile_key],
                    label_visibility="collapsed",
                    width="stretch",
                    on_change=_select_report_library_tile,
                    args=(widget_key,),
                )


def _chart_library_preview(  # noqa: PLR0912, PLR0915
    chart_type: str, *, theme_base: str = "light"
) -> go.Figure:
    """Return a small representative Plotly figure for one chart kind."""

    colors = chart_palette(theme_base)
    preview_tokens = chart_preview_tokens(theme_base)
    ink = preview_tokens["ink"]
    soft = preview_tokens["soft"]
    background = preview_tokens["background"]
    transparent = "rgba(0,0,0,0)"
    x = [0, 1, 2, 3, 4]
    y = [1.0, 2.8, 2.1, 4.2, 3.6]
    figure = go.Figure()

    if chart_type == "kpi_card":
        figure.add_trace(
            go.Indicator(
                mode="number+delta",
                value=72,
                number={"suffix": "%", "font": {"size": 28}},
                delta={"reference": 64, "position": "bottom"},
            )
        )
    elif chart_type == "gauge":
        figure.add_trace(
            go.Indicator(
                mode="gauge+number",
                value=72,
                number={"font": {"size": 22}},
                gauge={
                    "axis": {"range": [0, 100], "visible": False},
                    "bar": {"color": colors[0]},
                    "bgcolor": soft,
                },
            )
        )
    elif chart_type == "table":
        figure.add_trace(
            go.Table(
                header={"values": ["Rank", "Value"], "fill_color": soft},
                cells={"values": [[1, 2, 3], [42, 31, 19]], "fill_color": transparent},
            )
        )
    elif chart_type == "stacked_area":
        figure.add_trace(go.Scatter(x=x, y=y, stackgroup="one", line={"color": colors[0]}))
        figure.add_trace(
            go.Scatter(
                x=x,
                y=[1.8, 1.2, 2.0, 1.4, 2.1],
                stackgroup="one",
                line={"color": colors[1]},
            )
        )
    elif chart_type == "combo":
        figure.add_trace(go.Bar(x=x, y=[2, 4, 3, 5, 4], marker_color=colors[0]))
        figure.add_trace(
            go.Scatter(
                x=x,
                y=[35, 48, 43, 62, 58],
                mode="lines+markers",
                line={"color": colors[1], "width": 3},
                yaxis="y2",
            )
        )
        figure.update_layout(yaxis2={"overlaying": "y", "side": "right", "visible": False})
    elif chart_type in {"heatmap", "corr", "rfm_density"}:
        figure.add_trace(
            go.Heatmap(
                z=[[1, 2, 4, 3], [2, 5, 3, 1], [4, 3, 2, 5]],
                colorscale=[[0, soft], [1, colors[0]]],
                showscale=False,
            )
        )
    elif chart_type in {"bar", "experiment_z_score"}:
        figure.add_trace(go.Bar(x=["A", "B", "C", "D"], y=[4, 7, 5, 8], marker_color=colors[0]))
    elif chart_type == "waterfall":
        figure.add_trace(
            go.Waterfall(
                x=["Start", "+", "-", "End"],
                y=[5, 3, -2, 0],
                measure=["absolute", "relative", "relative", "total"],
                increasing={"marker": {"color": colors[2]}},
                decreasing={"marker": {"color": colors[1]}},
            )
        )
    elif chart_type == "pareto":
        figure.add_trace(go.Bar(x=["A", "B", "C", "D"], y=[8, 5, 3, 2], marker_color=colors[0]))
        figure.add_trace(
            go.Scatter(
                x=["A", "B", "C", "D"],
                y=[0.44, 0.72, 0.89, 1.0],
                mode="lines+markers",
                line={"color": colors[1], "width": 3},
                yaxis="y2",
            )
        )
        figure.update_layout(yaxis2={"overlaying": "y", "side": "right", "visible": False})
    elif chart_type in {"interval", "experiment_odds_ratio"}:
        figure.add_trace(
            go.Scatter(
                x=[1.2, 2.1, 2.8, 3.7],
                y=["A", "B", "C", "D"],
                mode="markers",
                marker={"color": colors[0], "size": 9},
                error_x={"type": "data", "array": [0.3, 0.5, 0.4, 0.6]},
            )
        )
    elif chart_type == "bar_polar":
        figure.add_trace(
            go.Barpolar(theta=[0, 72, 144, 216, 288], r=[4, 7, 5, 8, 6], marker_color=colors[0])
        )
    elif chart_type == "scatter":
        figure.add_trace(
            go.Scatter(
                x=[1, 2, 2.6, 3.5, 4.2, 4.8],
                y=[1.2, 2.8, 2.1, 4.0, 3.5, 5.0],
                mode="markers",
                marker={"size": [7, 11, 8, 14, 10, 13], "color": colors[0]},
            )
        )
    elif chart_type == "model":
        figure.add_trace(
            go.Scatter(
                x=[1, 2, 3, 4, 5],
                y=[1.4, 2.2, 3.1, 4.5, 5.2],
                mode="markers",
                marker={
                    "size": [8, 10, 9, 12, 11],
                    "color": [colors[0], colors[1], colors[2], colors[0], colors[1]],
                },
            )
        )
    elif chart_type == "boxplot":
        figure.add_trace(
            go.Box(y=[1.0, 1.5, 1.8, 2.1, 2.3, 3.8], marker_color=colors[0], boxpoints="outliers")
        )
    elif chart_type == "histogram":
        figure.add_trace(
            go.Histogram(x=[1, 1, 2, 2, 2, 3, 3, 4, 5], marker_color=colors[0], nbinsx=5)
        )
    elif chart_type in {"treemap", "clv_treemap"}:
        figure.add_trace(
            go.Treemap(
                labels=["All", "A", "B", "C"],
                parents=["", "All", "All", "All"],
                values=[10, 5, 3, 2],
                marker={"colors": [soft, colors[0], colors[1], colors[2]]},
            )
        )
    elif chart_type == "donut":
        figure.add_trace(
            go.Pie(values=[52, 29, 19], labels=["A", "B", "C"], hole=0.55, marker_colors=colors[:3])
        )
    elif chart_type == "geo_map":
        figure.add_trace(
            go.Scattergeo(
                lon=[-100, 10, 138],
                lat=[38, 51, 36],
                mode="markers",
                marker={"size": [13, 9, 11], "color": colors[:3]},
            )
        )
        figure.update_geos(
            showcoastlines=False,
            showframe=False,
            showland=True,
            landcolor=soft,
            bgcolor=transparent,
            projection_type="natural earth",
        )
    elif chart_type == "sankey":
        figure.add_trace(
            go.Sankey(
                node={
                    "label": ["Email", "Search", "Known", "Anonymous", "Web", "Mobile"],
                    "color": [*colors[:2], *colors[:2], *colors[:2]],
                    "pad": 8,
                },
                link={
                    "source": [0, 0, 1, 1, 2, 2, 3, 3],
                    "target": [2, 3, 2, 3, 4, 5, 4, 5],
                    "value": [5, 2, 3, 4, 4, 4, 2, 3],
                },
            )
        )
    elif chart_type == "funnel":
        figure.add_trace(
            go.Funnel(y=["Visit", "Engage", "Convert"], x=[100, 62, 27], marker_color=colors[:3])
        )
    elif chart_type == "exposure":
        figure.add_trace(
            go.Bar(x=["1", "2", "3", "4+"], y=[100, 72, 43, 21], marker_color=colors[0])
        )
    else:
        figure.add_trace(
            go.Scatter(
                x=x,
                y=y,
                mode="lines+markers",
                line={"color": colors[0], "width": 3, "shape": "spline"},
                marker={"size": 6},
            )
        )
        if chart_type in {
            "calibration_curve",
            "roc_curve",
            "precision_recall_curve",
            "gain_curve",
            "lift_curve",
        }:
            figure.add_trace(
                go.Scatter(
                    x=[0, 4],
                    y=[0, 4],
                    mode="lines",
                    line={"color": colors[1], "dash": "dot", "width": 1},
                )
            )

    figure.update_layout(
        height=132,
        margin={"l": 5, "r": 5, "t": 5, "b": 5},
        showlegend=False,
        hovermode=False,
        paper_bgcolor=background,
        plot_bgcolor=background,
        font={"color": ink, "size": 10},
    )
    figure.update_xaxes(visible=False, fixedrange=True)
    figure.update_yaxes(visible=False, fixedrange=True)
    return figure


_REPORT_WIDGET_PREFIXES = (
    "builder_tile_",
    "builder_dashboard_",
    "builder_page_",
    "builder_report_",
    "builder_raw_tile_",
)


def _clear_report_editor_state() -> None:
    for key in list(st.session_state):
        if str(key).startswith(_REPORT_WIDGET_PREFIXES) or key == "builder_saved_report_keys":
            st.session_state.pop(key, None)


def _open_saved_report(key: str) -> None:
    st.session_state["builder_saved_report_keys"] = [key]


def _saved_report_proposal(
    key: str,
    payload: Mapping[str, Any],
    checkpoint_revision: str | None,
) -> dict[str, Any]:
    """Recover the authored proposal without replaying checkpoint widget values."""
    report = dict(payload)
    source = key.removeprefix("report:")
    if "operation" in report:
        if not source.startswith("new:") and (
            report["operation"] not in {"Edit", "Move"}
            or "/".join(report.get("origin") or []) != source
        ):
            raise ValueError(f"Draft origin disagrees with its original tile {source}.")
        if source.startswith("new:") and report["operation"] not in {"New", "Duplicate"}:
            raise ValueError("This new-tile draft names an incompatible operation.")
        return report
    # Older drafts identified the source in the registry key and saved only the destination.
    origin = None if source.startswith("new:") else source.split("/")
    if origin is not None and len(origin) != 3:
        raise ValueError(f"Cannot identify the original tile {source}.")
    destination_page = [report["dashboard_id"], report["page"]["id"]]
    operation = "New" if origin is None else "Edit" if origin[:2] == destination_page else "Move"
    report.update(operation=operation, origin=origin, base_revision=checkpoint_revision)
    return report


def _review_saved_report(
    workspace: Path,
    catalog: model.Catalog,
    save_slot: Any,
    draft_slot: Any,
) -> bool:
    pending = st.session_state.get("builder_saved_report_keys", [])
    registry = st.session_state.get(builder.BUILDER_DRAFTS_KEY, {})
    keys = [key for key in pending if key in registry]
    if not keys:
        st.session_state.pop("builder_saved_report_keys", None)
        return False
    st.session_state["builder_saved_report_keys"] = keys
    key = st.selectbox("Saved report draft", keys)
    entry = registry[key]
    draft_slot.button(
        "Discard draft",
        key=f"builder_discard_saved_{key}",
        on_click=_discard_registered_builder_draft,
        args=(key, _REPORT_WIDGET_PREFIXES),
    )
    try:
        proposal = _saved_report_proposal(
            key,
            entry["draft_payload"],
            st.session_state.get(BUILDER_CHECKPOINT_BASE_HASH_KEY),
        )
        destination = "/".join(
            (proposal["dashboard_id"], proposal["page"]["id"], proposal["tile"]["id"])
        )
        source = "/".join(proposal.get("origin") or [])
    except (TypeError, KeyError, ValueError) as exc:
        st.error(f"Cannot resolve the report draft. {exc}")
        return True
    st.caption(f"Destination · {destination}")
    if source:
        st.caption(f"Original tile · {source}")
    if proposal["operation"] == "Move" and "operation" not in entry["draft_payload"]:
        st.warning("The saved destination differs from the original tile.")
        if not st.checkbox("Review as move", key=f"builder_report_review_move_{key}"):
            return True
    if st.toggle("Edit recovered proposal", key=f"builder_report_edit_saved_{key}"):
        # Keep the source, operation, and reviewed revision outside the editable YAML.
        fields = ("dashboard_id", "dashboard_title", "dashboard_layout", "page", "tile")
        raw = st.text_area(
            "Recovered report YAML",
            value=yaml.safe_dump({field: proposal[field] for field in fields}, sort_keys=False),
            key=f"builder_report_saved_yaml_{key}",
            height=320,
        )
        try:
            edited = yaml.safe_load(raw)
            if not isinstance(edited, dict) or set(edited) != set(fields):
                raise ValueError(f"Keep the report fields {', '.join(fields)}.")
            proposal.update(edited)
            destination = "/".join(
                (proposal["dashboard_id"], proposal["page"]["id"], proposal["tile"]["id"])
            )
        except (yaml.YAMLError, ValueError, TypeError, KeyError) as exc:
            st.error(str(exc))
            return True
        if edited != {field: entry["draft_payload"][field] for field in fields}:
            status = builder.builder_draft_status(key, {}, proposal)
            registry[key] = {
                **entry,
                "draft_payload": status.draft_payload,
                "draft_hash": status.draft_hash,
                "revision": status.revision,
            }
            st.session_state[builder.BUILDER_DRAFTS_KEY] = registry
            _persist_builder_checkpoint()
            entry = registry[key]
    change = _review_report_change(workspace, catalog, proposal, show_diff=True)
    if change is not None and save_slot.button(
        "Apply to workspace", type="primary", key=f"builder_apply_saved_{key}_{entry['revision']}"
    ):
        try:
            builder.apply_report_change(workspace, change)
        except (OSError, ValueError) as exc:
            st.error(str(exc))
            return True
        status = builder.builder_draft_status(key, {}, proposal)
        _complete_builder_apply(
            status=status,
            scope="report",
            label=proposal["tile"]["title"],
            message="Reviewed report draft applied.",
            widget_prefixes=_REPORT_WIDGET_PREFIXES,
            state_updates={"builder_tile_selection_override": destination},
        )
    return True


def _review_report_change(
    workspace: Path, catalog: model.Catalog, report: Mapping[str, Any], *, show_diff: bool
) -> builder.ReviewedReportChange | None:
    try:
        change = builder.prepare_report_change(
            catalog,
            report,
            workspace=workspace,
            source_columns_by_id=_observed_source_columns(),
            include_diff=show_diff,
        )
    except (ValueError, KeyError, TypeError, OSError, yaml.YAMLError) as exc:
        st.error(str(exc))
        return None
    for warning in change.warnings:
        st.warning(warning)
    if show_diff:
        st.write(change.description)
        with st.expander("Review changes to dashboards.yaml", expanded=True):
            st.code(change.diff, language="diff")
    return change


@st.fragment()
def _tile_builder(  # noqa: PLR0912, PLR0915
    workspace: Path,
    catalog: model.Catalog,
    save_slot: Any,
    draft_slot: Any,
) -> None:
    _claim_fragment_action_slots(save_slot, draft_slot)
    if _review_saved_report(workspace, catalog, save_slot, draft_slot):
        return
    metric_names = sorted(catalog.metrics.metrics)
    if not metric_names:
        st.info("No metrics configured.")
        save_slot.empty()
        return

    selected_tile_override = st.session_state.pop("builder_tile_selection_override", None)
    if selected_tile_override is not None:
        st.session_state["builder_selected_tile_key"] = selected_tile_override

    with st.container(border=True):
        tile_options, selected_tile_key = _render_report_library_browser(catalog, metric_names)
        st.session_state["builder_selected_tile_key"] = selected_tile_key
        if selected_tile_key != st.session_state.get("builder_tile_last_selected_key"):
            st.session_state["builder_tile_last_selected_key"] = selected_tile_key
            if selected_tile_key == NEW_TILE_KEY:
                if "builder_tile_seed" not in st.session_state:
                    _start_new_tile_editor(st.session_state)
            else:
                st.session_state.pop("builder_tile_seed", None)
                st.session_state.pop("builder_tile_editor_token", None)
        selected_seed = _selected_tile(tile_options, selected_tile_key)
        delete_label = _tile_delete_button_label(selected_seed)
        with st.container(horizontal=True, horizontal_alignment="distribute"):
            new_tile = st.button("New", icon=":material/add_2:", key="builder_new_tile")
            duplicate_tile = st.button(
                "Duplicate",
                icon=":material/content_copy:",
                key="builder_duplicate_tile",
                disabled=selected_seed is None,
            )
            delete_tile = st.button(
                delete_label,
                icon=":material/delete:",
                key="builder_delete_tile",
                disabled=selected_seed is None,
                help=(
                    f"Stage deletion of {_tile_option_key(selected_seed)!r}."
                    if selected_seed is not None
                    else "Select a configured tile to delete."
                ),
            )
        if new_tile:
            _start_new_tile_editor(st.session_state)
            st.session_state["builder_tile_selection_override"] = NEW_TILE_KEY
            st.rerun()
        if duplicate_tile and selected_seed is not None:
            _start_new_tile_editor(st.session_state)
            seed = dict(selected_seed[3])
            seed.pop("id", None)
            seed["title"] = f"{seed.get('title', 'Tile')} Copy"
            st.session_state["builder_tile_seed"] = (selected_seed[0], selected_seed[1], seed)
            st.session_state["builder_tile_duplicate_origin"] = list(selected_seed[:3])
            st.session_state["builder_tile_selection_override"] = NEW_TILE_KEY
            st.rerun()
        if delete_tile and selected_seed is not None:
            st.session_state["builder_tile_delete_revision"] = config_canonical.catalog_config_hash(
                catalog
            )
            st.session_state[BUILDER_PENDING_TILE_DELETE_KEY] = {
                "dashboard_id": selected_seed[0],
                "page_id": selected_seed[1],
                "tile_id": selected_seed[2],
                "title": str(selected_seed[3].get("title", selected_seed[2])),
            }
            st.rerun()

        pending_delete = st.session_state.get(BUILDER_PENDING_TILE_DELETE_KEY)
        if (
            isinstance(pending_delete, Mapping)
            and selected_seed is not None
            and (
                pending_delete.get("dashboard_id"),
                pending_delete.get("page_id"),
                pending_delete.get("tile_id"),
            )
            == selected_seed[:3]
        ):
            tile_label = str(pending_delete.get("title", selected_seed[2]))
            tile_path = _tile_option_key(selected_seed)
            st.warning(
                f"Tile {tile_label!r} at {tile_path!r} is staged for deletion. "
                "Apply to workspace to remove it, or discard this draft to keep it."
            )
            deletion_status = builder.builder_draft_status(
                f"report-delete:{selected_seed[0]}/{selected_seed[1]}/{selected_seed[2]}",
                {"deleted": False, "tile": selected_seed[3]},
                {"deleted": True, "tile_id": selected_seed[2]},
            )
            if _render_editor_primary_action(
                save_slot=save_slot,
                draft_slot=draft_slot,
                status=deletion_status,
                valid=st.session_state.get("builder_tile_delete_revision")
                == config_canonical.catalog_config_hash(catalog),
                invalid_reason="The catalog changed. Discard this deletion and review it again.",
                widget_prefixes=(BUILDER_PENDING_TILE_DELETE_KEY,),
                help_text=f"Validate and remove tile {tile_label!r} from the active workspace.",
            ):
                try:
                    with builder.validated_catalog_transaction(
                        workspace, source_columns_by_id=_observed_source_columns()
                    ):
                        builder.require_catalog_revision(
                            workspace, st.session_state.get("builder_tile_delete_revision")
                        )
                        deleted = builder.delete_tile_definition(
                            workspace,
                            dashboard_id=selected_seed[0],
                            page_id=selected_seed[1],
                            tile_id=selected_seed[2],
                        )
                    if not deleted:
                        st.warning("Tile was not found; the workspace was not changed.")
                        return
                    st.session_state.pop(BUILDER_PENDING_TILE_DELETE_KEY, None)
                    _complete_builder_apply(
                        status=deletion_status,
                        scope="report",
                        label=tile_label,
                        message="Tile removed from the workspace.",
                        widget_prefixes=(BUILDER_PENDING_TILE_DELETE_KEY,),
                    )
                except Exception as exc:  # pragma: no cover - Streamlit display path
                    _record_builder_apply_failed(exc)
                    logger.exception(
                        "Failed to delete tile definition: dashboard=%s page=%s tile=%s",
                        selected_seed[0],
                        selected_seed[1],
                        selected_seed[2],
                    )
                    st.error(str(exc))
            return

    with st.container(border=True):
        st.write("### Tile Editor")
        seed_context = (
            st.session_state.get("builder_tile_seed") if selected_tile_key == NEW_TILE_KEY else None
        )
        if seed_context:
            seed_dashboard, seed_page, seed_tile = seed_context
        elif selected_seed is not None:
            seed_dashboard, seed_page, seed_tile = (
                selected_seed[0],
                selected_seed[1],
                selected_seed[3],
            )
        else:
            seed_dashboard, seed_page, seed_tile = None, None, {}
        editor_token = st.session_state.get(
            "builder_tile_editor_token",
            _tile_editor_token(seed_dashboard, seed_page, seed_tile),
        )
        is_new_tile = selected_tile_key == NEW_TILE_KEY
        origin = (
            st.session_state.get("builder_tile_duplicate_origin")
            if is_new_tile
            else list(selected_seed[:3])
            if selected_seed
            else None
        )
        if is_new_tile:
            operation = "Duplicate" if origin else "New"
            st.caption(f"Duplicate {'/'.join(origin)}" if origin else NEW_TILE_LABEL)
        else:
            operation = st.radio(
                "Tile operation",
                ["Edit", "Move"],
                horizontal=True,
                key=f"builder_tile_operation_{editor_token}",
            )
        revision = st.session_state.setdefault(
            f"builder_tile_base_revision_{editor_token}",
            config_canonical.catalog_config_hash(catalog),
        )
        editing_mode_kwargs: dict[str, Any] = {
            # Token-independent key: switching to a new draft keeps the chosen
            # editing mode instead of silently flipping back to Visual.
            "key": "builder_tile_editing_mode",
            "help": config_help.field_help("report.editing_mode"),
        }
        if "builder_tile_editing_mode" not in st.session_state:
            editing_mode_kwargs["default"] = "Visual"
        mode = st.segmented_control(
            "Editing Mode",
            ["Visual", "Raw YAML"],
            **editing_mode_kwargs,
        )
        visual_seed_tile = seed_tile
        seed_metric = (
            visual_seed_tile.get("metric")
            if visual_seed_tile.get("metric") in metric_names
            else None
        )
        first_tile = not any(
            page.tiles for board in catalog.dashboards.dashboards for page in board.pages
        )
        if seed_metric is None and (not is_new_tile or (first_tile and len(metric_names) == 1)):
            seed_metric = metric_names[0]
        metric_name = st.selectbox(
            "Metric",
            metric_names,
            index=metric_names.index(seed_metric) if seed_metric is not None else None,
            placeholder="Select metric",
            format_func=_metric_option_labels(catalog).__getitem__,
            key=f"builder_tile_metric_{editor_token}",
            help=config_help.field_help("report.metric"),
        )
        chart_choices = (
            builder.chart_choices_for_metric(catalog, metric_name) if metric_name else []
        )
        seed_chart_value = str(visual_seed_tile.get("chart", "") or "")
        if (
            not is_new_tile
            and seed_chart_value
            and chart_choices
            and seed_chart_value not in chart_choices
            and seed_chart_value in builder.CHART_DISPLAY_LABELS
        ):
            chart_choices = [*chart_choices, seed_chart_value]
        seed_chart = (
            visual_seed_tile.get("chart")
            if visual_seed_tile.get("chart") in chart_choices
            else None
        )
        if seed_chart is None and chart_choices and not is_new_tile:
            seed_chart = chart_choices[0]
        if first_tile and not seed_chart and metric_name:
            recommended = recipe_library.recommended_chart(catalog.metrics.metrics[metric_name])
            if recommended in chart_choices:
                seed_chart = recommended
            elif "kpi_card" in chart_choices:
                seed_chart = "kpi_card"
        chart_state_key = f"builder_tile_chart_{editor_token}"
        if (
            seed_chart is not None
            and chart_state_key in st.session_state
            and st.session_state[chart_state_key] is None
        ):
            # The chart widget already rendered once (before a metric was
            # chosen), so ``index`` no longer applies; honor the seeded chart
            # as long as the user has not picked one explicitly.
            st.session_state[chart_state_key] = seed_chart
        chart_selectbox_kwargs: dict[str, Any] = {}
        if chart_state_key not in st.session_state:
            chart_selectbox_kwargs["index"] = (
                chart_choices.index(seed_chart) if seed_chart is not None else None
            )
        chart_kind = st.selectbox(
            "Chart",
            chart_choices,
            placeholder="Select chart" if metric_name else "Select metric first",
            disabled=not metric_name,
            key=chart_state_key,
            format_func=builder.chart_kind_selector_label,
            help=config_help.field_help("report.chart"),
            **chart_selectbox_kwargs,
        )
        if metric_name and chart_kind:
            st.caption(
                f"{builder.chart_kind_purpose(chart_kind)} Technical chart kind: `{chart_kind}`."
            )
            components.key_value_strip(
                [
                    {"label": key, "value": value}
                    for key, value in builder.chart_recipe_summary(
                        catalog, metric_name, chart_kind
                    ).items()
                ]
            )
        selection_matches_seed = bool(
            (not is_new_tile or operation == "Duplicate")
            and metric_name == visual_seed_tile.get("metric")
            and chart_kind == visual_seed_tile.get("chart")
        )
        if selection_matches_seed:
            defaults = dict(visual_seed_tile)
        else:
            defaults = (
                builder.default_tile_fields(catalog, metric_name, chart_kind)
                if metric_name and chart_kind
                else {}
            )
            defaults.update(
                {
                    key: value
                    for key, value in visual_seed_tile.items()
                    if key in builder.CHART_SETTING_FIELDS
                }
            )
        field_options = (
            ["", *builder.chart_field_options(catalog, metric_name)] if metric_name else [""]
        )

        dashboards_by_id = {dashboard.id: dashboard for dashboard in catalog.dashboards.dashboards}
        dashboard_choices = (
            [seed_dashboard] if operation == "Edit" else [*dashboards_by_id, NEW_DASHBOARD_KEY]
        )
        first_dashboard = (
            seed_dashboard
            if seed_dashboard in dashboards_by_id
            else next(iter(dashboards_by_id), NEW_DASHBOARD_KEY)
        )
        dashboard_choice = st.selectbox(
            "Dashboard",
            dashboard_choices,
            index=builder.option_index(dashboard_choices, first_dashboard),
            format_func=lambda value: _dashboard_choice_label(value, dashboards_by_id),
            disabled=operation == "Edit",
            key=f"builder_dashboard_choice_{editor_token}_{operation}",
            help=config_help.field_help("report.dashboard"),
        )
        if dashboard_choice == NEW_DASHBOARD_KEY:
            dashboard_title = st.text_input(
                "Dashboard Name",
                value=builder.title_from_identifier(seed_dashboard)
                if seed_dashboard
                else ("My report" if first_tile else ""),
                key=f"builder_dashboard_name_{editor_token}",
                help=config_help.field_help("report.dashboard_id"),
            )
            dashboard_id = builder.stable_catalog_id(
                dashboard_title,
                fallback="dashboard",
                existing_ids=dashboards_by_id,
            )
            existing_dashboard = None
        else:
            existing_dashboard = dashboards_by_id[str(dashboard_choice)]
            dashboard_id = existing_dashboard.id
            dashboard_title = st.text_input(
                "Dashboard Name",
                value=existing_dashboard.title,
                key=(
                    f"builder_dashboard_name_{editor_token}_"
                    f"{builder.widget_key_fragment(existing_dashboard.id)}"
                ),
                help=config_help.field_help("report.dashboard_id"),
            )
        dashboard_layout = st.selectbox(
            "Dashboard Layout",
            ["tabs", "grid", "stacked"],
            index=builder.option_index(
                ["tabs", "grid", "stacked"],
                existing_dashboard.layout if existing_dashboard is not None else "tabs",
            ),
            format_func=lambda value: value.title(),
            key=(
                f"builder_dashboard_layout_{editor_token}_"
                f"{builder.widget_key_fragment(str(dashboard_choice))}"
            ),
            help="Choose how this dashboard organizes its report pages.",
        )

        pages_by_id = (
            {page.id: page for page in existing_dashboard.pages} if existing_dashboard else {}
        )
        page_choices = [seed_page] if operation == "Edit" else [*pages_by_id, NEW_PAGE_KEY]
        first_page = (
            seed_page if seed_page in pages_by_id else next(iter(pages_by_id), NEW_PAGE_KEY)
        )
        page_context_key = (
            "new_dashboard"
            if dashboard_choice == NEW_DASHBOARD_KEY
            else builder.widget_key_fragment(str(dashboard_choice))
        )
        page_choice = st.selectbox(
            "Page",
            page_choices,
            index=builder.option_index(page_choices, first_page),
            format_func=lambda value: _page_choice_label(value, pages_by_id),
            disabled=operation == "Edit",
            key=f"builder_page_choice_{editor_token}_{page_context_key}_{operation}",
            help=config_help.field_help("report.page"),
        )
        if page_choice == NEW_PAGE_KEY:
            page_title = st.text_input(
                "Page Name",
                value=builder.title_from_identifier(seed_page)
                if seed_page
                else ("Overview" if first_tile else ""),
                key=f"builder_page_name_{editor_token}_{page_context_key}_new_page",
                help=config_help.field_help("report.page_id"),
            )
            page_id = builder.stable_catalog_id(
                page_title,
                fallback="page",
                parent_id=dashboard_id,
                existing_ids=pages_by_id,
            )
        else:
            page = pages_by_id[str(page_choice)]
            page_id = page.id
            page_title = st.text_input(
                "Page Name",
                value=page.title,
                key=(
                    f"builder_page_name_{editor_token}_"
                    f"{builder.widget_key_fragment(dashboard_id)}_"
                    f"{builder.widget_key_fragment(page.id)}"
                ),
                help=config_help.field_help("report.page_id"),
            )

        page_settings_key = (
            f"{editor_token}_{page_context_key}_new_page"
            if page_choice == NEW_PAGE_KEY
            else f"{editor_token}_{page_context_key}_{builder.widget_key_fragment(page_id)}"
        )
        page_filters, page_time_filter, page_settings_ready = _page_settings_editor(
            dashboard_id=dashboard_id,
            dashboard_title=dashboard_title,
            page_id=page_id,
            page_title=page_title,
            page=pages_by_id.get(str(page_choice)),
            key_suffix=page_settings_key,
        )

        default_tile_title = str(
            seed_tile.get(
                "title",
                "" if is_new_tile or not metric_name else metric_name.replace("_", " "),
            )
        )
        if first_tile and metric_name and not default_tile_title:
            display = catalog.metrics.metrics[metric_name].display
            default_tile_title = (display.label if display else "") or humanize_identifier(
                metric_name
            )
        title = st.text_input(
            "Tile Title",
            value=default_tile_title,
            key=f"builder_tile_title_{editor_token}",
            help=config_help.field_help("report.tile_title"),
        )
        tile_id = (
            str(seed_tile["id"])
            if seed_tile.get("id") and not is_new_tile
            else builder.stable_catalog_id(
                title.strip() or str(metric_name or chart_kind or "tile"),
                fallback="tile",
                parent_id=page_id,
                existing_ids=[
                    t.id for d in dashboards_by_id.values() for p in d.pages for t in p.tiles
                ],
            )
        )

        if mode == "Raw YAML":
            default_raw_tile = (
                {**seed_tile, "id": tile_id} if seed_tile and is_new_tile else seed_tile
            )
            if not default_raw_tile and metric_name and chart_kind and tile_id.strip():
                default_raw_tile = builder.build_tile(
                    tile_id=tile_id.strip(),
                    title=title.strip() or metric_name,
                    metric_name=metric_name,
                    chart_kind=chart_kind,
                    fields=defaults,
                )
            if default_raw_tile:
                raw_default = yaml.safe_dump(default_raw_tile, sort_keys=False)
            else:
                # Raw YAML replaces the whole tile definition, so seed the
                # required scaffold instead of an empty box that fails with a
                # bare KeyError once applied.
                raw_default = (
                    "# Tile YAML replaces the whole tile definition.\n"
                    "# id, title, metric, and chart are required.\n"
                    "id: my_tile\n"
                    "title: My tile\n"
                    "metric: \n"
                    "chart: \n"
                )
            raw_tile = st.text_area(
                "Tile YAML",
                value=raw_default,
                height=360,
                key=f"builder_raw_tile_{editor_token}",
                help=config_help.field_help("report.tile_yaml"),
            )
            try:
                loaded_tile = yaml.safe_load(raw_tile) or {}
                built_tile = loaded_tile.get("tile", loaded_tile)
                if not isinstance(built_tile, dict):
                    raise ValueError("Tile YAML must be a mapping")
            except Exception as exc:
                built_tile = {}
                logger.exception("Failed to parse tile YAML: tile=%s", tile_id.strip())
                st.error(str(exc))
        elif metric_name and chart_kind:
            fields = _tile_field_controls(
                chart_kind,
                defaults,
                field_options,
                key_suffix=editor_token,
                catalog=catalog,
                metric_name=metric_name,
            )
            built_tile = (
                builder.build_tile(
                    tile_id=tile_id.strip(),
                    title=title.strip() or metric_name,
                    metric_name=metric_name,
                    chart_kind=chart_kind,
                    fields=fields,
                )
                if tile_id.strip()
                else {}
            )
        else:
            built_tile = {}
        if mode != "Raw YAML" and (operation == "Duplicate" or not is_new_tile) and built_tile:
            built_tile = _merge_visual_tile_definition(seed_tile, built_tile, chart_kind)
            comparison_seed = (
                {**seed_tile, "id": tile_id} if operation == "Duplicate" else seed_tile
            )
            built_tile = _preserve_untouched_tile_definition(comparison_seed, built_tile)

        if st.button("Preview Tile", icon=":material/preview:", disabled=not built_tile):
            _preview_tile(workspace, catalog, built_tile)
        baseline_page = None
        source_dashboard = dashboards_by_id.get(seed_dashboard)
        source_page = (
            next((p for p in source_dashboard.pages if p.id == seed_page), None)
            if source_dashboard
            else None
        )
        if source_page is not None:
            baseline_page = {
                "id": source_page.id,
                "title": source_page.title,
                "filters": [
                    item.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for item in source_page.filters
                ],
                "time_filter": source_page.time_filter.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                ),
            }
        proposed_page = {
            "id": page_id.strip(),
            "title": page_title.strip() or builder.title_from_identifier(page_id),
            "filters": page_filters,
            "time_filter": page_time_filter,
        }
        proposed_report: dict[str, Any] = {
            "dashboard_id": dashboard_id.strip(),
            "dashboard_title": dashboard_title.strip(),
            "dashboard_layout": dashboard_layout,
            "page": proposed_page,
            "tile": built_tile,
        }
        proposed_report.update(operation=operation, origin=origin, base_revision=revision)
        if dashboard_id and page_id and built_tile:
            if first_tile:
                st.caption(f"Destination · {dashboard_title} / {page_title}")
            else:
                st.caption(f"Destination · {dashboard_id}/{page_id}/{built_tile.get('id', '')}")
        if is_new_tile:
            draft_status = builder.builder_template_draft_status(
                st.session_state,
                f"report:new:{editor_token}",
                f"builder_tile_template_baseline_{editor_token}",
                proposed_report,
                baseline_draft={}
                if operation == "Duplicate"
                or (first_tile and seed_chart_value and built_tile and metric_name)
                else None,
            )
        else:
            draft_status = builder.builder_draft_status(
                f"report:{selected_tile_key}",
                {
                    "operation": "Edit",
                    "origin": origin,
                    "base_revision": revision,
                    "dashboard_id": seed_dashboard,
                    "dashboard_title": source_dashboard.title if source_dashboard else "",
                    "dashboard_layout": source_dashboard.layout if source_dashboard else "tabs",
                    "page": baseline_page,
                    "tile": seed_tile if selected_seed is not None else None,
                },
                proposed_report,
            )
        change = None
        if built_tile and dashboard_id.strip() and page_id.strip() and page_settings_ready:
            change = _review_report_change(
                workspace, catalog, proposed_report, show_diff=draft_status.dirty
            )
        if _render_editor_primary_action(
            save_slot=save_slot,
            draft_slot=draft_slot,
            status=draft_status,
            valid=change is not None,
            widget_prefixes=_REPORT_WIDGET_PREFIXES,
            preserve_widget_keys=("builder_tile_editing_mode",),
            help_text=(
                "Validate and apply this report tile and its page settings to the workspace."
            ),
        ):
            try:
                if change is None:
                    return
                builder.apply_report_change(workspace, change)
                _complete_builder_apply(
                    status=draft_status,
                    scope="report",
                    label=title.strip() or humanize_identifier(str(built_tile.get("id", ""))),
                    message="Report tile and page settings applied.",
                    widget_prefixes=_REPORT_WIDGET_PREFIXES,
                    preserve_widget_keys=("builder_tile_editing_mode",),
                    state_updates={
                        "builder_tile_selection_override": (
                            f"{dashboard_id.strip()}/{page_id.strip()}/{built_tile.get('id', '')}"
                        )
                    },
                )
            except Exception as exc:  # pragma: no cover - Streamlit display path
                _record_builder_apply_failed(exc)
                logger.exception(
                    "Failed to write tile definition: dashboard=%s page=%s tile=%s",
                    dashboard_id.strip(),
                    page_id.strip(),
                    built_tile.get("id"),
                )
                st.error(str(exc))

        _technical_yaml(
            "Generated report YAML",
            builder.tile_yaml(built_tile) if built_tile else "{}",
        )

    with st.expander("Report inventory", expanded=False, icon=":material/inventory_2:"):
        st.caption("Search configured reports by human title, metric, or chart type.")
        _report_inventory_tab(catalog)
        _render_dashboard_manager(workspace, catalog)


def _render_dashboard_manager(workspace: Path, catalog: model.Catalog) -> None:
    """Delete whole pages or dashboards — the tile editor only removes tiles."""

    dashboards = list(catalog.dashboards.dashboards)
    if not dashboards:
        return
    st.divider()
    st.write("**Manage dashboards**")
    st.caption(
        "Remove an entire page (all of its tiles) or a whole dashboard. "
        "Deleting the last page also removes its dashboard."
    )
    dashboard_col, page_col = st.columns(2)
    dashboard_ids = [dashboard.id for dashboard in dashboards]
    dashboard_titles = {dashboard.id: dashboard.title for dashboard in dashboards}
    selected_dashboard = dashboard_col.selectbox(
        "Dashboard to manage",
        dashboard_ids,
        format_func=lambda value: f"{dashboard_titles.get(value, value)} (`{value}`)",
        key="builder_manage_dashboard_select",
    )
    dashboard = next((entry for entry in dashboards if entry.id == selected_dashboard), None)
    pages = list(dashboard.pages) if dashboard is not None else []
    page_ids = [page.id for page in pages]
    page_titles = {page.id: page.title for page in pages}
    tile_counts = {page.id: len(page.tiles) for page in pages}
    selected_page = page_col.selectbox(
        "Page to manage",
        page_ids,
        format_func=lambda value: (
            f"{page_titles.get(value, value)} · {tile_counts.get(value, 0)} tile(s)"
        ),
        key=f"builder_manage_page_select_{selected_dashboard}",
    )
    total_tiles = sum(tile_counts.values())
    delete_page_col, delete_dashboard_col = st.columns(2)
    page_confirmed = False
    with delete_page_col:
        if selected_page:
            page_confirmed = st.checkbox(
                f"Confirm deleting page `{selected_page}` from `{selected_dashboard}` "
                "and every tile on that page.",
                key=f"builder_manage_confirm_page_{selected_dashboard}_{selected_page}",
            )
        else:
            st.caption("This dashboard has no page to delete.")
    if delete_page_col.button(
        "Delete page",
        icon=":material/delete:",
        disabled=not (page_confirmed and selected_page),
        width="stretch",
        key=f"builder_manage_delete_page_{selected_dashboard}_{selected_page}",
    ):
        try:
            builder.delete_report_page(
                workspace,
                selected_dashboard,
                str(selected_page),
                source_columns_by_id=_observed_source_columns(),
            )
        except Exception as exc:  # pragma: no cover - Streamlit display path
            logger.exception(
                "Failed to delete report page: dashboard=%s page=%s",
                selected_dashboard,
                selected_page,
            )
            st.error(str(exc))
        else:
            st.session_state["builder_apply_notice"] = (
                f"Deleted page `{selected_page}` "
                f"({tile_counts.get(str(selected_page), 0)} tile(s)) from "
                f"`{selected_dashboard}`."
            )
            st.rerun(scope="app")
    with delete_dashboard_col:
        dashboard_confirmed = st.checkbox(
            f"Confirm deleting dashboard `{selected_dashboard}`, all {len(pages)} page(s), "
            f"and all {total_tiles} tile(s).",
            key=f"builder_manage_confirm_dashboard_{selected_dashboard}",
        )
    if delete_dashboard_col.button(
        "Delete dashboard",
        icon=":material/delete_forever:",
        disabled=not dashboard_confirmed,
        width="stretch",
        key=f"builder_manage_delete_dashboard_{selected_dashboard}",
    ):
        try:
            builder.delete_dashboard(
                workspace,
                selected_dashboard,
                source_columns_by_id=_observed_source_columns(),
            )
        except Exception as exc:  # pragma: no cover - Streamlit display path
            logger.exception("Failed to delete dashboard: dashboard=%s", selected_dashboard)
            st.error(str(exc))
        else:
            st.session_state["builder_apply_notice"] = (
                f"Deleted dashboard `{selected_dashboard}` "
                f"({len(pages)} page(s), {total_tiles} tile(s))."
            )
            st.rerun(scope="app")


def _visual_tile_control_keys(chart_kind: str) -> set[str]:
    """Return fields Visual mode owns; all other authored fields pass through."""

    keys = set(builder.chart_field_controls(chart_kind))
    if chart_kind in builder.METRIC_OWNED_VALUE_CHARTS:
        keys.update({"value", "y"})
    if chart_kind == "heatmap":
        keys.update({"color", "value", "property", "score"})
    if chart_kind == "sankey":
        keys.update({"source", "target"})
    if chart_kind == "boxplot":
        # Manual value bindings are meaningless for digest-backed boxes. Treat
        # them as controlled so the visual editor removes stale draft values
        # instead of passing them through.
        keys.update({"property", "y"})
    # Own chart-specific metric bindings so Visual mode removes legacy overrides.
    keys.update(
        {
            "bar_polar": {"r"},
            "donut": {"values", "value", "y"},
            "treemap": {"color"},
            "waterfall": {"color", "facet_row", "facet_col"},
        }.get(chart_kind, set())
    )
    keys.update({"orientation", "show_values", "quantile_lines"})
    keys.update(
        {
            "description",
            "value_format",
            "show_trend_delta",
            "goal_line",
            "conditional_formatting",
            "x_axis_title",
            "y_axis_title",
            "legend_title",
            "showlegend",
            "group_by",
            "labels",
            "filters",
            "theme",
        }
    )
    if chart_kind in {"line", "stacked_area"}:
        keys.add("scale_mode")
    if chart_kind in {"line", "scatter"}:
        keys.update({"log_x", "log_y"})
    if chart_kind == "combo":
        keys.add("y2_axis_title")
    if chart_kind == "kpi_card":
        # Own the retired value field so saving in Visual mode removes a legacy
        # override instead of passing it through.
        keys.update({"value", "placement", "kpi"})
    else:
        # Placement and comparison settings belong only to KPI cards. Owning
        # them for every other target chart makes card conversions valid.
        keys.update({"placement", "kpi"})
    if chart_kind == "gauge":
        # Remove both retired value roles and KPI-only settings when a card is
        # converted to a gauge.
        keys.update({"value", "y", "reference", "references"})
    if chart_kind in {"bar", "waterfall", "pareto", "donut"}:
        keys.update({"sort_by", "sort_direction", "top_n"})
    if chart_kind == "bar":
        keys.add("barmode")
    return keys


def _merge_visual_tile_definition(
    seed_tile: dict[str, Any],
    built_tile: dict[str, Any],
    chart_kind: str,
) -> dict[str, Any]:
    """Overlay Visual-mode controls while preserving every unowned field verbatim."""

    controlled = _visual_tile_control_keys(chart_kind)
    passthrough = {key: value for key, value in seed_tile.items() if key not in controlled}
    if "stages" in seed_tile and _stage_values(seed_tile.get("stages")) == built_tile.get("stages"):
        built_tile["stages"] = seed_tile["stages"]
    return {**passthrough, **built_tile}


def _preserve_untouched_tile_definition(
    seed_tile: dict[str, Any],
    built_tile: dict[str, Any],
) -> dict[str, Any]:
    """Keep exact tile YAML when the visual editor preserves effective behavior."""

    try:
        baseline = model.validate_tile(seed_tile)
        candidate = model.validate_tile(built_tile)
    except ValueError:
        return built_tile
    baseline_payload = baseline.model_dump(mode="json", by_alias=True, exclude_none=True)
    candidate_payload = candidate.model_dump(mode="json", by_alias=True, exclude_none=True)
    if (
        "metric_output" not in seed_tile
        and candidate_payload.get("metric_output") == baseline.metric
    ):
        # Scalar charts use the metric itself when the optional output is omitted.
        candidate_payload.pop("metric_output")
    status = builder.builder_draft_status(
        f"tile-editor:{baseline.id}",
        baseline_payload,
        candidate_payload,
    )
    return seed_tile if not status.dirty else built_tile


def _page_settings_editor(
    *,
    dashboard_id: str,
    dashboard_title: str,
    page_id: str,
    page_title: str,
    page: model.DashboardPage | None,
    key_suffix: str,
) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
    with st.expander(
        "Page filters and time range",
        expanded=False,
        key=f"builder_page_settings_expander_{key_suffix}",
    ):
        rows = [item.model_dump(mode="python") for item in page.filters] if page is not None else []
        edited = st.data_editor(
            rows,
            num_rows="dynamic",
            hide_index=True,
            width="stretch",
            key=f"builder_page_filters_{key_suffix}",
            column_config={
                "field": st.column_config.TextColumn(
                    "Aggregate field",
                    required=True,
                    help=config_help.field_help("report.filter_field"),
                ),
                "label": st.column_config.TextColumn(
                    "Display label", help=config_help.field_help("report.filter_label")
                ),
                "display": st.column_config.SelectboxColumn(
                    "Placement",
                    options=["primary", "secondary"],
                    required=True,
                    help=config_help.field_help("report.filter_placement"),
                ),
                "scope": st.column_config.SelectboxColumn(
                    "Coverage",
                    options=["all_tiles", "compatible_tiles"],
                    required=True,
                    help=config_help.field_help("report.filter_scope"),
                ),
                "control": st.column_config.SelectboxColumn(
                    "Control",
                    options=["multiselect", "selectbox", "text"],
                    required=True,
                    help=config_help.field_help("report.filter_control"),
                ),
            },
        )
        filters = _page_filter_rows(edited)
        all_presets = [
            "last_7_days",
            "last_30_days",
            "last_90_days",
            "year_to_date",
            "custom",
            "all_time",
        ]
        seed_time = page.time_filter if page is not None else model.TimeFilterSpec()
        presets = st.multiselect(
            "Available time ranges",
            all_presets,
            default=list(seed_time.presets),
            format_func=lambda value: value.replace("_", " ").title(),
            key=f"builder_page_time_presets_{key_suffix}",
            help=config_help.field_help("report.available_ranges"),
        )
        default_options = presets or ["all_time"]
        default = st.selectbox(
            "Default time range",
            default_options,
            index=builder.option_index(default_options, seed_time.default),
            format_func=lambda value: value.replace("_", " ").title(),
            key=f"builder_page_time_default_{key_suffix}",
            help=config_help.field_help("report.default_range"),
        )
    ready = bool(dashboard_id.strip() and page_id.strip() and presets)
    return filters, {"default": default, "presets": presets}, ready


def _page_filter_rows(edited: Any) -> list[dict[str, Any]]:
    if hasattr(edited, "to_dict"):
        values = edited.to_dict(orient="records")
    elif isinstance(edited, list):
        values = edited
    else:
        values = []
    defaults = {
        "label": "",
        "display": "secondary",
        "scope": "compatible_tiles",
        "control": "multiselect",
    }
    return [
        {
            "field": str(row.get("field", "")).strip(),
            **{key: str(row.get(key) or value).strip() for key, value in defaults.items()},
        }
        for row in values
        if isinstance(row, Mapping) and str(row.get("field", "")).strip()
    ]


def _tile_field_controls(
    chart_kind: str,
    defaults: dict[str, Any],
    field_options: list[str],
    *,
    key_suffix: str,
    catalog: model.Catalog | None = None,
    metric_name: str | None = None,
) -> dict[str, Any]:
    defaults = dict(defaults)
    if chart_kind == "combo" and catalog is not None and metric_name:
        defaults["secondary_metric"] = builder.combo_secondary_metric_default(
            catalog,
            metric_name,
            defaults.get("secondary_metric"),
        )
    control_keys = builder.chart_field_controls(chart_kind)
    fields = _field_controls_for_keys(
        control_keys,
        chart_kind,
        defaults,
        field_options,
        key_suffix,
        catalog=catalog,
        metric_name=metric_name,
    )
    if chart_kind == "bar" and metric_name:
        measure = str(fields.get("metric_output") or metric_name)
        st.button(
            "Apply diverging bar preset",
            key=f"builder_diverging_{key_suffix}",
            disabled=bool(fields.get("color")),
            help="For signed measures. Sets a zero reference and replaces color rules for this draft. Clear the color dimension to use it.",
            on_click=_set_diverging_bar_preset,
            args=(key_suffix, measure),
        )
    fields.update(_chart_setting_controls(chart_kind, defaults, field_options, key_suffix))
    fields.update(
        forms.chart_mark_settings(
            chart_kind,
            defaults,
            f"builder_{key_suffix}",
            catalog=catalog,
            metric=metric_name or "",
            prop=str(fields.get("property") or ""),
        )
    )
    return fields


def _set_diverging_bar_preset(key_suffix: str, measure: str) -> None:
    st.session_state[f"builder_tile_goal_enabled_{key_suffix}"] = True
    st.session_state[f"builder_tile_goal_value_{key_suffix}"] = 0.0
    st.session_state[f"builder_tile_goal_label_{key_suffix}"] = "Zero"
    st.session_state[f"builder_tile_conditional_{key_suffix}"] = yaml.safe_dump(
        [
            {"column": measure, "operator": "<", "value": 0, "color": "#C65D36"},
            {"column": measure, "operator": ">=", "value": 0, "color": "#377EB8"},
        ],
        sort_keys=False,
    )


def _field_controls_for_keys(
    keys: tuple[str, ...],
    chart_kind: str,
    defaults: dict[str, Any],
    field_options: list[str],
    key_suffix: str,
    *,
    catalog: model.Catalog | None,
    metric_name: str | None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key in keys:
        if key == "stages":
            fields[key] = _stage_list_control(defaults.get("stages"), key_suffix)
        elif key in {"path", "columns", "group_by"}:
            current_values = _default_multiselect_values(defaults.get(key))
            available_fields = field_options[1:]
            label = _field_label(key)
            help_text = config_help.field_help("report.field")
            if key == "path" and chart_kind == "sankey":
                available_fields = (
                    builder.chart_axis_options(catalog, metric_name)
                    if catalog is not None and metric_name
                    else available_fields
                )
                label = "Flow Path (in order)"
                help_text = (
                    "Choose two or more time/dimension fields. Each adjacent pair "
                    "becomes one Sankey step; drag selections by removing and "
                    "re-adding them in the desired order."
                )
            options = builder.dedupe([*available_fields, *current_values])
            fields[key] = st.multiselect(
                label,
                options,
                default=current_values,
                key=f"builder_tile_{key}_{key_suffix}",
                help=help_text,
            )
        else:
            options = _tile_field_options(
                chart_kind,
                key,
                defaults,
                field_options,
                fields,
                catalog=catalog,
                metric_name=metric_name,
            )

            def option_label(option: str, field_name: str = key) -> str:
                if catalog is not None and metric_name:
                    return builder.chart_field_option_label(
                        catalog, metric_name, field_name, option
                    )
                return option or "None"

            fields[key] = st.selectbox(
                (
                    "Secondary Metric"
                    if chart_kind == "combo" and key == "secondary_metric"
                    else _metric_output_field_label(chart_kind)
                    if key == "metric_output"
                    else _field_label(key)
                ),
                options,
                index=builder.option_index(options, _tile_field_default(defaults, key)),
                format_func=option_label,
                key=f"builder_tile_{key}_{key_suffix}",
                help=config_help.field_help(
                    {
                        "line_dash": "report.line_dash",
                        "symbol": "report.symbol",
                    }.get(key, "report.field")
                ),
            )
    return fields


def _field_label(key: str) -> str:
    if key == "line_dash":
        return "Line style"
    if key == "symbol":
        return "Marker shape"
    return key.upper() if len(key) == 1 else key.title()


def _metric_output_field_label(chart_kind: str) -> str:
    if chart_kind in builder.METRIC_OWNED_Y_CHARTS or chart_kind == "interval":
        return "Y (Metric Output)"
    if chart_kind in builder.METRIC_OWNED_RADIAL_CHARTS:
        return "R (Metric Output)"
    if chart_kind in builder.METRIC_OWNED_COLOR_CHARTS:
        return "Color / Value (Metric Output)"
    if chart_kind in builder.METRIC_OWNED_INTENSITY_CHARTS:
        return "Intensity (Metric Output)"
    return "Value (Metric Output)"


def _default_multiselect_values(value: Any) -> list[str]:
    if not isinstance(value, list | tuple):
        return []
    return [str(item) for item in value if isinstance(item, str) and item]


def _tile_field_options(  # noqa: PLR0911
    chart_kind: str,
    key: str,
    defaults: dict[str, Any],
    field_options: list[str],
    selected_fields: dict[str, Any],
    *,
    catalog: model.Catalog | None,
    metric_name: str | None,
) -> list[str]:
    if key == "metric_output" and (
        chart_kind in builder.METRIC_OUTPUT_SELECTABLE_CHARTS or chart_kind == "interval"
    ):
        outputs = (
            builder.metric_output_options(catalog, metric_name)
            if catalog is not None and metric_name
            else []
        )
        return outputs
    if chart_kind == "interval" and key in {"lower_output", "upper_output"}:
        outputs = (
            builder.metric_output_options(catalog, metric_name)
            if catalog is not None and metric_name
            else []
        )
        return ["", *outputs]
    if chart_kind == "combo" and key == "secondary_metric":
        metrics = (
            builder.combo_secondary_metric_options(catalog, metric_name)
            if catalog is not None and metric_name
            else []
        )
        return ["", *metrics]
    if chart_kind == "heatmap" and key in {"x", "y"}:
        axes = (
            builder.chart_axis_options(catalog, metric_name)
            if catalog is not None and metric_name
            else []
        )
        return _options_with_current(["", *axes], defaults.get(key))
    if chart_kind == "histogram" and key == "property":
        properties = (
            builder.distribution_property_options(catalog, metric_name)
            if catalog is not None and metric_name
            else []
        )
        return _options_with_current(properties or field_options, defaults.get(key))
    if chart_kind.startswith("descriptive_") and key == "property":
        properties = (
            builder.descriptive_property_options(catalog, metric_name)
            if catalog is not None and metric_name
            else []
        )
        return _options_with_current(properties or field_options, defaults.get(key))
    if chart_kind.startswith("descriptive_") and key == "score":
        property_name = str(selected_fields.get("property") or defaults.get("property") or "")
        scores = (
            builder.descriptive_score_options(catalog, metric_name, property_name)
            if catalog is not None and metric_name
            else []
        )
        return _options_with_current(scores or ["Mean"], defaults.get(key))
    return _options_with_current(field_options, _tile_field_default(defaults, key))


def _options_with_current(options: list[str], current: Any) -> list[str]:
    values = list(options)
    if isinstance(current, str) and current and current not in values:
        values.append(current)
    return values


def _stage_list_control(value: Any, key_suffix: str) -> list[str]:
    raw = st.text_input(
        "Stages",
        value=", ".join(_stage_values(value)),
        key=f"builder_tile_stages_{key_suffix}",
        help=config_help.field_help("report.stages"),
    )
    return builder.csv_text_to_list(raw)


def _stage_values(value: Any) -> list[str]:
    if not isinstance(value, list | tuple):
        return []
    stages: list[str] = []
    for item in value:
        if isinstance(item, Mapping):
            name = item.get("name")
            if name not in (None, ""):
                stages.append(str(name))
        elif item not in (None, ""):
            stages.append(str(item))
    return stages


def _selectbox_fields(
    keys: tuple[str, ...],
    defaults: dict[str, Any],
    field_options: list[str],
    key_suffix: str,
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key in keys:
        fields[key] = st.selectbox(
            key.upper() if len(key) == 1 else key.title(),
            field_options,
            index=builder.option_index(field_options, _tile_field_default(defaults, key)),
            key=f"builder_tile_{key}_{key_suffix}",
            help=config_help.field_help("report.field"),
        )
    return fields


def _tile_theme_mode(raw_theme: Any) -> str:
    """Return the Visual editor mode for an authored tile theme mapping."""

    if not isinstance(raw_theme, Mapping) or not raw_theme:
        return "app"
    if not set(raw_theme).issubset({"base", "template"}):
        return "custom"
    base = str(raw_theme.get("base", "")).casefold()
    template = str(raw_theme.get("template", "")).casefold()
    if base == "light" or template == "valuestream_light":
        return "light"
    if base == "dark" or template == "valuestream_dark":
        return "dark"
    return "custom"


def _chart_setting_controls(  # noqa: PLR0912, PLR0915
    chart_kind: str,
    defaults: dict[str, Any],
    field_options: list[str],
    key_suffix: str,
) -> dict[str, Any]:
    settings: dict[str, Any] = {}
    with st.expander("Chart Settings", expanded=False):
        description = st.text_area(
            "Description",
            value=str(defaults.get("description", "") or ""),
            height=80,
            key=f"builder_tile_description_{key_suffix}",
            help=config_help.field_help("report.description"),
        )
        if description.strip():
            settings["description"] = description.strip()

        format_options = ["", "percent", "integer", "number", "currency"]
        selected_format = st.selectbox(
            "Value Format",
            format_options,
            index=builder.option_index(format_options, defaults.get("value_format")),
            format_func=lambda value: "Default" if value == "" else value.title(),
            key=f"builder_tile_value_format_{key_suffix}",
            help=config_help.field_help("report.value_format"),
        )
        if selected_format:
            settings["value_format"] = selected_format

        for field_name, label in (
            ("x_axis_title", "X Axis Title"),
            ("y_axis_title", "Y Axis Title"),
            ("legend_title", "Legend Title"),
        ):
            value = st.text_input(
                label,
                value=str(defaults.get(field_name, "") or ""),
                key=f"builder_tile_{field_name}_{key_suffix}",
                help="Optional presentation label; leave blank to use the metric or field label.",
            )
            if value.strip():
                settings[field_name] = value.strip()
        if chart_kind == "combo":
            y2_title = st.text_input(
                "Secondary Y Axis Title",
                value=str(defaults.get("y2_axis_title", "") or ""),
                key=f"builder_tile_y2_axis_title_{key_suffix}",
            )
            if y2_title.strip():
                settings["y2_axis_title"] = y2_title.strip()

        showlegend = st.checkbox(
            "Show Legend",
            value=bool(defaults.get("showlegend", True)),
            key=f"builder_tile_showlegend_{key_suffix}",
        )
        if "showlegend" in defaults or not showlegend:
            settings["showlegend"] = showlegend

        if chart_kind in {"line", "scatter"}:
            for field_name, label in (("log_x", "Log X Axis"), ("log_y", "Log Y Axis")):
                enabled = st.checkbox(
                    label,
                    value=bool(defaults.get(field_name, False)),
                    key=f"builder_tile_{field_name}_{key_suffix}",
                )
                if field_name in defaults or enabled:
                    settings[field_name] = enabled

        if "group_by" not in builder.chart_field_controls(chart_kind):
            group_by_values = _default_multiselect_values(defaults.get("group_by"))
            group_by_options = builder.dedupe([*field_options[1:], *group_by_values])
            group_by = st.multiselect(
                "Query Group By",
                group_by_options,
                default=group_by_values,
                key=f"builder_tile_group_by_setting_{key_suffix}",
                help="Optional extra aggregate dimensions needed by the tile query.",
            )
            if group_by:
                settings["group_by"] = group_by

        for field_name, label in (
            ("labels", "Display Labels YAML"),
            ("filters", "Tile Filters YAML"),
        ):
            configured = _yaml_mapping_control(
                label,
                defaults.get(field_name),
                key=f"builder_tile_{field_name}_{key_suffix}",
            )
            if configured not in (None, {}):
                settings[field_name] = configured

        raw_theme = defaults.get("theme")
        theme_mode = st.selectbox(
            "Chart Theme",
            ["app", "light", "dark", "custom"],
            index=builder.option_index(
                ["app", "light", "dark", "custom"],
                _tile_theme_mode(raw_theme),
            ),
            key=f"builder_tile_theme_mode_{key_suffix}",
            format_func=lambda mode: {
                "app": "Follow application",
                "light": "Light Plotly",
                "dark": "Dark Plotly",
                "custom": "Custom YAML",
            }[mode],
            help=config_help.field_help("report.theme_preset"),
        )
        if theme_mode in {"light", "dark"}:
            settings["theme"] = {
                "base": theme_mode,
                "template": f"valuestream_{theme_mode}",
            }
        elif theme_mode == "custom":
            configured_theme = _yaml_mapping_control(
                "Tile Theme YAML",
                raw_theme,
                key=f"builder_tile_theme_{key_suffix}",
            )
            if configured_theme not in (None, {}):
                settings["theme"] = configured_theme

        if chart_kind in {"line", "stacked_area"}:
            scale_modes = ["absolute", "index_100", "percent_change"]
            scale_mode = st.selectbox(
                "Scale",
                scale_modes,
                index=builder.option_index(scale_modes, defaults.get("scale_mode") or "absolute"),
                format_func=lambda value: value.replace("_", " ").title(),
                key=f"builder_tile_scale_mode_{key_suffix}",
                help=config_help.field_help("report.scale"),
            )
            if scale_mode != "absolute":
                settings["scale_mode"] = scale_mode

        if chart_kind == "kpi_card":
            settings.update(_kpi_card_settings(defaults, key_suffix))

        if chart_kind == "gauge":
            settings.update(_gauge_reference_settings(defaults, key_suffix))

        show_trend_delta = st.checkbox(
            "Show Trend Delta",
            value=bool(defaults.get("show_trend_delta", defaults.get("trend_delta", False))),
            key=f"builder_tile_trend_delta_{key_suffix}",
            help=config_help.field_help("report.show_trend_delta"),
        )
        if show_trend_delta and not (
            "show_trend_delta" not in defaults and defaults.get("trend_delta") is not None
        ):
            settings["show_trend_delta"] = True

        goal_enabled = st.checkbox(
            "Goal Line",
            value=defaults.get("goal_line") not in (None, "", []),
            key=f"builder_tile_goal_enabled_{key_suffix}",
            help=config_help.field_help("report.goal_enabled"),
        )
        if goal_enabled:
            raw_goal = defaults.get("goal_line")
            goal_value, goal_label, goal_color = _goal_line_defaults(raw_goal)
            edited_goal = {
                "value": st.number_input(
                    "Goal Value",
                    value=goal_value,
                    key=f"builder_tile_goal_value_{key_suffix}",
                    help=config_help.field_help("report.goal_value"),
                ),
                "label": st.text_input(
                    "Goal Label",
                    value=goal_label,
                    key=f"builder_tile_goal_label_{key_suffix}",
                    help=config_help.field_help("report.goal_label"),
                ),
                "color": st.color_picker(
                    "Goal Color",
                    value=goal_color,
                    key=f"builder_tile_goal_color_{key_suffix}",
                    help=config_help.field_help("report.goal_color"),
                ),
            }
            if _goal_line_matches(raw_goal, edited_goal):
                settings["goal_line"] = raw_goal
            else:
                if isinstance(raw_goal, Mapping):
                    edited_goal = {**raw_goal, **edited_goal}
                settings["goal_line"] = edited_goal

        if chart_kind == "bar":
            barmode_options = ["group", "stack", "relative", "percent"]
            selected_barmode = st.selectbox(
                "Bar Mode",
                barmode_options,
                index=builder.option_index(barmode_options, defaults.get("barmode") or "group"),
                key=f"builder_tile_barmode_{key_suffix}",
                help=config_help.field_help("report.bar_mode"),
            )
            if selected_barmode != "group" or defaults.get("barmode"):
                settings["barmode"] = selected_barmode
        if chart_kind in {"bar", "waterfall", "pareto", "donut"}:
            sort_options = _options_with_current(field_options, defaults.get("sort_by"))
            sort_by = st.selectbox(
                "Sort By",
                sort_options,
                index=builder.option_index(sort_options, defaults.get("sort_by")),
                key=f"builder_tile_sort_by_{key_suffix}",
                help=config_help.field_help("report.sort_by"),
            )
            if sort_by:
                settings["sort_by"] = sort_by
                settings["sort_direction"] = st.selectbox(
                    "Sort Direction",
                    ["descending", "ascending"],
                    index=builder.option_index(
                        ["descending", "ascending"], defaults.get("sort_direction") or "descending"
                    ),
                    key=f"builder_tile_sort_direction_{key_suffix}",
                    help=config_help.field_help("report.sort_direction"),
                )
            top_n = st.number_input(
                "Top N",
                min_value=0,
                value=int(defaults.get("top_n") or 0),
                step=1,
                key=f"builder_tile_top_n_{key_suffix}",
                help=config_help.field_help("report.top_n"),
            )
            if top_n:
                settings["top_n"] = int(top_n)

        rules_text = st.text_area(
            "Conditional Formatting YAML",
            value=_conditional_formatting_text(defaults.get("conditional_formatting")),
            height=120,
            placeholder='- column: CTR\n  operator: ">="\n  value: 0.12\n  color: "#2e7d32"',
            key=f"builder_tile_conditional_{key_suffix}",
            help=config_help.field_help("report.conditional_formatting"),
        )
        if rules_text.strip():
            try:
                rules = yaml.safe_load(rules_text)
                if isinstance(rules, list):
                    settings["conditional_formatting"] = rules
                else:
                    st.warning("Conditional formatting must be a YAML list.")
                    settings["conditional_formatting"] = rules
            except Exception as exc:
                logger.exception("Failed to parse conditional formatting YAML")
                st.warning(str(exc))
                settings["conditional_formatting"] = rules_text
    return settings


def _kpi_card_settings(defaults: dict[str, Any], key_suffix: str) -> dict[str, Any]:
    settings: dict[str, Any] = {}
    placement = st.selectbox(
        "Placement",
        ["content", "kpi_strip"],
        index=builder.option_index(
            ["content", "kpi_strip"], defaults.get("placement") or "content"
        ),
        format_func=lambda value: "KPI strip" if value == "kpi_strip" else "Report content",
        key=f"builder_tile_placement_{key_suffix}",
        help=config_help.field_help("report.placement"),
    )
    if placement != "kpi_strip":
        return settings
    settings["placement"] = placement
    raw_kpi = defaults.get("kpi")
    seed = dict(raw_kpi) if isinstance(raw_kpi, Mapping) else {}
    comparison = st.selectbox(
        "Comparison",
        ["none", "previous_period"],
        index=builder.option_index(["none", "previous_period"], seed.get("comparison") or "none"),
        format_func=lambda value: value.replace("_", " ").title(),
        key=f"builder_tile_kpi_comparison_{key_suffix}",
        help=config_help.field_help("report.comparison"),
    )
    comparison_period = st.selectbox(
        "Comparison period",
        ["day", "week", "month", "quarter", "year"],
        index=builder.option_index(
            ["day", "week", "month", "quarter", "year"],
            seed.get("comparison_period") or "month",
        ),
        disabled=comparison == "none",
        key=f"builder_tile_kpi_period_{key_suffix}",
        help=config_help.field_help("report.comparison_period"),
    )
    sparkline_options = ["", "daily", "weekly", "monthly"]
    sparkline_grain = st.selectbox(
        "Sparkline grain",
        sparkline_options,
        index=builder.option_index(sparkline_options, seed.get("sparkline_grain") or ""),
        format_func=lambda value: "None" if not value else value.title(),
        key=f"builder_tile_kpi_sparkline_{key_suffix}",
        help=config_help.field_help("report.sparkline_grain"),
    )
    sparkline_points = st.number_input(
        "Sparkline points",
        min_value=2,
        max_value=366,
        value=int(seed.get("sparkline_points") or 30),
        disabled=not sparkline_grain,
        key=f"builder_tile_kpi_points_{key_suffix}",
        help=config_help.field_help("report.sparkline_points"),
    )
    target_enabled = st.checkbox(
        "Target",
        value=seed.get("target") is not None,
        key=f"builder_tile_kpi_target_enabled_{key_suffix}",
        help=config_help.field_help("report.target_enabled"),
    )
    target = (
        st.number_input(
            "Target value",
            value=float(seed.get("target") or 0.0),
            key=f"builder_tile_kpi_target_{key_suffix}",
            help=config_help.field_help("report.target_value"),
        )
        if target_enabled
        else None
    )
    kpi = {
        "comparison": comparison,
        "comparison_period": comparison_period,
        "sparkline_grain": sparkline_grain or None,
        "sparkline_points": int(sparkline_points),
        "target": target,
    }
    if seed or comparison != "none" or sparkline_grain or target is not None:
        settings["kpi"] = kpi
    return settings


def _tile_field_default(defaults: dict[str, Any], key: str) -> Any:
    value = defaults.get(key)
    return value if value not in (None, "") else None


def _goal_line_defaults(raw: Any) -> tuple[float, str, str]:
    if isinstance(raw, dict):
        return (
            float(raw.get("value", 0.0) or 0.0),
            str(raw.get("label", "Goal")),
            str(raw.get("color", "#475569")),
        )
    if isinstance(raw, int | float):
        return float(raw), "Goal", "#475569"
    return 0.0, "Goal", "#475569"


def _goal_line_matches(raw: Any, edited: Mapping[str, Any]) -> bool:
    if raw in (None, "", []):
        return False
    value, label, color = _goal_line_defaults(raw)
    return (
        float(edited.get("value", 0.0) or 0.0) == value
        and str(edited.get("label", "")) == label
        and str(edited.get("color", "")) == color
    )


def _yaml_mapping_control(label: str, raw: Any, *, key: str) -> Any:
    text = st.text_area(
        label,
        value=yaml.safe_dump(raw, sort_keys=False).strip() if raw else "",
        height=100,
        key=key,
    )
    if not text.strip():
        return None
    try:
        parsed = yaml.safe_load(text)
    except Exception as exc:
        st.warning(str(exc))
        return text
    if not isinstance(parsed, Mapping):
        st.warning(f"{label} must be a YAML mapping.")
    return parsed


def _gauge_reference_settings(defaults: dict[str, Any], key_suffix: str) -> dict[str, Any]:
    reference_value = _reference_number(defaults.get("reference"))
    reference_enabled = st.checkbox(
        "Reference",
        value=reference_value is not None,
        key=f"builder_tile_reference_enabled_{key_suffix}",
        help=config_help.field_help("report.reference_enabled"),
    )
    if reference_enabled:
        return {
            "reference": st.number_input(
                "Reference Value",
                value=reference_value or 0.0,
                key=f"builder_tile_reference_value_{key_suffix}",
                help=config_help.field_help("report.reference_value"),
            )
        }
    if isinstance(defaults.get("references"), Mapping):
        return {"references": defaults["references"]}
    return {}


def _reference_number(raw: Any) -> float | None:
    if isinstance(raw, (bool, Mapping)) or raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _conditional_formatting_text(raw: Any) -> str:
    if not raw:
        return ""
    return yaml.safe_dump(raw, sort_keys=False).strip()


def _preview_tile(workspace: Path, catalog: model.Catalog, tile: dict[str, Any]) -> None:
    try:
        parsed = model.validate_tile(tile)
        rows = query_tile(workspace, catalog, parsed)
        figure = render_chart(
            rows,
            tile,
            theme=dashboard_theme(catalog.dashboards.theme, tile.get("theme")),
        )
        st.plotly_chart(
            figure,
            width="stretch",
            theme=None,
            key=f"builder_tile_preview_{tile.get('id', 'tile')}",
        )
    except Exception as exc:  # pragma: no cover - Streamlit display path
        logger.exception("Failed to preview tile: tile=%s", tile.get("id"))
        st.warning(str(exc))


def _chat_metric_rows(catalog: model.Catalog) -> list[dict[str, str]]:
    processors = {processor.id: processor for processor in catalog.processors.processors}
    rows: list[dict[str, str]] = []
    for metric_name, metric in sorted(catalog.metrics.metrics.items(), key=lambda item: item[0]):
        metric_def = builder.metric_to_dict(metric)
        processor_id = str(metric_def.get("processor", "") or "")
        processor = processors.get(processor_id)
        rows.append(
            {
                "Metric": metric_name,
                "Kind": str(metric_def.get("kind", "") or ""),
                "Processor": processor_id,
                "Group By": ", ".join(processor.group_by) if processor else "",
            }
        )
    return rows


def _chat_description_rows(
    catalog_keys: list[tuple[str, str]],
    descriptions: Mapping[str, str],
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for key, item_type in catalog_keys:
        rows.append(
            {
                "Type": item_type,
                "Key": key,
                "Description": str(descriptions.get(key, "")),
            }
        )
        seen.add(key)
    for key, description in descriptions.items():
        if key in seen:
            continue
        rows.append({"Type": "Custom", "Key": key, "Description": description})
    return rows


def _chat_description_map(rows: Any) -> dict[str, str]:
    descriptions: dict[str, str] = {}
    for row in builder.normalize_editor_rows(rows):
        key = str(row.get("Key", "") or "").strip()
        description = str(row.get("Description", "") or "").strip()
        if key and description:
            descriptions[key] = description
    return dict(sorted(descriptions.items(), key=lambda item: item[0].casefold()))


@st.fragment()
def _chat_review(ctx: ValueStreamContext, save_slot: Any, draft_slot: Any) -> None:
    _claim_fragment_action_slots(save_slot, draft_slot)
    config_path, ai_config = load_llm_settings_config(ctx.workspace)
    chat_config_path, chat_config = load_chat_with_data_config(ctx.workspace)
    settings_label = "Configured" if ai_config.get("model") else "Session-only"
    components.metric_strip(
        [
            {"label": "Metrics", "value": len(ctx.catalog.metrics.metrics)},
            {"label": "Processors", "value": len(ctx.catalog.processors.processors)},
            {"label": "Catalog", "value": "Valid" if ctx.validation.ok else "Review"},
            {"label": "LLM Settings", "value": settings_label},
        ]
    )
    if config_path is not None:
        st.caption(f"Chat defaults loaded from `{config_path.name}`.")
    elif chat_config_path is not None:
        st.caption(f"Chat guidance loaded from `{chat_config_path.name}`.")
    st.caption(
        "Chat With Data plans questions against aggregate metrics in the active catalog. "
        "Raw source rows are not exposed to chat."
    )
    rows = _chat_metric_rows(ctx.catalog)
    if not rows:
        st.info("Add aggregate metrics before using Chat With Data.")
        _chat_settings_editor(
            ctx,
            chat_config,
            save_slot=save_slot,
            draft_slot=draft_slot,
        )
        return
    st.dataframe(rows, hide_index=True, width="stretch", height=420)
    if not ctx.validation.ok:
        st.warning("Resolve catalog validation issues before relying on chat answers.")
    _chat_settings_editor(
        ctx,
        chat_config,
        save_slot=save_slot,
        draft_slot=draft_slot,
    )


def _chat_settings_editor(
    ctx: ValueStreamContext,
    chat_config: Mapping[str, Any],
    *,
    save_slot: Any,
    draft_slot: Any,
) -> None:
    agent_prompt = str(chat_config.get("agent_prompt") or DEFAULT_CHAT_AGENT_PROMPT)
    metric_descriptions = {
        str(key): str(value)
        for key, value in dict(chat_config.get("metric_descriptions") or {}).items()
    }
    dataset_descriptions = {
        str(key): str(value)
        for key, value in dict(chat_config.get("dataset_descriptions") or {}).items()
    }
    opened_hash = _opened_form_hash("builder_chat_agent_prompt", chat_config)
    st.session_state.setdefault("builder_chat_agent_prompt", agent_prompt)

    with components.bordered_panel(
        "Chat Prompt",
        "Edit chat-only guidance sent to the LLM planner. Governed query rules still apply.",
    ):
        edited_prompt = st.text_area(
            "Agent Prompt",
            key="builder_chat_agent_prompt",
            height=220,
            help=config_help.field_help("chat.agent_prompt"),
        )
        st.caption(
            "Use this for business context and terminology. It does not allow raw rows, SQL, "
            "Python execution, or arbitrary chart code."
        )

    dataset_rows = _chat_description_rows(
        [(source.id, "Dataset") for source in ctx.catalog.pipelines.sources],
        dataset_descriptions,
    )
    metric_keys = [
        *[(processor.id, "Processor") for processor in ctx.catalog.processors.processors],
        *[(name, "Metric") for name in sorted(ctx.catalog.metrics.metrics, key=str.casefold)],
    ]
    metric_rows = _chat_description_rows(metric_keys, metric_descriptions)

    with components.bordered_panel(
        "Chat Descriptions",
        "Correct dataset, processor, and metric descriptions for LLM planning only.",
    ):
        edited_dataset_rows = st.data_editor(
            dataset_rows,
            num_rows="dynamic",
            hide_index=True,
            width="stretch",
            key="builder_chat_dataset_descriptions",
            column_config={
                "Type": st.column_config.TextColumn(
                    "Type",
                    disabled=True,
                    width="small",
                    help=config_help.field_help("chat.description_type"),
                ),
                "Key": st.column_config.TextColumn(
                    "Key", width="medium", help=config_help.field_help("chat.description_key")
                ),
                "Description": st.column_config.TextColumn(
                    "Description",
                    width="large",
                    help=config_help.field_help("chat.description"),
                ),
            },
        )
        edited_metric_rows = st.data_editor(
            metric_rows,
            num_rows="dynamic",
            hide_index=True,
            width="stretch",
            key="builder_chat_metric_descriptions",
            column_config={
                "Type": st.column_config.TextColumn(
                    "Type",
                    disabled=True,
                    width="small",
                    help=config_help.field_help("chat.description_type"),
                ),
                "Key": st.column_config.TextColumn(
                    "Key", width="medium", help=config_help.field_help("chat.description_key")
                ),
                "Description": st.column_config.TextColumn(
                    "Description",
                    width="large",
                    help=config_help.field_help("chat.description"),
                ),
            },
        )

    proposed_chat_config: dict[str, Any] = {
        "agent_prompt": edited_prompt,
        "dataset_descriptions": _chat_description_map(edited_dataset_rows),
        "metric_descriptions": _chat_description_map(edited_metric_rows),
    }
    baseline_chat_config = {
        "agent_prompt": agent_prompt,
        "dataset_descriptions": dataset_descriptions,
        "metric_descriptions": metric_descriptions,
    }
    draft_status = builder.builder_draft_status(
        "chat:guidance",
        baseline_chat_config,
        proposed_chat_config,
    )
    if _render_editor_primary_action(
        save_slot=save_slot,
        draft_slot=draft_slot,
        status=draft_status,
        valid=True,
        opened_hash=opened_hash,
        widget_prefixes=("builder_chat_",),
        help_text="Apply Chat With Data guidance to the active workspace.",
    ):
        try:
            with builder.catalog_transaction(ctx.workspace):
                _, current_chat = load_chat_with_data_config(ctx.workspace)
                builder.require_unchanged("Chat guidance", current_chat, draft_status.baseline_hash)
                write_chat_with_data_config(
                    ctx.workspace,
                    agent_prompt=edited_prompt,
                    dataset_descriptions=proposed_chat_config["dataset_descriptions"],
                    metric_descriptions=proposed_chat_config["metric_descriptions"],
                )
            _complete_builder_apply(
                status=draft_status,
                scope="chat",
                widget_prefixes=("builder_chat_",),
                label="Chat guidance",
                message="Chat guidance applied to the workspace.",
            )
        except Exception as exc:  # pragma: no cover - Streamlit display path
            _record_builder_apply_failed(exc)
            logger.exception("Failed to write Chat With Data guidance")
            _render_apply_failure(exc)


@st.fragment()
def _settings_builder(ctx: ValueStreamContext, save_slot: Any, draft_slot: Any) -> None:
    _claim_fragment_action_slots(save_slot, draft_slot)
    defaults = ctx.catalog.pipelines.defaults
    calendar = defaults.calendar
    known_grains = ["Day", "Week", "Month", "Quarter", "Year", "Summary"]
    grain_options = builder.dedupe([*known_grains, *calendar.grains])
    baseline_settings = builder.workspace_settings_payload(ctx.catalog)
    opened_hash = _opened_form_hash("builder_settings_workspace", baseline_settings)
    # Restored drafts already own their widget values. Seed defaults only once.
    st.session_state.setdefault("builder_settings_workspace", ctx.catalog.pipelines.workspace)
    st.session_state.setdefault("builder_settings_time_zone", defaults.time_zone)
    st.session_state.setdefault("builder_settings_calendar_grains", list(calendar.grains))
    st.session_state.setdefault("builder_settings_week_start", calendar.week_start)
    with components.bordered_panel(
        "Workspace Defaults",
        "Edit shared defaults used by source processing and generated reports.",
    ):
        workspace_name = st.text_input(
            "Workspace Name",
            key="builder_settings_workspace",
            help=config_help.field_help("workspace.name"),
        )
        time_zone = st.text_input(
            "Time Zone",
            key="builder_settings_time_zone",
            help=config_help.field_help("workspace.time_zone"),
        )
        selected_grains = st.multiselect(
            "Calendar Grains",
            grain_options,
            key="builder_settings_calendar_grains",
            help=config_help.field_help("workspace.calendar_grains"),
        )
        week_start = st.selectbox(
            "Week Start",
            ["monday", "sunday"],
            key="builder_settings_week_start",
            help=config_help.field_help("workspace.week_start"),
        )

    theme_text = yaml.safe_dump(ctx.catalog.dashboards.theme, sort_keys=False)
    st.session_state.setdefault("builder_settings_theme_yaml", theme_text)
    theme: dict[str, Any] = {}
    theme_error: str | None = None
    with st.expander("Technical details · Dashboard theme YAML", expanded=False):
        st.caption("Edit permissive Plotly/dashboard theme tokens stored in dashboards.yaml.")
        raw_theme = st.text_area(
            "Theme YAML",
            key="builder_settings_theme_yaml",
            height=220,
            help=config_help.field_help("workspace.theme_yaml"),
        )
        try:
            parsed = yaml.safe_load(raw_theme) or {}
            if not isinstance(parsed, dict):
                raise ValueError("theme must be a YAML mapping")
            theme = parsed
        except Exception as exc:
            logger.exception("Failed to parse builder dashboard theme YAML")
            theme_error = str(exc)
            st.warning(theme_error)

    st.caption("These values remain a session draft until you apply them to the workspace.")
    if not selected_grains:
        st.warning("Select at least one calendar grain.")
    proposed_settings = {
        "workspace_name": workspace_name,
        "time_zone": time_zone,
        "calendar_grains": selected_grains,
        "week_start": week_start,
        "dashboard_theme": theme,
    }
    draft_status = builder.builder_draft_status(
        "settings:workspace",
        baseline_settings,
        proposed_settings,
    )
    if _render_editor_primary_action(
        save_slot=save_slot,
        draft_slot=draft_slot,
        status=draft_status,
        opened_hash=opened_hash,
        valid=not theme_error and bool(selected_grains),
        invalid_reason="Correct Theme YAML." if theme_error else "Select at least one time grain.",
        widget_prefixes=("builder_settings_",),
        help_text=(
            "Validate and apply workspace defaults and dashboard theme. Data Load remains "
            "a separate action."
        ),
    ):
        try:
            with builder.validated_catalog_transaction(
                ctx.workspace, source_columns_by_id=_observed_source_columns()
            ):
                builder.require_unchanged(
                    "Workspace settings",
                    builder.workspace_settings_payload(load(ctx.workspace)),
                    draft_status.baseline_hash,
                )
                builder.write_workspace_settings(
                    ctx.workspace,
                    workspace_name=workspace_name,
                    time_zone=time_zone,
                    calendar_grains=selected_grains,
                    week_start=week_start,
                    dashboard_theme=theme,
                )
            _complete_builder_apply(
                status=draft_status,
                scope="workspace_settings",
                label="Workspace settings",
                source_ids=[source.id for source in ctx.catalog.pipelines.sources],
                widget_prefixes=("builder_settings_",),
                message="Workspace settings applied. Use Data Load to refresh affected sources.",
            )
        except Exception as exc:  # pragma: no cover - Streamlit display path
            _record_builder_apply_failed(exc)
            logger.exception("Failed to write workspace settings")
            _render_apply_failure(exc)


# Draft links change the whole page. A fragment-only rerun would leave Export visible.
def _export_current_workspace(ctx: ValueStreamContext, save_slot: Any) -> None:
    pending = len(st.session_state.get(builder.BUILDER_DRAFTS_KEY, {}))
    if pending:
        save_slot.warning(f"{pending} unapplied {'draft' if pending == 1 else 'drafts'} excluded")
    elif ctx.validation.ok:
        save_slot.success("Workspace current", icon=":material/check_circle:")
    if st.session_state.get(BUILDER_LAST_OUTCOME_KEY):
        st.write("### What happens next")
        _render_outcome_handoff(ctx)
    filenames = [
        "pipelines.yaml",
        "processors.yaml",
        "metrics.yaml",
        "dashboards.yaml",
    ]
    file_text: dict[str, str] = {}
    for filename in filenames:
        path = ctx.workspace / "catalog" / filename
        if path.exists():
            file_text[filename] = path.read_text(encoding="utf-8")

    st.write("### Download catalog files")
    st.caption("Downloads include only applied changes.")
    _render_draft_links(ctx)
    download_cols = st.columns(2)
    for index, filename in enumerate(filenames):
        with download_cols[index % 2]:
            if filename in file_text:
                st.download_button(
                    f"Download {filename}",
                    data=file_text[filename],
                    file_name=filename,
                    mime="text/yaml",
                    key=f"builder_download_{filename}",
                    on_click="ignore",
                    width="stretch",
                )
            else:
                st.warning(f"{filename} does not exist.")

    st.write("### Current workspace validation")
    _begin_source_inspection_scope()
    _render_validation_sample_panel(ctx)
    validation = _builder_catalog_validation(ctx)
    components.render_validation_summary(validation.issues, ok=validation.ok)

    st.write("### Technical details")
    st.caption("File previews are collapsed so large catalogs do not bury the actions above.")
    for filename in filenames:
        with st.expander(filename, expanded=False):
            if filename in file_text:
                st.code(file_text[filename], language="yaml")
            else:
                st.warning(f"{filename} does not exist.")


def _metric_mode_options(metric_names: list[str]) -> list[str]:
    if metric_names:
        return [METRIC_ACTION_CREATE, METRIC_ACTION_EDIT]
    return [METRIC_ACTION_CREATE]


def _queue_metric_refresh(
    session_state: MutableMapping[str, Any] | SessionStateProxy,
    *,
    metric_id: str,
    metric_def: Mapping[str, Any],
    message: str,
    issues: list[str],
    materialization: recipe_library.RecipeMaterializationPlan | None = None,
) -> None:
    """Queue a full-catalog refresh and open the written metric afterwards."""
    session_state["builder_metric_pending_refresh"] = {
        "metric_id": metric_id,
        "processor": str(metric_def.get("processor", "") or ""),
        "kind": str(metric_def.get("kind", "") or ""),
        "message": message,
        "issues": list(issues),
        "materialization": asdict(materialization) if materialization else None,
    }


def _consume_pending_metric_refresh(
    session_state: MutableMapping[str, Any] | SessionStateProxy,
    metric_defs_by_name: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Restore the editor selection after a write-triggered full app rerun."""
    raw = session_state.pop("builder_metric_pending_refresh", None)
    if not isinstance(raw, Mapping):
        return {}
    feedback = dict(raw)
    metric_id = str(feedback.get("metric_id", "") or "")
    metric_def = metric_defs_by_name.get(metric_id)
    if metric_def is None:
        return feedback
    source = str(metric_def.get("processor", feedback.get("processor", "")) or "")
    kind = str(metric_def.get("kind", feedback.get("kind", "")) or "")
    session_state["builder_metric_mode"] = METRIC_ACTION_EDIT
    session_state["builder_metric_selected_id"] = metric_id
    session_state[METRIC_EDIT_SELECTOR_KEY] = metric_id
    if source:
        session_state[METRIC_EDIT_PROCESSOR_KEY] = source
    if source and kind:
        session_state[METRIC_EDIT_KIND_KEY] = kind
        session_state[f"builder_metric_kind_edit_{source}"] = kind
        session_state[f"builder_metric_select_{source}_{kind}"] = metric_id
    return feedback


def _render_metric_write_feedback(feedback: Mapping[str, Any]) -> None:
    message = str(feedback.get("message", "") or "Metric written.")
    issues = feedback.get("issues", [])
    issue_lines = [str(issue) for issue in issues] if isinstance(issues, list) else []
    if issue_lines:
        st.warning(f"{message} The catalog still needs attention.")
        st.code("\n".join(issue_lines), language="text")
    materialization = feedback.get("materialization")
    if not isinstance(materialization, Mapping):
        return
    source_id = str(materialization.get("source_id", "") or "")
    state_names = [str(value) for value in materialization.get("state_names", []) if str(value)]
    state_text = ", ".join(f"`{name}`" for name in state_names)
    st.warning(
        f"Metric configuration is complete, but {state_text or 'its new aggregate state'} "
        f"is not materialized yet. Run source `{source_id}` before using the metric in "
        "reports."
    )
    current_hash = str(materialization.get("current_computation_hash", "") or "")
    proposed_hash = str(materialization.get("proposed_computation_hash", "") or "")
    if current_hash and proposed_hash:
        st.caption(f"Processor computation hash: `{current_hash[:12]}` → `{proposed_hash[:12]}`.")


def _processor_choice_label(value: str, processors_by_id: dict[str, model.Processor]) -> str:
    if not value:
        return "Select processor"
    processor = processors_by_id[value]
    return _processor_choice_label_human(processor)


def _artifact_choice_label(
    artifact_id: str,
    description: str,
    kind: str,
    *,
    technical_first: bool,
) -> str:
    """Format artifact identity consistently for editing or recognition tasks."""

    human_label = _concise_artifact_label(description, artifact_id)
    kind_label = humanize_identifier(kind)
    if technical_first:
        return f"{artifact_id} — {human_label} · {kind_label}"
    return f"{human_label} — {artifact_id} · {kind_label}"


def _concise_artifact_label(description: str, artifact_id: str, *, limit: int = 64) -> str:
    text = " ".join(description.split()).strip()
    if not text:
        return humanize_identifier(artifact_id)
    sentence_breaks = [
        index + 1 for marker in (". ", "! ", "? ") if (index := text.find(marker)) >= 0
    ]
    if sentence_breaks:
        text = text[: min(sentence_breaks)]
    text = text.rstrip(" .!?")
    if len(text) <= limit:
        return text
    shortened = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" .,:;")
    return f"{shortened or text[: limit - 1]}…"


def _source_choice_label_edit(source: model.Source) -> str:
    """Lead with the operative source ID in an editing selector."""

    return _artifact_choice_label(
        source.id,
        source.description,
        source.reader.kind,
        technical_first=True,
    )


def _source_choice_label_human(source: model.Source) -> str:
    """Lead with the source title in review and recognition selectors."""

    return _artifact_choice_label(
        source.id,
        source.description,
        source.reader.kind,
        technical_first=False,
    )


def _processor_choice_label_edit(processor: model.Processor) -> str:
    """Lead with the operative processor ID in an editing selector."""

    return _artifact_choice_label(
        processor.id,
        processor.description,
        processor.kind,
        technical_first=True,
    )


def _processor_choice_label_human(processor: model.Processor) -> str:
    """Lead with the processor title in review and recognition selectors."""

    return _artifact_choice_label(
        processor.id,
        processor.description,
        processor.kind,
        technical_first=False,
    )


def _metric_processors_for_definitions(
    processors: list[model.Processor],
    metric_defs_by_name: Mapping[str, Mapping[str, Any]],
) -> list[model.Processor]:
    metric_sources = {
        str(metric_def.get("processor", "") or "") for metric_def in metric_defs_by_name.values()
    }
    return [processor for processor in processors if processor.id in metric_sources]


def _metric_edit_source_kind(
    metric_defs_by_name: Mapping[str, Mapping[str, Any]], metric_name: str
) -> tuple[str, str]:
    metric_def = metric_defs_by_name[metric_name]
    return (
        str(metric_def.get("processor", "") or ""),
        str(metric_def.get("kind", "") or ""),
    )


def _metric_edit_choice_for_filters(
    metric_defs_by_name: Mapping[str, Mapping[str, Any]],
    valid_processors: set[str],
    fallback_metric: str,
    selected_metric: str,
    *,
    source: str,
    kind: str,
) -> tuple[str, str, str]:
    if source not in valid_processors:
        source = ""
    if not source and selected_metric in metric_defs_by_name:
        candidate_source, _ = _metric_edit_source_kind(metric_defs_by_name, selected_metric)
        if candidate_source in valid_processors:
            source = candidate_source
    if not source:
        source, _ = _metric_edit_source_kind(metric_defs_by_name, fallback_metric)
    kinds = _metric_kinds_for_source(metric_defs_by_name, source)
    if kind not in kinds:
        kind = kinds[0]
    matching_metrics = _metric_names_for_source_kind(metric_defs_by_name, source, kind)
    if selected_metric not in matching_metrics:
        selected_metric = matching_metrics[0]
    return selected_metric, source, kind


def _sync_metric_edit_controls(
    session_state: MutableMapping[str, Any] | SessionStateProxy,
    metric_defs_by_name: Mapping[str, Mapping[str, Any]],
    processor_ids: list[str],
) -> list[str]:
    """Keep the metric-first selector and its processor/kind filters in sync."""

    valid_processors = set(processor_ids)
    editable_metric_names = sorted(
        [
            name
            for name, metric_def in metric_defs_by_name.items()
            if str(metric_def.get("kind", "") or "")
        ],
        key=lambda name: (
            _metric_choice_label_from_definition(name, metric_defs_by_name[name]).casefold(),
            name.casefold(),
        ),
    )
    if not editable_metric_names:
        return []

    trigger = str(session_state.pop(METRIC_EDIT_SYNC_KEY, "") or "")
    selected_metric = str(
        session_state.get(METRIC_EDIT_SELECTOR_KEY)
        or session_state.get("builder_metric_selected_id")
        or ""
    )
    source = str(session_state.get(METRIC_EDIT_PROCESSOR_KEY, "") or "")
    kind = str(session_state.get(METRIC_EDIT_KIND_KEY, "") or "")

    if trigger == "metric" and selected_metric in editable_metric_names:
        source, kind = _metric_edit_source_kind(metric_defs_by_name, selected_metric)
    elif trigger in {"processor", "kind"}:
        selected_metric, source, kind = _metric_edit_choice_for_filters(
            metric_defs_by_name,
            valid_processors,
            editable_metric_names[0],
            selected_metric,
            source=source,
            kind=kind,
        )
    elif selected_metric in editable_metric_names:
        source, kind = _metric_edit_source_kind(metric_defs_by_name, selected_metric)
    elif source in valid_processors:
        selected_metric, source, kind = _metric_edit_choice_for_filters(
            metric_defs_by_name,
            valid_processors,
            editable_metric_names[0],
            selected_metric,
            source=source,
            kind=kind,
        )
    else:
        selected_metric = editable_metric_names[0]
        source, kind = _metric_edit_source_kind(metric_defs_by_name, selected_metric)

    session_state[METRIC_EDIT_SELECTOR_KEY] = selected_metric
    session_state["builder_metric_selected_id"] = selected_metric
    session_state[METRIC_EDIT_PROCESSOR_KEY] = source
    session_state[METRIC_EDIT_KIND_KEY] = kind
    return editable_metric_names


def _metric_kinds_for_source(
    metric_defs_by_name: Mapping[str, Mapping[str, Any]], source: str
) -> list[str]:
    kinds = [
        str(metric_def.get("kind", "") or "")
        for metric_def in metric_defs_by_name.values()
        if metric_def.get("processor") == source
    ]
    return sorted(builder.dedupe([kind for kind in kinds if kind]), key=builder.metric_kind_label)


def _metric_names_for_source_kind(
    metric_defs_by_name: Mapping[str, Mapping[str, Any]], source: str, kind: str
) -> list[str]:
    return sorted(
        [
            name
            for name, metric_def in metric_defs_by_name.items()
            if metric_def.get("processor") == source and metric_def.get("kind") == kind
        ],
        key=str.casefold,
    )


def _dashboard_choice_label(value: str, dashboards_by_id: dict[str, model.Dashboard]) -> str:
    if value == NEW_DASHBOARD_KEY:
        return "New dashboard"
    dashboard = dashboards_by_id[value]
    return f"{dashboard.title} ({dashboard.id})" if dashboard.title else dashboard.id


def _page_choice_label(value: str, pages_by_id: dict[str, model.DashboardPage]) -> str:
    if value == NEW_PAGE_KEY:
        return "New page"
    page = pages_by_id[value]
    return f"{page.title} ({page.id})" if page.title else page.id


def _metric_option_labels(catalog: model.Catalog) -> dict[str, str]:
    """Qualify duplicate display names once per selector, including case variants."""
    labels = {name: _metric_choice_label(catalog, name) for name in catalog.metrics.metrics}
    counts = Counter(label.casefold() for label in labels.values())
    return {
        name: f"{label} · {name}" if counts[label.casefold()] > 1 else label
        for name, label in labels.items()
    }


def _metric_choice_label(catalog: model.Catalog, metric_name: str) -> str:
    metric = catalog.metrics.metrics.get(metric_name)
    if metric is None:
        return metric_name
    return _metric_choice_label_from_definition(metric_name, builder.metric_to_dict(metric))


def _metric_choice_label_from_definition(
    metric_name: str,
    metric_def: Mapping[str, Any],
) -> str:
    source = str(metric_def.get("processor", "") or "unknown")
    kind = str(metric_def.get("kind", "") or "unknown")
    display = metric_def.get("display")
    display_label = str(display.get("label", "") or "") if isinstance(display, dict) else ""
    label = display_label or humanize_identifier(metric_name)
    return f"{humanize_identifier(source)} · {label} · {builder.metric_kind_label(kind)}"


def _metric_review_summary(
    metric_name: str,
    metric_def: Mapping[str, Any],
) -> MetricReviewSummary:
    """Build the plain-language review model used by the metric editor."""

    processor_id = str(metric_def.get("processor", "") or "unknown")
    kind = str(metric_def.get("kind", "") or "unknown")
    display = metric_def.get("display")
    display_def = display if isinstance(display, Mapping) else {}
    label = str(display_def.get("label", "") or "") or humanize_identifier(metric_name)
    description = str(metric_def.get("description", "") or "").strip()
    if not description:
        description = (
            f"{label} is calculated from persisted aggregate inputs owned by the "
            f"{humanize_identifier(processor_id)} processor."
        )
    formula, formula_note = _metric_review_calculation(metric_def)
    formula_latex = _metric_review_latex(metric_def)
    inputs = _metric_review_inputs(metric_def)
    aggregate_basis = _metric_review_aggregate_basis(metric_def)
    presentation_parts = list(
        dict.fromkeys(
            [
                humanize_identifier(str(value))
                for value in (
                    display_def.get("unit"),
                    display_def.get("value_format"),
                    display_def.get("direction"),
                )
                if value and str(value) != "neutral"
            ]
        )
    )
    return MetricReviewSummary(
        label=label,
        processor=humanize_identifier(processor_id),
        kind=builder.metric_kind_label(kind),
        description=description,
        formula=formula,
        formula_latex=formula_latex,
        formula_note=formula_note,
        inputs=inputs,
        aggregate_basis=aggregate_basis,
        presentation=" · ".join(presentation_parts) or "Default numeric presentation",
    )


def _metric_review_calculation(  # noqa: PLR0911, PLR0912
    metric_def: Mapping[str, Any],
) -> tuple[str, str]:
    """Return a compact formula and a plain-language interpretation."""

    kind = str(metric_def.get("kind", "") or "")
    if kind == "formula":
        expression = metric_def.get("expression")
        formula = _metric_expression_formula(expression)
        if isinstance(expression, Mapping) and set(expression) == {"col"}:
            note = "Uses this persisted aggregate state directly."
        elif isinstance(expression, Mapping) and expression.get("op") == "safe_div":
            note = "Divides the numerator by the denominator; returns 0 when it is zero."
        else:
            note = "Evaluates this closed expression after its aggregate states are merged."
        return formula, note
    if kind == "approx_distinct_count":
        state = _review_name(metric_def.get("state"))
        return f"ApproxDistinct({state})", "Estimates unique values from one mergeable sketch."
    if kind == "topk_items":
        state = _review_name(metric_def.get("state"))
        limit = int(metric_def.get("limit", 10) or 10)
        return f"TopK({state}, {limit})", "Returns the most frequent items from the Top-K state."
    if kind == "distribution":
        state = _review_name(metric_def.get("state"))
        return f"Distribution({state})", "Reconstructs a queryable distribution from its digest."
    if kind == "quantile":
        state = _review_name(metric_def.get("state"))
        quantile = float(metric_def.get("quantile", 0.5) or 0.0)
        return (
            f"Quantile({state}, {quantile:g})",
            "Reads the selected percentile from the persisted distribution digest.",
        )
    if kind == "variant_compare":
        test = _review_name(metric_def.get("test_role"))
        control = _review_name(metric_def.get("control_role"))
        return (
            f"Rate({test}) - Rate({control})",
            "Compares test and control rates and derives lift, uncertainty, and significance.",
        )
    if kind == "curve_from_digests":
        output = str(metric_def.get("output", "roc_auc") or "roc_auc")
        positive = _review_name(metric_def.get("positive_state"))
        negative = _review_name(metric_def.get("negative_state"))
        return (
            f"{humanize_identifier(output)}({positive}, {negative})",
            "Compares positive and negative score distributions.",
        )
    if kind == "calibration_from_digests":
        positive = _review_name(metric_def.get("positive_state"))
        negative = _review_name(metric_def.get("negative_state"))
        return (
            f"Calibration({positive}, {negative})",
            "Builds observed-versus-predicted calibration from outcome-conditioned digests.",
        )
    if kind == "contingency_test":
        tests = ", ".join(map(str, metric_def.get("tests", []) or [])) or "configured tests"
        variant = _review_name(metric_def.get("variant_column"))
        return (
            f"Contingency({variant}; {tests})",
            "Tests whether outcome counts differ across the configured variants.",
        )
    if kind == "proportion_test":
        test = _review_name(metric_def.get("test_role"))
        control = _review_name(metric_def.get("control_role"))
        return (
            f"Rate({test}) - Rate({control})",
            "Runs a two-proportion comparison over positive and negative outcome counts.",
        )
    if kind == "lifecycle_summary":
        return (
            "Lifecycle(customers, holdings, value, first purchase, last purchase)",
            "Combines mergeable lifecycle states into customer and RFM outputs.",
        )
    if kind == "set_op":
        symbols = {"union": " UNION ", "intersection": " INTERSECT ", "minus": " MINUS "}
        operation = str(metric_def.get("operation", "union") or "union")
        operands = [
            _review_name(operand.get("state"))
            for operand in metric_def.get("operands", []) or []
            if isinstance(operand, Mapping)
        ]
        return (
            symbols.get(operation, " UNION ").join(operands) or humanize_identifier(operation),
            "Applies the configured set operation to mergeable Theta states.",
        )
    if kind == "funnel_dropoff":
        start = _review_name(metric_def.get("from_state"))
        end = _review_name(metric_def.get("to_state"))
        if metric_def.get("output", "rate") == "count":
            return f"{start} - {end}", "Returns the number lost between the two funnel stages."
        return (
            f"({start} - {end}) / {start}",
            "Returns the share lost between the two funnel stages.",
        )
    return humanize_identifier(kind or "Configured calculation"), builder.metric_kind_help(kind)


def _metric_expression_formula(  # noqa: PLR0911, PLR0912
    value: Any,
    *,
    depth: int = 0,
) -> str:
    """Format the closed expression AST as compact business-readable notation."""

    if depth > 12:
        return "…"
    if not isinstance(value, Mapping):
        return _review_literal(value)
    if "col" in value:
        return _review_name(value.get("col"))
    if "lit" in value:
        return _review_literal(value.get("lit"))
    if "param" in value:
        return _review_name(value.get("param"))
    if "polars" in value:
        return "Advanced expression"

    op = str(value.get("op", "") or "")
    if op == "safe_div":
        numerator = _metric_formula_operand(value.get("num"), depth=depth + 1)
        denominator = _metric_formula_operand(value.get("den"), depth=depth + 1)
        return f"{numerator} / {denominator}"
    args = value.get("args")
    if isinstance(args, list):
        symbols = {
            "add": " + ",
            "sub": " - ",
            "mul": " * ",
            "div": " / ",
            "and": " AND ",
            "or": " OR ",
            "eq": " = ",
            "ne": " ≠ ",
            "lt": " < ",
            "le": " ≤ ",
            "gt": " > ",
            "ge": " ≥ ",
        }
        rendered = [_metric_expression_formula(arg, depth=depth + 1) for arg in args]
        if op in symbols:
            return symbols[op].join(rendered)
        return f"{humanize_identifier(op)}({', '.join(rendered)})"
    if "column" in value and "value" in value:
        symbols = {"eq": "=", "ne": "≠", "lt": "<", "le": "≤", "gt": ">", "ge": "≥"}
        return (
            f"{_review_name(value.get('column'))} {symbols.get(op, op)} "
            f"{_review_literal(value.get('value'))}"
        )
    if "arg" in value:
        argument = _metric_expression_formula(value.get("arg"), depth=depth + 1)
        if op == "neg":
            return f"-{argument}"
        if op == "not":
            return f"NOT {argument}"
        return f"{humanize_identifier(op)}({argument})"
    return humanize_identifier(op or "Configured expression")


def _metric_formula_operand(value: Any, *, depth: int) -> str:
    rendered = _metric_expression_formula(value, depth=depth)
    return f"({rendered})" if isinstance(value, Mapping) and "op" in value else rendered


def _metric_review_inputs(metric_def: Mapping[str, Any]) -> tuple[str, ...]:
    inputs: list[str] = []

    def collect(value: Any, key: str = "") -> None:
        if isinstance(value, Mapping):
            for child_key, child in value.items():
                if isinstance(child, str) and (
                    child_key in {"col", "state"} or child_key.endswith("_state")
                ):
                    inputs.append(_review_name(child))
                else:
                    collect(child, child_key)
        elif isinstance(value, list):
            for child in value:
                collect(child, key)

    collect(metric_def)
    return tuple(dict.fromkeys(inputs))


def _metric_review_markdown(summary: MetricReviewSummary) -> str:
    """Compose one explanatory Markdown block with an inline LaTeX formula."""

    lines = [
        f"- **Calculation**: ${summary.formula_latex}$. {summary.formula_note}",
    ]
    if summary.inputs:
        inputs = ", ".join(f"`{value}`" for value in summary.inputs)
        lines.append(f"- **Inputs**: {inputs}.")
    lines.append(f"- **Aggregate basis**: {summary.aggregate_basis}")
    lines.append(f"- **Presentation**: {summary.presentation}.")
    return "\n".join(lines)


def _metric_review_aggregate_basis(metric_def: Mapping[str, Any]) -> str:
    """Explain which metric families the underlying aggregate states support."""

    kind = str(metric_def.get("kind", "") or "")
    digest_distribution = (
        "t-digest or KLL sketches support full-distribution and percentile metrics."
    )
    digest_outcomes = (
        "Paired outcome-conditioned digest sketches support ROC AUC, average-precision, "
        "and calibration metrics."
    )
    outcome_counts = (
        "Positive and negative count states support rate, uplift, and significance "
        "metrics across variants."
    )
    notes = {
        "distribution": digest_distribution,
        "quantile": digest_distribution,
        "curve_from_digests": digest_outcomes,
        "calibration_from_digests": digest_outcomes,
        "approx_distinct_count": (
            "CPC, HLL, or Theta sketches support approximate-distinct metrics; Theta sketches "
            "also support set-operation metrics."
        ),
        "topk_items": "Top-K sketches support frequent-item ranking metrics.",
        "set_op": (
            "Theta sketches support approximate union, intersection, difference, and "
            "distinct-count metrics."
        ),
        "variant_compare": outcome_counts,
        "contingency_test": outcome_counts,
        "proportion_test": outcome_counts,
        "lifecycle_summary": (
            "Lifecycle aggregate states support RFM, lifetime-value, and customer-lifecycle "
            "metrics."
        ),
        "funnel_dropoff": (
            "Funnel stage count states support conversion and drop-off count or rate metrics."
        ),
        "formula": (
            "Scalar aggregate states support derived formula metrics such as rates and means."
        ),
    }
    return notes.get(
        kind,
        "Persisted aggregate states support this derived metric without retaining raw rows.",
    )


def _metric_review_latex(metric_def: Mapping[str, Any]) -> str:  # noqa: PLR0911, PLR0912
    """Return LaTeX notation suitable for Streamlit Markdown math rendering."""

    kind = str(metric_def.get("kind", "") or "")
    if kind == "formula":
        return _metric_expression_latex(metric_def.get("expression"))
    if kind == "approx_distinct_count":
        return _latex_call("ApproxDistinct", metric_def.get("state"))
    if kind == "topk_items":
        return _latex_call("TopK", metric_def.get("state"), metric_def.get("limit", 10))
    if kind == "distribution":
        return _latex_call("Distribution", metric_def.get("state"))
    if kind == "quantile":
        return _latex_call(
            "Quantile",
            metric_def.get("state"),
            metric_def.get("quantile", 0.5),
        )
    if kind in {"variant_compare", "proportion_test"}:
        test = _latex_rate(metric_def.get("test_role"))
        control = _latex_rate(metric_def.get("control_role"))
        return f"{test} - {control}"
    if kind == "curve_from_digests":
        return _latex_call(
            str(metric_def.get("output", "roc_auc") or "roc_auc"),
            metric_def.get("positive_state"),
            metric_def.get("negative_state"),
        )
    if kind == "calibration_from_digests":
        return _latex_call(
            "Calibration",
            metric_def.get("positive_state"),
            metric_def.get("negative_state"),
        )
    if kind == "contingency_test":
        tests = ", ".join(map(str, metric_def.get("tests", []) or [])) or "configured tests"
        return _latex_call("Contingency", metric_def.get("variant_column"), tests)
    if kind == "lifecycle_summary":
        return (
            r"\operatorname{Lifecycle}\left("
            r"\text{customers},\ \text{holdings},\ \text{value},\ "
            r"\text{first purchase},\ \text{last purchase}"
            r"\right)"
        )
    if kind == "set_op":
        symbols = {
            "union": r" \cup ",
            "intersection": r" \cap ",
            "minus": r" \setminus ",
        }
        operation = str(metric_def.get("operation", "union") or "union")
        operands = [
            _latex_text(operand.get("state"))
            for operand in metric_def.get("operands", []) or []
            if isinstance(operand, Mapping)
        ]
        return symbols.get(operation, r" \cup ").join(operands) or _latex_text(operation)
    if kind == "funnel_dropoff":
        start = _latex_text(metric_def.get("from_state"))
        end = _latex_text(metric_def.get("to_state"))
        difference = f"{start} - {end}"
        if metric_def.get("output", "rate") == "count":
            return difference
        return rf"\frac{{{difference}}}{{{start}}}"
    return _latex_text(kind or "Configured calculation")


def _metric_expression_latex(  # noqa: PLR0911, PLR0912
    value: Any,
    *,
    depth: int = 0,
) -> str:
    if depth > 12:
        return r"\ldots"
    if not isinstance(value, Mapping):
        return _latex_literal(value)
    if "col" in value:
        return _latex_text(value.get("col"))
    if "lit" in value:
        return _latex_literal(value.get("lit"))
    if "param" in value:
        return _latex_text(value.get("param"))
    if "polars" in value:
        return _latex_text("Advanced expression")

    op = str(value.get("op", "") or "")
    if op == "safe_div":
        numerator = _metric_expression_latex(value.get("num"), depth=depth + 1)
        denominator = _metric_expression_latex(value.get("den"), depth=depth + 1)
        return rf"\frac{{{numerator}}}{{{denominator}}}"
    args = value.get("args")
    if isinstance(args, list):
        symbols = {
            "add": " + ",
            "sub": " - ",
            "mul": r" \times ",
            "div": r" \div ",
            "and": r" \land ",
            "or": r" \lor ",
            "eq": " = ",
            "ne": r" \ne ",
            "lt": " < ",
            "le": r" \le ",
            "gt": " > ",
            "ge": r" \ge ",
        }
        rendered = [_metric_expression_latex(arg, depth=depth + 1) for arg in args]
        if op == "div" and len(rendered) == 2:
            return rf"\frac{{{rendered[0]}}}{{{rendered[1]}}}"
        if op in symbols:
            return symbols[op].join(rendered)
        return _latex_operator_call(op, rendered)
    if "column" in value and "value" in value:
        symbols = {
            "eq": "=",
            "ne": r"\ne",
            "lt": "<",
            "le": r"\le",
            "gt": ">",
            "ge": r"\ge",
        }
        return (
            f"{_latex_text(value.get('column'))} {symbols.get(op, op)} "
            f"{_latex_literal(value.get('value'))}"
        )
    if "arg" in value:
        argument = _metric_expression_latex(value.get("arg"), depth=depth + 1)
        if op == "neg":
            return f"-{argument}"
        if op == "not":
            return rf"\neg {argument}"
        return _latex_operator_call(op, [argument])
    return _latex_text(op or "Configured expression")


def _latex_call(name: str, *values: Any) -> str:
    return _latex_operator_call(
        name,
        [
            _latex_literal(value) if isinstance(value, int | float) else _latex_text(value)
            for value in values
        ],
    )


def _latex_rate(value: Any) -> str:
    return rf"\operatorname{{Rate}}\left({_latex_text(value)}\right)"


def _latex_operator_call(name: str, values: list[str]) -> str:
    operator = _latex_escape(humanize_identifier(str(name or "calculation")))
    return rf"\operatorname{{{operator}}}\left({', '.join(values)}\right)"


def _latex_text(value: Any) -> str:
    text = humanize_identifier(str(value or "Not configured"))
    return rf"\text{{{_latex_escape(text)}}}"


def _latex_literal(value: Any) -> str:
    if isinstance(value, str):
        return _latex_text(value)
    if value is None:
        return r"\mathrm{null}"
    if isinstance(value, bool):
        return rf"\mathrm{{{str(value).lower()}}}"
    return f"{value:g}" if isinstance(value, float) else str(value)


def _latex_escape(value: str) -> str:
    escaped = value.replace("\\", r"\backslash ")
    for source, replacement in (
        ("{", r"\{"),
        ("}", r"\}"),
        ("_", r"\_"),
        ("&", r"\&"),
        ("%", r"\%"),
        ("#", r"\#"),
        ("$", r"\$"),
    ):
        escaped = escaped.replace(source, replacement)
    return escaped


def _review_name(value: Any) -> str:
    return humanize_identifier(str(value or "Not configured"))


def _review_literal(value: Any) -> str:
    if isinstance(value, str):
        return f"“{value}”"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return str(value).lower()
    return f"{value:g}" if isinstance(value, float) else str(value)


def _digest_state_label(processor: model.Processor, state_name: str) -> str:
    spec = model.effective_processor_states(processor).get(state_name)
    if spec is None:
        return state_name
    source = str(
        getattr(spec, "source_column", None) or getattr(spec, "score_property", None) or ""
    )
    outcome = str(getattr(spec, "outcome", None) or "")
    details = ", ".join(item for item in (source, outcome) if item)
    return f"{state_name} ({details})" if details else state_name


def _show_validation_after_write(workspace: Path, success_message: str) -> None:
    ok, issues = builder.validate_workspace(workspace)
    if ok:
        st.toast(success_message, icon=":material/check:")
        st.success(f"{success_message} Catalog validates.")
    else:
        st.warning(f"{success_message} Catalog needs attention.")
        st.code("\n".join(issues), language="text")


def _source_field_options(
    ctx: ValueStreamContext,
    source: model.Source | None,
    *,
    rename_capitalize: bool | None = None,
    sample_columns: list[str] | None = None,
    include_processor_fields: bool = True,
) -> list[str]:
    if source is None:
        return []
    use_rename_capitalize = (
        _source_has_transform(source, "rename_capitalize")
        if rename_capitalize is None
        else rename_capitalize
    )
    fields: list[str] = []
    fields.extend(
        sample_columns
        if sample_columns is not None
        else _source_sample_columns(ctx, source, rename_capitalize=use_rename_capitalize)
    )
    if source.schema_.timestamp_column:
        fields.append(
            _rename_capitalize_field(source.schema_.timestamp_column, use_rename_capitalize)
        )
    fields.extend(_rename_capitalize_fields(source.schema_.natural_key, use_rename_capitalize))
    fields.extend(_rename_capitalize_fields(source.schema_.drop_columns, use_rename_capitalize))
    fields.extend(_rename_capitalize_fields(builder.source_defaults(source), use_rename_capitalize))
    for transform in source.transforms:
        if isinstance(transform, model.RenameCapitalize):
            continue
        if isinstance(transform, model.ParseDatetime):
            fields.extend(_rename_capitalize_fields(transform.columns, use_rename_capitalize))
        elif isinstance(transform, model.DeriveCalendar):
            fields.append(_rename_capitalize_field(transform.from_, use_rename_capitalize))
            fields.extend(transform.outputs)
        elif isinstance(transform, model.DeriveActionId):
            fields.extend(_rename_capitalize_fields(transform.parts, use_rename_capitalize))
            fields.append("ActionID")
        elif isinstance(transform, model.DeriveColumn):
            fields.append(transform.output)
        elif isinstance(transform, model.Cast | model.DropColumns):
            fields.extend(_rename_capitalize_fields(transform.columns, use_rename_capitalize))
        elif isinstance(transform, model.Coalesce):
            fields.extend(_rename_capitalize_fields(transform.columns, use_rename_capitalize))
            fields.append(transform.output)
    fields.extend(
        _processor_source_field_references(
            ctx,
            source.id,
            enabled=include_processor_fields,
        )
    )
    return sorted(
        builder.dedupe([str(field) for field in fields if field]),
        key=lambda field: (field.casefold(), field),
    )


def _processor_source_field_references(
    ctx: ValueStreamContext,
    source_id: str,
    *,
    enabled: bool,
) -> list[str]:
    if not enabled:
        return []
    fields: list[str] = []
    for processor in processors_for_source(ctx, source_id):
        fields.extend(processor.group_by)
        if processor.time and processor.time.column:
            fields.append(processor.time.column)
        fields.extend(dimension_profile.processor_field_references(processor))
    return fields


def _source_sample_columns(
    ctx: ValueStreamContext,
    source: model.Source,
    *,
    rename_capitalize: bool = False,
) -> list[str]:
    inspection = _source_inspection(ctx, source)
    columns = [name for name, _dtype in inspection.raw_schema]
    return _rename_capitalize_fields(columns, rename_capitalize)


def _source_profile_sample(
    ctx: ValueStreamContext,
    source: model.Source,
) -> pl.DataFrame | None:
    """Return an isolated copy of the shared bounded transformed sample."""

    sample = _source_inspection(ctx, source).sample
    return sample.clone() if sample is not None else None


def _begin_source_inspection_scope() -> None:
    """Reset per-fragment memoization while retaining bounded cache entries."""

    previous = st.session_state.get(BUILDER_SOURCE_INSPECTION_SCOPE_KEY)
    # The alert slot is reserved once per page render and reused by every
    # fragment, so resetting a fragment's memoization must not detach it.
    # Pending alerts reset with the scope: a fragment redraws the slot from
    # scratch, so carrying them over would duplicate messages already shown.
    slot = previous.get("alert_slot") if isinstance(previous, dict) else None
    region = previous.get("alert_region") if isinstance(previous, dict) else None
    keys = previous.get("alert_widget_keys") if isinstance(previous, dict) else None
    st.session_state[BUILDER_SOURCE_INSPECTION_SCOPE_KEY] = {
        "keys": {},
        "rendered_failures": set(),
        "alert_slot": slot,
        # The open region and the widget keys already drawn into it belong to
        # the current render pass, not to a fragment's memoization, so both
        # survive a scope reset. Dropping them would reopen the region and
        # erase alerts this pass already showed.
        "alert_region": region,
        "alert_widget_keys": keys if isinstance(keys, set) else set(),
    }


def _open_page_alert_region() -> None:
    """Reserve a slot at the top of the page for failures raised further down.

    Source inspection and apply both happen deep inside the step body, so their
    errors used to render below the controls that caused them — often past the
    fold. Reserving the slot up front lets those messages appear first while the
    code that detects them stays where it is.

    It must be ``st.empty()`` rather than ``st.container()``: the writers run
    inside fragments, and Streamlit only accepts a fragment write to an outside
    container when that container was itself written to during the full run.
    """

    scope = _source_inspection_scope()
    scope["alert_slot"] = st.empty()
    scope["alert_region"] = None
    scope["alert_widget_keys"] = set()
    scope["rendered_failures"] = set()


def _claim_page_alert_region() -> None:
    """Re-reserve the alert slot at the start of a fragment run."""

    scope = _source_inspection_scope()
    slot = scope.get("alert_slot")
    if slot is not None:
        slot.empty()
    # Filling the slot again would replace whatever this run already drew, so
    # the container is rebuilt lazily on the next alert instead.
    scope["alert_region"] = None
    scope["alert_widget_keys"] = set()


def _page_alert_region() -> Any:
    """Return the region alerts append into, or Streamlit itself as a fallback.

    The region is a container opened inside the reserved slot on first use and
    reused afterwards. Re-opening it per alert would replace the slot's whole
    contents, and re-drawing an already-registered widget key is a duplicate
    element error — so alerts append to one container instead.
    """

    scope = _source_inspection_scope()
    region = scope.get("alert_region")
    if region is not None:
        return region
    slot = scope.get("alert_slot")
    if slot is None:
        return st
    try:
        region = slot.container()
    except Exception:  # pragma: no cover - Streamlit display path
        logger.exception("Failed to open the reserved page alert region")
        return st
    scope["alert_region"] = region
    return region


def _emit_page_alert(message: str, *, retry: Mapping[str, Any] | None = None) -> None:
    """Append one failure to the top-of-page region, keeping earlier ones visible."""

    region = _page_alert_region()
    try:
        region.error(message)
        if retry:
            key = str(retry.get("key") or "")
            used = _source_inspection_scope().setdefault("alert_widget_keys", set())
            # A retry control is a widget: drawing the same key twice in one run
            # raises, and the already-visible button still works.
            if key and key not in used:
                used.add(key)
                region.button(**retry)
        return
    except Exception:  # pragma: no cover - Streamlit display path
        logger.exception("Failed to render a page alert in the reserved region")
    if region is not st:
        # Never swallow a failure: fall back to rendering it where it was raised.
        st.error(message)


def _source_inspection_scope() -> dict[str, Any]:
    raw = st.session_state.get(BUILDER_SOURCE_INSPECTION_SCOPE_KEY)
    if isinstance(raw, dict):
        return raw
    _begin_source_inspection_scope()
    scope: dict[str, Any] = st.session_state[BUILDER_SOURCE_INSPECTION_SCOPE_KEY]
    return scope


# Observed physical columns and optional create-source schema previews live
# outside the builder_* namespace so draft registry snapshots and JSON
# checkpoints never capture them.
VS_OBSERVED_SOURCE_COLUMNS_KEY = "vs_observed_source_columns"
VS_OBSERVED_SOURCE_KEYS = "vs_observed_source_keys"
VS_SOURCE_SAMPLE_SCHEMAS_KEY = "vs_source_sample_schemas"


def suggested_timestamp(fields: list[str]) -> str:
    by_name = {field.casefold(): field for field in fields}
    return next(
        (
            by_name[name]
            for name in ("outcometime", "outcomedate", "timestamp", "event_time", "date")
            if name in by_name
        ),
        "",
    )


def _render_source_sample_schema_step(
    ctx: ValueStreamContext,
    source: model.Source,
    candidate: model.Source,
    *,
    rename_capitalize: bool,
) -> list[str]:
    """Offer an explicit bounded inspection that seeds create-source field controls."""

    candidate_hash = config_canonical.config_hash(candidate)
    stored_by_source = st.session_state.get(VS_SOURCE_SAMPLE_SCHEMAS_KEY)
    if not isinstance(stored_by_source, dict):
        stored_by_source = {}
        st.session_state[VS_SOURCE_SAMPLE_SCHEMAS_KEY] = stored_by_source
    stored = stored_by_source.get(source.id)
    loaded_schema: list[list[str]] = []
    if (
        isinstance(stored, dict)
        and stored.get("source_hash") == candidate_hash
        and _sample_is_current(stored.get("inspection"), ctx.workspace)
    ):
        raw_schema = stored.get("raw_schema")
        if isinstance(raw_schema, list):
            loaded_schema = [
                [str(item[0]), str(item[1])]
                for item in raw_schema
                if isinstance(item, list) and len(item) == 2
            ]

    with components.bordered_panel(
        "Sample Schema (optional)",
        "Read one bounded matching sample to populate field controls before you apply the source.",
    ):
        st.caption(
            "This preview reads no more than the inspection limit. The editor keeps only field "
            "names and types in session state, and it does not ingest data."
        )
        load_label = "Reload sample" if loaded_schema else "Load sample"
        if st.button(
            load_label,
            icon=":material/database_search:",
            key=f"vs_source_load_sample_{source.id}",
        ):
            result = _source_inspection(ctx, candidate)
            if not result.error_kind and result.raw_schema:
                loaded_schema = [[name, dtype] for name, dtype in result.raw_schema]
                stored_by_source[source.id] = {
                    "source_hash": candidate_hash,
                    "inspection": result.key,
                    "raw_schema": loaded_schema,
                }
                if loaded_schema != (stored or {}).get("raw_schema"):
                    st.rerun()
            else:
                stored_by_source.pop(source.id, None)
                loaded_schema = []

        if loaded_schema:
            raw_columns = [name for name, _dtype in loaded_schema]
            effective_columns = _rename_capitalize_fields(raw_columns, rename_capitalize)
            preview = ", ".join(f"`{field}`" for field in effective_columns[:8])
            if len(effective_columns) > 8:
                preview = f"{preview}, +{len(effective_columns) - 8} more"
            st.success(
                f"Loaded {len(effective_columns)} fields from `{_source_path_pattern(candidate)}`."
            )
            st.caption(f"Available fields: {preview}")
            return raw_columns

        if isinstance(stored, dict) and stored.get("source_hash") != candidate_hash:
            st.info("Reader, Root, File Pattern, or grouping settings changed. Reload sample.")
        return []


def _record_observed_source_columns(source_id: str, result: SourceInspectionResult) -> None:
    """Remember one source's raw pre-transform columns for apply validation."""

    stored = st.session_state.setdefault(VS_OBSERVED_SOURCE_COLUMNS_KEY, {})
    identities = st.session_state.setdefault(VS_OBSERVED_SOURCE_KEYS, {})
    if result.error_kind or not result.raw_schema:
        stored.pop(source_id, None)
        identities.pop(source_id, None)
        return
    stored[source_id] = [name for name, _dtype in result.raw_schema]
    identities[source_id] = result.key


def _prune_observed_schemas(ctx: ValueStreamContext) -> None:
    """Forget observed schemas when the workspace or source definition changes."""
    identities = st.session_state.get(VS_OBSERVED_SOURCE_KEYS, {})
    if not identities:
        return
    sources = {source.id: source for source in ctx.catalog.pipelines.sources}
    workspace = str(ctx.workspace.resolve())
    for source_id, key in list(identities.items()):
        source = sources.get(source_id)
        if (
            source is not None
            and key.workspace == workspace
            and key.source_hash == config_canonical.config_hash(source)
        ):
            continue
        identities.pop(source_id)
        st.session_state.get(VS_OBSERVED_SOURCE_COLUMNS_KEY, {}).pop(source_id, None)


def _sample_is_current(key: SourceInspectionKey | None, workspace: Path | None = None) -> bool:
    if key is None or (workspace is not None and key.workspace != str(workspace.resolve())):
        return False
    try:
        for identity in key.files:
            stat = Path(identity.path).stat()
            if stat.st_size != identity.size or stat.st_mtime_ns != identity.modified_ns:
                return False
    except OSError:
        return False
    return True


def _observed_source_columns() -> dict[str, list[str]]:
    """Return observed physical columns for transform-aware apply validation.

    Only sources inspected in this session contribute; validation stays
    catalog-only conservative for sources without a bounded sample.
    """

    raw = st.session_state.get(VS_OBSERVED_SOURCE_COLUMNS_KEY)
    if not isinstance(raw, dict):
        return {}
    # A fragment can apply without a full Builder rerun after a file changes.
    identities = st.session_state.get(VS_OBSERVED_SOURCE_KEYS, {})
    for source_id, inspection in list(identities.items()):
        if not _sample_is_current(inspection):
            raw.pop(source_id, None)
            identities.pop(source_id, None)
    return {
        str(source_id): [str(column) for column in columns]
        for source_id, columns in raw.items()
        if isinstance(columns, list)
    }


def _source_columns_for_apply(
    ctx: ValueStreamContext,
    source_def: dict[str, Any],
) -> dict[str, list[str]]:
    """Inspect the current source draft and bind its raw schema to its draft ID."""

    candidate = model.Source.model_validate(source_def)
    result = _source_inspection(ctx, candidate)
    columns_by_id = _observed_source_columns()
    if result.error_kind or not result.raw_schema:
        columns_by_id.pop(candidate.id, None)
    else:
        columns_by_id[candidate.id] = [name for name, _dtype in result.raw_schema]
    return columns_by_id


def _source_inspection(
    ctx: ValueStreamContext,
    source: model.Source,
    *,
    limit: int = SOURCE_INSPECTION_SAMPLE_ROWS,
) -> SourceInspectionResult:
    """Discover once per fragment and reuse a bounded, identity-keyed inspection."""

    base_key = _source_inspection_base_key(ctx.workspace, source, limit)
    scope = _source_inspection_scope()
    scope_keys = scope.setdefault("keys", {})
    memoized_key = scope_keys.get(base_key)
    if isinstance(memoized_key, SourceInspectionKey):
        memoized = _cached_source_inspection(memoized_key)
        if memoized is not None:
            _record_observed_source_columns(source.id, memoized)
            _render_source_inspection_failure_once(source, memoized, scope)
            return memoized

    key, files, preparation_error = _prepare_source_inspection(
        ctx.workspace,
        source,
        limit,
    )
    scope_keys[base_key] = key
    cached = _cached_source_inspection(key)
    if cached is not None:
        cleanup_temporaries()
        _record_observed_source_columns(source.id, cached)
        _render_source_inspection_failure_once(source, cached, scope)
        return cached

    path_pattern = _source_path_pattern(source)
    with st.status(
        f"Inspecting source `{source.id}` · `{path_pattern}`",
        expanded=False,
    ) as status:
        result = _load_source_inspection(
            key,
            source,
            files,
            preparation_error=preparation_error,
        )
        if result.error_kind and status is not None:
            status.update(
                label=f"Source inspection needs attention · {source.id}",
                state="error",
            )
        elif status is not None:
            status.update(
                label=f"Source inspection ready · {source.id}",
                state="complete",
            )
    _cache_source_inspection(result)
    _record_observed_source_columns(source.id, result)
    _render_source_inspection_failure_once(source, result, scope)
    return result


def _source_inspection_base_key(
    workspace: str | Path,
    source: model.Source,
    limit: int,
) -> tuple[str, str, int]:
    return (
        str(Path(workspace).resolve()),
        config_canonical.config_hash(source),
        limit,
    )


def _prepare_source_inspection(
    workspace: str | Path,
    source: model.Source,
    limit: int,
) -> tuple[SourceInspectionKey, tuple[Path, ...], str | None]:
    workspace_key, source_hash, _limit = _source_inspection_base_key(workspace, source, limit)
    try:
        chunks = discover(workspace, source)
    except Exception:
        logger.exception("Failed to discover source for inspection: source=%s", source.id)
        return SourceInspectionKey(workspace_key, source_hash, (), limit), (), "discovery"
    if not chunks:
        return SourceInspectionKey(workspace_key, source_hash, (), limit), (), "no_files"
    files = tuple(chunks[0].files)
    try:
        identities = _source_file_identities(files)
    except Exception:
        logger.exception("Failed to identify source files for inspection: source=%s", source.id)
        return SourceInspectionKey(workspace_key, source_hash, (), limit), (), "file_identity"
    return SourceInspectionKey(workspace_key, source_hash, identities, limit), files, None


def _source_file_identities(paths: tuple[Path, ...]) -> tuple[SourceFileIdentity, ...]:
    identities: list[SourceFileIdentity] = []
    for path in paths:
        candidates = (
            sorted(item for item in path.rglob("*") if item.is_file()) if path.is_dir() else [path]
        )
        if not candidates:
            candidates = [path]
        for candidate in candidates:
            stat = candidate.stat()
            identities.append(
                SourceFileIdentity(
                    path=str(candidate.resolve()),
                    size=int(stat.st_size),
                    modified_ns=int(stat.st_mtime_ns),
                )
            )
    return tuple(identities)


def _load_source_inspection(
    key: SourceInspectionKey,
    source: model.Source,
    files: tuple[Path, ...],
    *,
    preparation_error: str | None,
) -> SourceInspectionResult:
    raw_frame: pl.LazyFrame | None = None
    try:
        if preparation_error:
            return SourceInspectionResult(key, (), None, preparation_error)
        raw_frame = read(source.reader, files)
        raw_schema = tuple((name, str(dtype)) for name, dtype in raw_frame.collect_schema().items())
        sample = apply_transforms(raw_frame, source).limit(key.limit).collect()
        return SourceInspectionResult(key, raw_schema, sample)
    except Exception:
        logger.exception("Failed to read bounded source inspection: source=%s", source.id)
        return SourceInspectionResult(key, (), None, "read")
    finally:
        raw_frame = None
        cleanup_temporaries()


def _cached_source_inspection(key: SourceInspectionKey) -> SourceInspectionResult | None:
    with _SOURCE_INSPECTION_CACHE_LOCK:
        result = _SOURCE_INSPECTION_CACHE.get(key)
        if result is not None:
            _SOURCE_INSPECTION_CACHE.move_to_end(key)
        return result


def _cache_source_inspection(result: SourceInspectionResult) -> None:
    with _SOURCE_INSPECTION_CACHE_LOCK:
        _SOURCE_INSPECTION_CACHE[result.key] = result
        _SOURCE_INSPECTION_CACHE.move_to_end(result.key)
        while len(_SOURCE_INSPECTION_CACHE) > SOURCE_INSPECTION_CACHE_SIZE:
            _SOURCE_INSPECTION_CACHE.popitem(last=False)


def _invalidate_source_inspection_cache_entry(key: SourceInspectionKey) -> None:
    """Invalidate exactly one Retry target and its current fragment memo."""

    with _SOURCE_INSPECTION_CACHE_LOCK:
        _SOURCE_INSPECTION_CACHE.pop(key, None)
    scope = _source_inspection_scope()
    scope_keys = scope.get("keys")
    if isinstance(scope_keys, dict):
        for base_key, memoized_key in list(scope_keys.items()):
            if memoized_key == key:
                scope_keys.pop(base_key, None)
    rendered = scope.get("rendered_failures")
    if isinstance(rendered, set):
        rendered.discard(key)


def _clear_source_inspection_cache() -> None:
    """Clear bounded inspection state for deterministic tests."""

    with _SOURCE_INSPECTION_CACHE_LOCK:
        _SOURCE_INSPECTION_CACHE.clear()
    _begin_source_inspection_scope()


def _render_source_inspection_failure_once(
    source: model.Source,
    result: SourceInspectionResult,
    scope: dict[str, Any],
) -> None:
    if not result.error_kind:
        return
    rendered = scope.setdefault("rendered_failures", set())
    if result.key in rendered:
        return
    rendered.add(result.key)
    pattern = _source_path_pattern(source)
    if result.error_kind == "no_files":
        guidance = "Add a matching file or update Root / File Pattern, then retry."
    else:
        guidance = "Check reader settings, transforms, and file permissions, then retry."
    _emit_page_alert(
        f"Could not inspect source `{source.id}` with path pattern `{pattern}`. {guidance}",
        retry={
            "label": "Retry source inspection",
            "icon": ":material/refresh:",
            "key": f"builder_source_inspection_retry_{result.key.source_hash[:16]}",
            "on_click": _invalidate_source_inspection_cache_entry,
            "args": (result.key,),
        },
    )


def _source_path_pattern(source: model.Source) -> str:
    root = str(source.reader.root or "").strip().rstrip("/")
    pattern = str(source.reader.file_pattern or "").strip()
    return f"{root}/{pattern}" if root else pattern


def _rename_capitalize_field(field: str, enabled: bool) -> str:
    if not enabled or not field:
        return field
    return capitalize_fields([field])[0]


def _rename_capitalize_fields(fields: Any, enabled: bool) -> list[str]:
    values = [str(field) for field in fields if str(field)]
    if not enabled:
        return values
    return capitalize_fields(values)


def _sync_source_rename_capitalize_state(
    ctx: ValueStreamContext,
    source: model.Source,
    enabled: bool,
    *,
    sample_columns: list[str] | None = None,
    widget_source_id: str | None = None,
) -> None:
    widget_id = widget_source_id or source.id
    state_key = f"builder_source_rename_capitalize_applied_{widget_id}"
    previous = st.session_state.get(state_key)
    if previous is None:
        st.session_state[state_key] = enabled
        return
    if bool(previous) == enabled:
        return

    mapping = _source_rename_mapping(
        ctx,
        source,
        enabled,
        sample_columns=sample_columns,
    )
    if mapping:
        field_remap.remap_state_field(f"builder_source_ts_{widget_id}", mapping)
        field_remap.remap_state_field_list(f"builder_source_natural_{widget_id}", mapping)
        field_remap.remap_state_field_list(f"builder_source_drop_{widget_id}", mapping)
        field_remap.remap_state_rows(f"builder_source_defaults_{widget_id}", mapping, ("Field",))
        field_remap.remap_state_rows(f"builder_source_filter_rows_{widget_id}", mapping, ("Field",))
        field_remap.remap_state_raw_expression(f"builder_source_raw_filter_{widget_id}", mapping)
        field_remap.remap_state_calculation_rows(f"builder_source_calcs_{widget_id}", mapping)

    for editor_key in (
        f"builder_source_defaults_editor_{widget_id}",
        f"builder_source_filter_editor_{widget_id}",
        f"builder_source_raw_filter_{widget_id}_editor",
        f"builder_source_calcs_editor_{widget_id}",
    ):
        st.session_state.pop(editor_key, None)
    st.session_state[state_key] = enabled


def _source_rename_mapping(
    ctx: ValueStreamContext,
    source: model.Source,
    enabled: bool,
    *,
    sample_columns: list[str] | None = None,
) -> dict[str, str]:
    raw_fields = _source_field_options(
        ctx,
        source,
        rename_capitalize=False,
        sample_columns=sample_columns,
    )
    forward = {
        field: renamed
        for field, renamed in zip(raw_fields, capitalize_fields(raw_fields), strict=False)
        if field and renamed and field != renamed
    }
    if enabled:
        return forward
    return {renamed: field for field, renamed in forward.items()}


def _selected_new_processor_source_id(ctx: ValueStreamContext) -> str:
    source_ids = [source.id for source in ctx.catalog.pipelines.sources]
    selected = str(st.session_state.get("builder_processor_new_source", "") or "")
    if selected in source_ids:
        return selected
    st.session_state.pop("builder_processor_new_source", None)
    return source_ids[0]


def _new_processor_template(
    ctx: ValueStreamContext,
    source_id: str | None = None,
) -> model.BinaryOutcomeProcessor:
    sources = ctx.catalog.pipelines.sources
    source = next((item for item in sources if item.id == source_id), sources[0])
    use_rename_capitalize = _source_has_transform(source, "rename_capitalize")
    sample_fields = _source_sample_columns(
        ctx,
        source,
        rename_capitalize=use_rename_capitalize,
    )
    fields = _source_field_options(
        ctx,
        source,
        rename_capitalize=use_rename_capitalize,
        sample_columns=sample_fields,
        include_processor_fields=True,
    )
    natural_key_fields = _rename_capitalize_fields(
        source.schema_.natural_key,
        use_rename_capitalize,
    )
    subject_field = _new_processor_subject_field(natural_key_fields, sample_fields)
    time_column = _rename_capitalize_field(
        source.schema_.timestamp_column or "",
        use_rename_capitalize,
    )
    outcome_column = _first_matching_field(fields, "Outcome")
    # Workspace common dimensions the source can evidence become the automatic
    # group-by starting point (Dimensions step). Matching uses the same option
    # set the creating editor offers — schema and sample evidence, no other
    # processors' field references — so the seeded list survives the widget.
    seed_fields = _source_field_options(
        ctx,
        source,
        rename_capitalize=use_rename_capitalize,
        sample_columns=sample_fields,
        include_processor_fields=False,
    )
    data: dict[str, Any] = {
        "id": _next_processor_id(ctx, source.id),
        "source": source.id,
        "kind": "binary_outcome",
        "description": "",
        "group_by": builder.dedupe(
            [
                *dimension_profile.applicable_dimensions(
                    builder.workspace_dimension_defaults(ctx.catalog),
                    seed_fields,
                ),
                *(builder.calendar_dimensions_for_grain("daily") if time_column else []),
            ]
        ),
        "time": {
            "property": time_column,
            "grain": "daily" if time_column else "summary",
            "calendar": {
                "timezone": ctx.catalog.pipelines.defaults.time_zone,
                "week_start": ctx.catalog.pipelines.defaults.calendar.week_start,
            },
        },
        "states": {
            "Count": {"type": "count"},
            "Positives": {"type": "count", "outcome": "positive"},
            "Negatives": {"type": "count", "outcome": "negative"},
        },
    }
    if subject_field:
        data["entities"] = {"subject": subject_field}
    data["outcome"] = {
        "column": outcome_column or "Outcome",
        "positive_values": [1, "Clicked", "Conversion"],
        "negative_values": [0, "Impression", "Pending"],
    }
    return model.BinaryOutcomeProcessor.model_validate(data)


def _new_processor_subject_field(
    natural_key_fields: list[str],
    observed_sample_fields: list[str],
) -> str:
    """Choose an entity field only from declared or observed source evidence."""

    for field in natural_key_fields:
        if field:
            return field
    return next(
        (
            field
            for field in observed_sample_fields
            if dimension_profile.looks_like_identity_field(field)
        ),
        "",
    )


def _next_processor_id(ctx: ValueStreamContext, source_id: str) -> str:
    existing = {processor.id for processor in ctx.catalog.processors.processors}
    base = f"{source_id}_processor"
    if base not in existing:
        return base
    index = 2
    while f"{base}_{index}" in existing:
        index += 1
    return f"{base}_{index}"


def _new_source_template(ctx: ValueStreamContext) -> model.Source:
    """Return a valid, catalog-independent starting point for source creation."""

    return model.Source.model_validate(
        {
            "id": _next_source_id(ctx),
            "description": "",
            "reader": {
                "kind": "parquet",
                "file_pattern": "**/*.parquet",
                "root": "data",
                "streaming": True,
            },
            "schema": {
                "timestamp_column": None,
                "natural_key": [],
                "drop_columns": [],
            },
            "transforms": [],
            "defaults": {},
        }
    )


def _next_source_id(ctx: ValueStreamContext) -> str:
    existing = {source.id for source in ctx.catalog.pipelines.sources}
    if "source" not in existing:
        return "source"
    index = 2
    while f"source_{index}" in existing:
        index += 1
    return f"source_{index}"


def _first_matching_field(fields: list[str], target: str) -> str:
    folded = target.casefold()
    return next((field for field in fields if field.casefold() == folded), "")


def _source_reader_definition(
    source: model.Source,
    *,
    reader_kind: str,
    file_pattern: str,
    group_by_filename: str | None,
    root: str,
    streaming: bool,
    hive_partitioning: bool,
) -> dict[str, Any]:
    reader_def = dict(builder.source_to_dict(source).get("reader", {}))
    reader_def.update(
        {
            "kind": reader_kind,
            "file_pattern": file_pattern,
            "streaming": streaming,
        }
    )
    if group_by_filename:
        reader_def["group_by_filename"] = group_by_filename
    else:
        reader_def.pop("group_by_filename", None)
    if root:
        reader_def["root"] = root
    else:
        reader_def.pop("root", None)
        reader_def.pop("base_dir", None)
    if hive_partitioning:
        reader_def["hive_partitioning"] = True
    else:
        reader_def.pop("hive_partitioning", None)
    return reader_def


def _source_inspection_candidate(
    *,
    source: model.Source,
    reader_kind: str,
    file_pattern: str,
    group_by_filename: str | None,
    root: str,
    streaming: bool,
    hive_partitioning: bool,
) -> model.Source:
    """Build the reader-only source used by the optional sample-schema step."""

    source_def = builder.source_to_dict(source)
    source_def["reader"] = _source_reader_definition(
        source,
        reader_kind=reader_kind,
        file_pattern=file_pattern,
        group_by_filename=group_by_filename,
        root=root,
        streaming=streaming,
        hive_partitioning=hive_partitioning,
    )
    source_def["transforms"] = []
    source_def["defaults"] = {}
    return model.Source.model_validate(source_def)


def _build_source_definition(
    *,
    source: model.Source,
    source_id: str,
    description: str,
    reader_kind: str,
    file_pattern: str,
    group_by_filename: str | None,
    root: str,
    streaming: bool,
    hive_partitioning: bool,
    materialize_transforms: bool,
    timestamp_column: str | None,
    natural_key: list[str],
    drop_columns: list[str],
    default_rows: list[dict[str, Any]],
    use_rename_capitalize: bool,
    filter_expression: dict[str, Any] | None,
    calculated_rows: list[dict[str, Any]],
    automatic_outcome_transforms: bool = False,
    available_fields: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    source_def = builder.source_to_dict(source)
    reader_def = _source_reader_definition(
        source,
        reader_kind=reader_kind,
        file_pattern=file_pattern,
        group_by_filename=group_by_filename,
        root=root,
        streaming=streaming,
        hive_partitioning=hive_partitioning,
    )

    transforms = [
        transform
        for transform in source_def.get("transforms", [])
        if transform.get("kind") not in {"rename_capitalize", "defaults", "filter", "derive_column"}
    ]
    default_values = builder.build_default_values(default_rows)
    if use_rename_capitalize:
        transforms.insert(0, {"kind": "rename_capitalize"})
    if automatic_outcome_transforms:
        existing_transform_kinds = {str(transform.get("kind", "")) for transform in transforms}
        transforms.extend(
            transform
            for transform in _automatic_outcome_transforms(
                timestamp_column,
                available_fields=available_fields,
            )
            if transform["kind"] not in existing_transform_kinds
        )
    if use_rename_capitalize and default_values:
        # Defaults must run immediately after rename/capitalization. A missing
        # date field may be seeded here specifically so a following
        # parse_datetime transform can establish its date-like type before
        # downstream date_diff expressions are validated and executed.
        transforms.insert(1, {"kind": "defaults", "values": default_values})
    if filter_expression:
        transforms.append({"kind": "filter", "expression": filter_expression})
    transforms.extend(builder.build_derive_column_transforms(calculated_rows))

    source_def.update(
        {
            "id": source_id,
            "description": description,
            "reader": reader_def,
            "materialize_transforms": materialize_transforms,
            "schema": {
                "timestamp_column": timestamp_column,
                "natural_key": natural_key,
                "drop_columns": drop_columns,
            },
            "defaults": {} if use_rename_capitalize else default_values,
            "transforms": transforms,
        }
    )
    candidate = model.Source.model_validate(source_def)
    equivalent = builder.builder_draft_status(
        f"source-editor:{source.id}",
        _source_editor_projection(source),
        _source_editor_projection(candidate),
    )
    if not equivalent.dirty:
        return builder.source_to_dict(source)
    return source_def


def _automatic_outcome_transforms(
    timestamp_column: str | None,
    *,
    available_fields: list[str] | tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Return conventional Pega transforms for an outcome timestamp."""

    timestamp = str(timestamp_column or "").strip()
    if timestamp.casefold() not in {"outcomedate", "outcometime"}:
        return []

    known_fields = {str(field) for field in available_fields if str(field)}
    fields_are_known = bool(known_fields)
    parse_columns = [timestamp]
    if not fields_are_known or "DecisionTime" in known_fields:
        parse_columns.append("DecisionTime")

    transforms: list[dict[str, Any]] = [
        {
            "kind": "parse_datetime",
            "columns": parse_columns,
            "format": "%Y%m%dT%H%M%S%.3f %Z",
        },
        {
            "kind": "derive_calendar",
            "from": timestamp,
            "outputs": ["Day", "Week", "Month", "Quarter", "Year"],
        },
    ]
    action_parts = ["Issue", "Group", "Name"]
    if not fields_are_known or set(action_parts) <= known_fields:
        transforms.append(
            {
                "kind": "derive_action_id",
                "parts": action_parts,
                "sep": "/",
            }
        )
    float_columns = {
        column: "Float64"
        for column in ("Propensity", "FinalPropensity", "Priority", "Revenue")
        if not fields_are_known or column in known_fields
    }
    if float_columns:
        transforms.append({"kind": "cast", "columns": float_columns})
    return transforms


def _source_editor_projection(source: model.Source) -> dict[str, Any]:
    """Compare source-editor meaning without treating transform reordering as an edit."""

    source_def = builder.source_to_dict(source)
    editable_transform_kinds = {"rename_capitalize", "defaults", "filter", "derive_column"}
    return {
        "id": source.id,
        "description": source.description,
        "reader": source_def.get("reader", {}),
        "schema": source_def.get("schema", {}),
        "defaults": builder.source_defaults(source),
        "rename_capitalize": _source_has_transform(source, "rename_capitalize"),
        "filter": builder.first_filter_expression(source),
        "calculated_fields": builder.calculated_rows_from_source(source),
        "fixed_transforms": [
            transform
            for transform in source_def.get("transforms", [])
            if transform.get("kind") not in editable_transform_kinds
        ],
        "materialize_transforms": source_def.get("materialize_transforms", False),
        "debugging": source_def.get("debugging", False),
    }


def _source_has_transform(source: model.Source, kind: str) -> bool:
    return any(transform.kind == kind for transform in source.transforms)


def _preserve_untouched_processor_definition(
    processor: model.Processor,
    processor_def: dict[str, Any],
) -> dict[str, Any]:
    """Keep exact catalog YAML when the processor editor made no semantic change."""

    try:
        candidate = model.Processors.model_validate(
            {"catalog_version": 2, "processors": [processor_def]}
        ).processors[0]
    except ValueError:
        return processor_def
    status = builder.builder_draft_status(
        f"processor-editor:{processor.id}",
        _processor_editor_projection(processor),
        _processor_editor_projection(candidate),
    )
    if not status.dirty:
        return builder.processor_to_dict(processor)
    return processor_def


def _processor_editor_projection(processor: model.Processor) -> dict[str, Any]:
    """Return the exact strict catalog-v2 processor contract."""

    return builder.processor_to_dict(processor)


def _with_numeric_property_state_rows(
    rows: list[dict[str, Any]],
    properties: list[str],
    quantile_engine: str,
) -> list[dict[str, Any]]:
    """Append the mergeable numeric state suite missing from editor rows."""

    normalized = builder.normalize_editor_rows(rows)
    existing_names = {
        str(row.get("State", "")).strip() for row in normalized if str(row.get("State", "")).strip()
    }
    additions = [
        row
        for row in _numeric_property_state_rows(properties, quantile_engine)
        if row["State"] not in existing_names
    ]
    return [*normalized, *additions]


def _numeric_property_state_rows(
    properties: list[str],
    quantile_engine: str,
) -> list[dict[str, Any]]:
    """Return required mergeable states for selected numeric properties.

    Standard deviation is intentionally not persisted: it is generated as a
    formula metric over the pooled variance state when the processor is
    applied.
    """

    engine = quantile_engine if quantile_engine in {"tdigest", "kll"} else "tdigest"
    rows: list[dict[str, Any]] = []
    for property_name in builder.dedupe(
        [str(value).strip() for value in properties if str(value).strip()]
    ):
        count = f"{property_name}_Count"
        mean = f"{property_name}_Mean"
        variance = f"{property_name}_Var"
        rows.extend(
            [
                {
                    "State": count,
                    "Type": "count",
                    "Source Column": property_name,
                    "Parameters": "",
                    "Derived From": f"non-null {property_name}",
                    "Enabled": True,
                },
                {
                    "State": mean,
                    "Type": "pooled_mean",
                    "Source Column": property_name,
                    "Parameters": yaml.safe_dump(
                        {"weight": count},
                        sort_keys=True,
                        default_flow_style=True,
                    ).strip(),
                    "Derived From": f"weighted mean of {property_name}",
                    "Enabled": True,
                },
                {
                    "State": variance,
                    "Type": "pooled_variance",
                    "Source Column": property_name,
                    "Parameters": yaml.safe_dump(
                        {"mean": mean, "weight": count},
                        sort_keys=True,
                        default_flow_style=True,
                    ).strip(),
                    "Derived From": f"pooled variance of {property_name}",
                    "Enabled": True,
                },
                {
                    "State": f"{property_name}_Min",
                    "Type": "min",
                    "Source Column": property_name,
                    "Parameters": "",
                    "Derived From": f"minimum of {property_name}",
                    "Enabled": True,
                },
                {
                    "State": f"{property_name}_Max",
                    "Type": "max",
                    "Source Column": property_name,
                    "Parameters": "",
                    "Derived From": f"maximum of {property_name}",
                    "Enabled": True,
                },
                {
                    "State": f"{property_name}_{engine}",
                    "Type": engine,
                    "Source Column": property_name,
                    "Parameters": "",
                    "Derived From": f"distribution of {property_name}",
                    "Enabled": True,
                },
            ]
        )
    return rows


def _numeric_property_state_definitions(
    properties: list[str],
    quantile_engine: str,
) -> dict[str, dict[str, Any]]:
    """Return strict catalog definitions for automatic numeric state rows."""

    return builder.default_processor_state_definitions(
        "numeric_distribution",
        {"properties": properties, "quantile_engine": quantile_engine},
    )


def _state_rows_from_definitions(
    definitions: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return editable rows for fresh state definitions after a kind change."""

    rows: list[dict[str, Any]] = []
    for name, raw_definition in definitions.items():
        definition = dict(raw_definition)
        state_type = str(definition.pop("type", "count") or "count")
        source_column = str(definition.pop("source_column", "") or "")
        outcome = str(definition.get("outcome", "") or "")
        if outcome:
            derived_from = f"{outcome} outcomes"
        elif state_type == "count":
            derived_from = f"non-null {source_column}" if source_column else "included rows"
        elif state_type == "value_sum":
            derived_from = f"sum of {source_column or name}"
        elif state_type == "min":
            derived_from = f"minimum of {source_column or name}"
        elif state_type == "max":
            derived_from = f"maximum of {source_column or name}"
        elif state_type == "pooled_mean":
            derived_from = f"weighted mean of {source_column or name}"
        elif state_type == "pooled_variance":
            derived_from = f"pooled variance of {source_column or name}"
        elif state_type in {"tdigest", "kll"}:
            derived_from = f"distribution of {source_column or name}"
        else:
            derived_from = "included rows"
        rows.append(
            {
                "State": str(name),
                "Type": state_type,
                "Source Column": source_column,
                "Parameters": _state_parameters_yaml(definition),
                "Derived From": derived_from,
                "Enabled": True,
            }
        )
    return rows


def _state_rows(
    processor: model.Processor,
    field_mapping: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    mapping = field_mapping or {}
    rows: list[dict[str, Any]] = []
    for name, spec in model.effective_processor_states(processor).items():
        extra = model.state_settings(spec)
        rows.append(
            {
                "State": name,
                "Type": spec.type,
                "Source Column": field_remap.remap_field_name(
                    str(extra.get("source_column", "") or ""),
                    mapping,
                ),
                "Parameters": _state_parameters_yaml(extra),
                "Derived From": _state_derivation(processor, name, spec),
                "Enabled": True,
            }
        )
    return rows or [
        {
            "State": "Count",
            "Type": "count",
            "Source Column": "",
            "Parameters": "",
            "Derived From": "included rows",
            "Enabled": True,
        }
    ]


def _blank_state_row() -> dict[str, Any]:
    return {
        "State": "Count",
        "Type": "count",
        "Source Column": "",
        "Parameters": "",
        "Derived From": "included rows",
        "Enabled": True,
    }


def _state_derivation(  # noqa: PLR0911
    processor: model.Processor,
    state_name: str,
    spec: model.StateSpec,
) -> str:
    extra = model.state_settings(spec)
    outcome_spec = getattr(processor, "outcome", None)
    outcome = (
        outcome_spec.model_dump(mode="python")
        if isinstance(outcome_spec, model.OutcomeSpec)
        else None
    )
    outcome_column = "Outcome"
    positives: list[Any] = ["Clicked", "Conversion"]
    negatives: list[Any] = ["Impression", "Pending"]
    if isinstance(outcome, dict):
        outcome_column = str(outcome.get("column", outcome_column))
        positives = list(outcome.get("positive_values", positives))
        negatives = list(outcome.get("negative_values", negatives))
    if isinstance(spec, model.CountState) and spec.outcome == "positive":
        return f"{outcome_column} in {_compact_values(positives)}"
    if isinstance(spec, model.CountState) and spec.outcome == "negative":
        return f"{outcome_column} in {_compact_values(negatives)}"
    if isinstance(spec, model.CountState) and spec.stage:
        return f"rows matching funnel stage {spec.stage}"
    source_column = str(extra.get("source_column", "") or "")
    if isinstance(spec, model.CountState):
        return f"non-null {source_column}" if source_column else "included rows"
    if spec.type in {"cpc", "hll", "theta"}:
        return f"approx distinct {source_column}" if source_column else "approx distinct values"
    if spec.type in {"tdigest", "kll"}:
        outcome_role = str(extra.get("outcome", "") or "")
        suffix = f" for {outcome_role} outcomes" if outcome_role else ""
        return f"distribution of {source_column or state_name}{suffix}"
    if spec.type == "value_sum":
        return f"sum of {source_column or state_name}"
    if spec.type == "min":
        return f"minimum of {source_column or state_name}"
    if spec.type == "max":
        return f"maximum of {source_column or state_name}"
    if spec.type == "pooled_mean":
        return f"weighted mean of {source_column or state_name}"
    if spec.type == "pooled_variance":
        return f"pooled variance of {source_column or state_name}"
    return "included rows"


def _compact_values(values: list[Any]) -> str:
    if len(values) <= 4:
        return "[" + ", ".join(map(str, values)) + "]"
    return "[" + ", ".join(map(str, values[:4])) + ", ...]"


def _build_state_defs(
    processor: model.Processor,
    rows: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    existing = {
        name: spec.model_dump(mode="json", exclude_none=True)
        for name, spec in model.effective_processor_states(processor).items()
    }
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not builder.editor_row_enabled(row.get("Enabled")):
            continue
        state_name = str(row.get("State", "")).strip()
        state_type = str(row.get("Type", "")).strip()
        if not state_name or not state_type:
            continue
        state_def = dict(existing.get(state_name, {}))
        state_def["type"] = state_type
        if "Parameters" in row:
            for key in list(state_def):
                if key not in {"type", "source_column"}:
                    state_def.pop(key)
            state_def.update(
                _parse_state_parameters(
                    row.get("Parameters"),
                    state_name=state_name,
                    state_type=state_type,
                )
            )
        source_column = str(row.get("Source Column", "")).strip()
        if source_column:
            state_def["source_column"] = source_column
        else:
            state_def.pop("source_column", None)
        out[state_name] = state_def
    return out


def _state_parameters_yaml(extra: Mapping[str, Any]) -> str:
    parameters = {str(key): value for key, value in extra.items() if key != "source_column"}
    if not parameters:
        return ""
    return yaml.safe_dump(
        parameters,
        sort_keys=True,
        default_flow_style=True,
    ).strip()


def _parse_state_parameters(
    value: Any,
    *,
    state_name: str,
    state_type: str | None = None,
) -> dict[str, Any]:
    if value in (None, ""):
        return {}
    if isinstance(value, Mapping):
        parameters = dict(value)
    else:
        try:
            parameters = yaml.safe_load(str(value))
        except yaml.YAMLError as exc:
            raise ValueError(f"State `{state_name}` parameters are not valid YAML: {exc}") from exc
    if parameters is None:
        return {}
    if not isinstance(parameters, Mapping):
        raise ValueError(
            f"State `{state_name}` parameters must be a YAML mapping, for example `{{lg_k: 11}}`."
        )
    reserved = {"type", "source_column"}.intersection(parameters)
    if reserved:
        names = ", ".join(sorted(reserved))
        raise ValueError(
            f"State `{state_name}` parameters cannot redefine {names}; use the "
            "Type and Source Column fields."
        )
    sketch_parameter_types = {
        "lg_k": {"cpc", "hll", "theta"},
        "k": {"tdigest", "kll"},
        "lg_max_map_size": {"topk"},
    }
    for parameter_name, allowed_types in sketch_parameter_types.items():
        if parameter_name in parameters and state_type and state_type not in allowed_types:
            expected = ", ".join(sorted(allowed_types))
            raise ValueError(
                f"State `{state_name}` parameter `{parameter_name}` is only valid "
                f"for state type(s): {expected}; selected type is `{state_type}`."
            )
    return {str(key): parameter for key, parameter in parameters.items()}


def _selected_tile(
    tile_options: list[tuple[str, str, str, dict[str, Any]]],
    selected_tile_key: str | None,
) -> tuple[str, str, str, dict[str, Any]] | None:
    if not selected_tile_key:
        return None
    return next(
        (
            option
            for option in tile_options
            if f"{option[0]}/{option[1]}/{option[2]}" == selected_tile_key
        ),
        None,
    )
