"""Metric query layer."""

from valuestream.query.executor import (
    AggregateNotReadyError,
    MetricQueryResult,
    QueryProvenance,
    aggregate_readiness,
    query_metric,
    query_metric_result,
)
from valuestream.query.rollup import metric_is_additive, with_share_of_total

__all__ = [
    "AggregateNotReadyError",
    "MetricQueryResult",
    "QueryProvenance",
    "aggregate_readiness",
    "metric_is_additive",
    "query_metric",
    "query_metric_result",
    "with_share_of_total",
]
