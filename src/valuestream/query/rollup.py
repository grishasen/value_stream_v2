"""Roll-up semantics for metric results: additivity and share of total.

A metric is additive when its value for a set of groups equals the sum of the
values of those groups. Only plain counts and sums qualify; rates, distinct
counts, quantiles and test statistics do not. Callers use this to decide
whether a share of total is meaningful and how to describe a result, never to
compute totals themselves: a total is always another query without the
breakdown.
"""

from __future__ import annotations

import polars as pl

from valuestream.config import model
from valuestream.expr import ast

# Processors whose count/sum states merge by plain summation over every stored
# dimension. Snapshot, lifecycle, entity-set and frequency-window processors
# keep per-period or per-entity state, so their counts repeat across groups.
_SUMMING_PROCESSOR_KINDS = frozenset(
    {"binary_outcome", "numeric_distribution", "score_distribution"}
)


def metric_supports_total(metric: model.Metric) -> bool:
    """Lifecycle summaries retain their entity key at every query grain."""
    return not isinstance(metric, model.LifecycleSummaryMetric)


def metric_is_additive(catalog: model.Catalog, metric_name: str) -> bool:
    """Return whether rows of this metric add up across any of its dimensions."""

    return _metric_is_additive(catalog, metric_name, frozenset())


def _metric_is_additive(catalog: model.Catalog, metric_name: str, seen: frozenset[str]) -> bool:
    metric = catalog.metrics.metrics.get(metric_name)
    if not isinstance(metric, model.FormulaMetric) or metric_name in seen:
        return False
    processor = next(
        (item for item in catalog.processors.processors if item.id == metric.processor), None
    )
    if processor is None or processor.kind not in _SUMMING_PROCESSOR_KINDS:
        return False
    states = model.effective_processor_states(processor)

    def column(name: str) -> bool:
        state = states.get(name)
        if state is not None:
            if isinstance(state, model.CountState):
                return not state.distinct
            return isinstance(state, model.ValueSumState)
        dependency = catalog.metrics.metrics.get(name)
        return (
            dependency is not None
            and dependency.processor == metric.processor
            and _metric_is_additive(catalog, name, seen | {metric_name})
        )

    def constant(node: object) -> bool:
        return (
            isinstance(node, ast.Lit)
            and isinstance(node.lit, int | float)
            and not isinstance(node.lit, bool)
        )

    def linear(node: object) -> bool:
        if isinstance(node, ast.Col):
            return column(node.col)
        if isinstance(node, ast.UnaryArg):
            return node.op == "neg" and linear(node.arg)
        if isinstance(node, ast.ArithmeticNary):
            if node.op in ("add", "sub"):
                return all(linear(arg) for arg in node.args)
            if node.op == "mul":
                scaled = [arg for arg in node.args if not constant(arg)]
                return len(scaled) == 1 and linear(scaled[0])
            return linear(node.args[0]) and all(constant(arg) for arg in node.args[1:])
        return False

    return linear(metric.expression)


def with_share_of_total(
    rows: pl.DataFrame, total: dict[str, object], outputs: list[str]
) -> pl.DataFrame:
    """Add ``<output>_share`` columns: each row's value over the server total."""

    shares = []
    for name in outputs:
        whole = total.get(name)
        share = pl.lit(None, dtype=pl.Float64)
        if isinstance(whole, int | float) and whole != 0:
            share = pl.col(name) / float(whole)
        shares.append(share.alias(f"{name}_share"))
    return rows.with_columns(shares)


__all__ = ["metric_is_additive", "metric_supports_total", "with_share_of_total"]
