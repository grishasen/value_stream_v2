"""Discover what a catalog metric can tell a caller about a named field."""

from __future__ import annotations

from typing import Any, Literal

from valuestream.config import model
from valuestream.expr import ast
from valuestream.states.topk import FrequentItem

FieldRole = Literal["any", "values", "group_by", "distinct_key", "ranked_item"]


def _key_parts(transforms: list[model.Transform], column: str) -> list[str]:
    """Read the last definition of a directly assembled key in pipeline order."""
    for transform in reversed(transforms):
        if isinstance(transform, model.DeriveActionId) and column == "ActionID":
            return list(transform.parts)
        if (
            isinstance(transform, (model.DeriveColumn, model.Coalesce))
            and transform.output == column
        ):
            if isinstance(transform, model.DeriveColumn):
                expr = transform.expression
                if isinstance(expr, ast.Col):
                    return [expr.col]
                if isinstance(expr, ast.OpConcat):
                    columns = [arg.col for arg in expr.args if isinstance(arg, ast.Col)]
                    if len(columns) == len(expr.args):
                        return columns
            break
    return []


def _field_capabilities(
    name: str,
    metric: model.Metric,
    processor: model.Processor | None,
    source: model.Source | None,
    field: str | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    dimensions = list(processor.group_by) if processor else []
    if isinstance(metric, model.FrequencyThresholdShareMetric) and isinstance(
        processor, model.FrequencyResponseProcessor
    ):
        dimensions = [col for col in dimensions if col != processor.frequency_column]
    info: dict[str, Any] = {"filter_fields": dimensions}
    roles = {}
    if field in dimensions:
        roles["group_by"] = "observed_groups"
    if processor and isinstance(metric, (model.ApproxDistinctCountMetric, model.TopKItemsMetric)):
        state = processor.states.get(metric.state)
        if isinstance(metric, model.ApproxDistinctCountMetric) and isinstance(
            state, (model.CpcState, model.ThetaState, model.HllState)
        ):
            column = state.source_column
            parts = _key_parts(source.transforms, column) if source else []
            info["distinct_key"] = {"column": column, "parts": parts}
            if field == column or field in parts:
                roles["distinct_key"] = "count_only"
        elif isinstance(metric, model.TopKItemsMetric) and isinstance(state, model.TopKState):
            # metric_query returns a nested column. Report tables can expand it.
            info["outputs"] = [name]
            info["ranked_items"] = {
                "field": state.source_column,
                "output": name,
                "item_fields": list(FrequentItem.__annotations__),
                "coverage": "top_k",
                "limit": metric.limit,
            }
            if field == state.source_column:
                roles["ranked_item"] = "top_k"
    return info, roles


def discover_metric_fields(
    catalog: model.Catalog,
    names: list[str],
    *,
    field: str | None,
    field_role: FieldRole,
    required_filters: list[str] | None,
) -> dict[str, dict[str, Any]]:
    """Filter candidates before pagination, keeping their catalog order."""
    if field_role != "any" and not field:
        raise ValueError("field_role requires a field name")
    processors = {proc.id: proc for proc in catalog.processors.processors}
    sources = {source.id: source for source in catalog.pipelines.sources}
    required = set(required_filters or [])
    matches = {}
    for name in names:
        metric = catalog.metrics.metrics[name]
        processor = processors.get(metric.processor)
        source = sources.get(processor.source) if processor else None
        info, roles = _field_capabilities(name, metric, processor, source, field)
        if not required.issubset(info["filter_fields"]):
            continue
        if field is not None:
            if field_role == "values":
                roles = {role: scope for role, scope in roles.items() if role != "distinct_key"}
            elif field_role != "any":
                roles = {role: scope for role, scope in roles.items() if role == field_role}
            if not roles:
                continue
            info["field_matches"] = roles
        matches[name] = info
    return matches
