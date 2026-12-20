"""Public response schemas for the MCP query tools (no optional SDK imports)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ToolPayload(BaseModel):
    """Keep catalog-dependent fields while validating the common contract."""

    model_config = ConfigDict(extra="allow")


class MetricListPayload(ToolPayload):
    metrics: list[dict[str, Any]]
    matched_metrics: int
    returned_metrics: int
    offset: int
    next_offset: int | None
    truncated: bool


class RowPayload(ToolPayload):
    row_count: int
    returned_rows: int
    offset: int
    next_offset: int | None
    truncated: bool
    columns: list[str]
    rows: list[dict[str, Any]]


class MetricQuerySpec(BaseModel):
    """Row selection and output options shared by a metric and its chart."""

    model_config = ConfigDict(extra="forbid")
    metric: str
    grain: str = "summary"
    group_by: list[str] = Field(default_factory=list)
    filters: dict[str, Any] = Field(default_factory=dict)
    start: str | None = None
    end: str | None = None
    having: dict[str, Any] = Field(default_factory=dict)
    order_by: list[str] = Field(default_factory=list)
    top_n: int | None = None
    top_n_by: str | None = None
    top_n_within: list[str] = Field(default_factory=list)
    compare: str | None = None
    include_quantile_suite: bool = False
    include_curves: bool = False
    include_total: bool = False
    share_of_total: bool = False

    def selection_options(self) -> dict[str, Any]:
        return self.model_dump(
            include={
                "filters",
                "start",
                "end",
                "having",
                "order_by",
                "top_n",
                "top_n_by",
                "top_n_within",
                "compare",
            }
        )

    def row_options(self) -> dict[str, Any]:
        return {
            **self.selection_options(),
            "group_by": self.group_by,
            "grain": self.grain,
            "include_quantile_suite": self.include_quantile_suite,
        }


class MetricPayload(RowPayload):
    query_spec: MetricQuerySpec
    metric: str
    grain: str
    provenance: dict[str, Any]


class ChartPayload(RowPayload):
    provenance: dict[str, Any]
    metric: str
    chart: dict[str, Any]
    warnings: list[str]
    freshness: str
    masked_columns: list[str]


class TilePayload(RowPayload):
    dashboard_id: str
    page_id: str
    tile_id: str
    description: str
    chart: str
    chart_fields: dict[str, Any]
    applied_filters: dict[str, Any]
    ignored_filters: list[str]
    overridden_filters: dict[str, Any]
    provenance: list[dict[str, Any]]
    freshness: str


class KpiPayload(ToolPayload):
    dashboard_id: str
    page_id: str
    tile_id: str
    description: str
    value: float | int | str
    value_column: str
    delta: float | int | None
    period: str
    applied_filters: dict[str, Any]
    ignored_filters: list[str]
    overridden_filters: dict[str, Any]
    provenance: list[dict[str, Any]]
    freshness: str
