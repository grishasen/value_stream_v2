"""Parameterised catalog fragments shared by MCP examples and executable draft templates."""

from __future__ import annotations

from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

TemplateName = Literal["daily_rows", "interaction_metrics"]
PEGA_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%S%.3f %Z"

METRIC_DESCRIPTION_GUIDE = (
    "State the question, eligible population, counting unit and calculation. "
    "For rates name the numerator and denominator. "
    "Give the agreed default or what to clarify, and wording that selects alternatives. "
    "Name required filters, grouping, time window, filter/sort output, unit, validity and zero vs null meaning. "
    "For charts sharing a metric, map questions to views and distinguish filters from indexing. "
    "For experiments use Pearson chi2_p_val across eligible variants by default and "
    "z_p_val for explicit Test vs Control when configured."
)


class TemplateBindings(BaseModel):
    """Physical column names. Defaults match the Pega IH sample."""

    model_config = ConfigDict(extra="forbid", str_min_length=1)
    timestamp: str = "pxOutcomeTime"
    channel: str = "pyChannel"
    outcome: str = "pyOutcome"
    score: str = "pyPropensity"
    visitor: str = "pySubjectID"
    action: str = "pyName"


class OutcomeRules(BaseModel):
    """Classified rows form the denominator. Each row has one final outcome."""

    model_config = ConfigDict(extra="forbid", str_min_length=1)
    positive: list[str] = Field(default_factory=lambda: ["Clicked", "Conversion"], min_length=1)
    negative: list[str] = Field(default_factory=lambda: ["Impression", "Pending"], min_length=1)
    conversion: list[str] = Field(default_factory=lambda: ["Conversion"], min_length=1)

    @model_validator(mode="after")
    def check_classes(self) -> Self:
        positive, negative, conversion = (
            set(self.positive),
            set(self.negative),
            set(self.conversion),
        )
        if positive & negative:
            raise ValueError("Positive and negative outcome classes must be disjoint")
        if not conversion < (positive | negative):
            raise ValueError("Conversion must be a proper subset of the classified outcomes")
        return self


def _rate_description(fields: TemplateBindings, rules: OutcomeRules, *, conversion: bool) -> str:
    numerator = rules.conversion if conversion else rules.positive
    classified = ", ".join([*rules.positive, *rules.negative])
    question = "event conversion rate" if conversion else "overall response rate (CTR)"
    alternative = (
        "Use CTR for the configured response classes."
        if conversion
        else "Use ConversionRate for the conversion outcome classes."
    )
    return (
        f"Use for {question}. Divide rows with {fields.outcome} in ({', '.join(numerator)}) "
        f"by all rows with {fields.outcome} in ({classified}). Each row counts once, including "
        f"repeat events. Group by Day from {fields.timestamp} and {fields.channel} for trends. "
        "Use pooled counts for totals. A fraction of 0.25 displays as 25%. "
        f"A zero denominator returns 0. A missing group has no reported rate. {alternative}"
    )


def _reach_description(fields: TemplateBindings, rules: OutcomeRules, *, visitor: bool) -> str:
    entity, key = ("visitor", fields.visitor) if visitor else ("action", fields.action)
    classified = ", ".join([*rules.positive, *rules.negative])
    return (
        f"Use for {entity} reach. Estimates distinct {key} values among rows with "
        f"{fields.outcome} in ({classified}). Each ID counts once per requested group. "
        f"For trends group by Day from {fields.timestamp} and {fields.channel}. "
        "The same ID can occur in multiple groups. Query overall reach separately."
    )


def example_fragments(
    source_id: str = "ih",
    bindings: TemplateBindings | None = None,
    outcomes: OutcomeRules | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    fields = bindings or TemplateBindings()
    rules = outcomes or OutcomeRules()
    dimension = "channel" if fields.channel == "pyChannel" else fields.channel
    outcome_spec = {
        "column": fields.outcome,
        "positive_values": rules.positive,
        "negative_values": rules.negative,
    }
    daily = {
        "source": source_id,
        "time": {"property": fields.timestamp, "grain": "daily"},
        "group_by": ["Day", fields.channel],
    }
    return {
        "transform": {
            "parse_datetime": {
                "kind": "parse_datetime",
                "columns": [fields.timestamp],
                "format": PEGA_TIMESTAMP_FORMAT,
            },
            "derive_calendar": {
                "kind": "derive_calendar",
                "from": fields.timestamp,
                "outputs": ["Day"],
            },
        },
        "processor": {
            "funnel": {
                **daily,
                "id": f"{source_id}_records",
                "kind": "funnel",
                "stages": [{"name": "Records", "when": {"lit": True}}],
                "states": {"Count": {"type": "count"}},
            },
            "binary_outcome": {
                **daily,
                "id": f"{source_id}_engagement",
                "kind": "binary_outcome",
                "outcome": outcome_spec,
                "states": {
                    "Count": {"type": "count"},
                    "Positives": {"type": "count", "outcome": "positive"},
                    "Visitors": {"type": "cpc", "source_column": fields.visitor},
                },
            },
            "score_distribution": {
                **daily,
                "id": f"{source_id}_scores",
                "kind": "score_distribution",
                "score_properties": [{"column": fields.score, "role": "primary"}],
                "outcome": outcome_spec,
                "states": {
                    name: {
                        "type": "tdigest",
                        "source_column": fields.score,
                        "score_property": fields.score,
                        "outcome": outcome,
                    }
                    for name, outcome in (("P", "positive"), ("N", "negative"))
                },
            },
        },
        "metric": {
            "formula": {
                "kind": "formula",
                "processor": f"{source_id}_engagement",
                "description": _rate_description(fields, rules, conversion=False),
                "expression": {
                    "op": "safe_div",
                    "num": {"col": "Positives"},
                    "den": {"col": "Count"},
                },
                "display": {"value_format": "percent"},
            },
            "curve_from_digests": {
                "kind": "curve_from_digests",
                "processor": f"{source_id}_scores",
                "description": (
                    f"Use roc_auc for ranking quality of {fields.score}. Estimate how well "
                    f"the score ranks rows with {fields.outcome} in ({', '.join(rules.positive)}) "
                    f"above those in ({', '.join(rules.negative)}). Higher is better on a scale from 0 to 1. "
                    f"Group by Day from {fields.timestamp} and {fields.channel} for trends. "
                    "Both classes need scores. An empty class can yield 0. "
                    "Query each period directly. Use CTR for response frequency."
                ),
                "positive_state": "P",
                "negative_state": "N",
                "output": "roc_auc",
            },
            "approx_distinct_count": {
                "kind": "approx_distinct_count",
                "processor": f"{source_id}_engagement",
                "description": _reach_description(fields, rules, visitor=True),
                "state": "Visitors",
            },
        },
        "chart": {
            "line": {
                "id": "daily_rows",
                "title": f"Daily interactions by {dimension}",
                "description": (
                    f"Compare daily record volume across {fields.channel} values. Each point "
                    f"counts all rows for one Day from {fields.timestamp} and one {fields.channel} "
                    "value, including repeat events. Use the Rows card for the total."
                ),
                "metric": f"{source_id}_Rows",
                "chart": "line",
                "x": "Day",
                "color": fields.channel,
            }
        },
    }


def worked_examples(
    source_id: str = "ih",
    bindings: TemplateBindings | None = None,
    outcomes: OutcomeRules | None = None,
) -> dict[str, Any]:
    """A connected example, expressed in the same operations accepted by the draft tool."""
    fields = bindings or TemplateBindings()
    rules = outcomes or OutcomeRules()
    dimension = "channel" if fields.channel == "pyChannel" else fields.channel
    fragments = example_fragments(source_id, fields, rules)
    processors = fragments["processor"]
    metrics = fragments["metric"]
    binary = processors["binary_outcome"]
    engagement = {
        **binary,
        "states": {**binary["states"], "Actions": {"type": "cpc", "source_column": fields.action}},
    }
    conversions = {
        **binary,
        "id": f"{source_id}_conversions",
        "outcome": {
            **binary["outcome"],
            "positive_values": rules.conversion,
            "negative_values": [
                v for v in (*rules.positive, *rules.negative) if v not in rules.conversion
            ],
        },
        "states": {
            "Count": {"type": "count"},
            "Positives": {"type": "count", "outcome": "positive"},
        },
    }
    metric_defs = {
        "CTR": metrics["formula"],
        "ConversionRate": {
            **metrics["formula"],
            "processor": f"{source_id}_conversions",
            "description": _rate_description(fields, rules, conversion=True),
        },
        "RocAuc": metrics["curve_from_digests"],
        "UniqueVisitors": metrics["approx_distinct_count"],
        "UniqueActions": {
            **metrics["approx_distinct_count"],
            "state": "Actions",
            "description": _reach_description(fields, rules, visitor=False),
        },
    }
    classified = ", ".join([*rules.positive, *rules.negative])
    denominator = f"all rows with {fields.outcome} in ({classified})"
    readings = {
        "CTR": f"Percentage of {denominator} with an outcome in ({', '.join(rules.positive)}).",
        "ConversionRate": (
            f"Percentage of {denominator} with an outcome in ({', '.join(rules.conversion)})."
        ),
        "RocAuc": (
            f"Estimated ROC AUC of {fields.score} for {fields.outcome} in "
            f"({', '.join(rules.positive)}) versus ({', '.join(rules.negative)}). "
            "Higher means better ranking on a scale from 0 to 1. Interpret only with both classes."
        ),
        "UniqueVisitors": f"Estimated distinct {fields.visitor} IDs among {denominator}.",
        "UniqueActions": f"Estimated distinct {fields.action} values among {denominator}.",
    }
    target = {"op": "set_tile", "dashboard": f"{source_id}_overview", "page": "overview"}
    return {
        "daily_rows": {
            "instructions": "For source ih, append these transforms in order to its existing pipeline transforms and submit the complete pipelines section via catalog_draft_update. Then pass operations to catalog_draft_apply_operations using the updated revision. Adapt IDs and field names to your draft.",
            "append_transforms": list(fragments["transform"].values()),
            "operations": [
                {"op": "set_processor", "processor": processors["funnel"]},
                {**target, "tile": fragments["chart"]["line"]},
            ],
        },
        "interaction_metrics": {
            "prerequisite": "Use daily_rows first. The example assumes one outcome per row, the listed outcome classes, nonempty visitor/action IDs, and a confirmed propensity score. Adapt these assumptions to the user's goals and sample.",
            "operations": [
                *(
                    {"op": "set_processor", "processor": proc}
                    for proc in (engagement, conversions, processors["score_distribution"])
                ),
                *(
                    {"op": "set_metric", "name": name, "metric": metric}
                    for name, metric in metric_defs.items()
                ),
                *(
                    {
                        **target,
                        "tile": {
                            "id": f"{name}_total",
                            "title": name,
                            "metric": name,
                            "description": (
                                f"Use {name} for the whole selection across days and "
                                f"{fields.channel} values. {readings[name]} "
                                "Query this card directly for the total."
                            ),
                            "chart": "kpi_card",
                            "placement": "kpi_strip",
                        },
                    }
                    for name in metric_defs
                ),
                {
                    **target,
                    "tile": {
                        "id": "volume",
                        "title": f"Interaction volume by {dimension}",
                        "description": (
                            f"Compare record counts by {fields.channel}. Each bar includes "
                            "all rows in the selected period, even unclassified outcomes. "
                            "Use the daily line for changes over time."
                        ),
                        "metric": f"{source_id}_Rows",
                        "chart": "bar",
                        "x": fields.channel,
                    },
                },
                *(
                    {
                        **target,
                        "tile": {
                            **fragments["chart"]["line"],
                            "id": f"{name}_day",
                            "metric": name,
                            "title": f"{name} by day and {dimension}",
                            "description": (
                                f"Compare {name} over time. Each point covers one Day from "
                                f"{fields.timestamp} for one {fields.channel} value. "
                                f"{readings[name]} Use the {name} card for the full selection."
                            ),
                        },
                    }
                    for name in metric_defs
                ),
            ],
        },
    }


def template_edits(
    source_id: str,
    template: TemplateName,
    bindings: TemplateBindings,
    outcomes: OutcomeRules,
    *,
    timestamp_format: str | None,
    approved_fields: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    roles = (
        {"timestamp", "channel"} if template == "daily_rows" else set(TemplateBindings.model_fields)
    )
    required = set(bindings.model_dump(include=roles).values())
    if missing := required.difference(approved_fields):
        raise ValueError(
            f"Unapproved template bindings: {', '.join(sorted(missing))}. Check field names or create a draft with these fields approved."
        )
    examples = worked_examples(source_id, bindings, outcomes)
    daily = examples["daily_rows"]
    parse, calendar = daily["append_transforms"]
    transforms = (
        [calendar]
        if timestamp_format is None
        else [{**parse, "format": timestamp_format}, calendar]
    )
    operations = daily["operations"]
    if template == "interaction_metrics":
        operations.extend(examples[template]["operations"])
    return transforms, operations
