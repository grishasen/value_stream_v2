---
name: valuestream-analytics
description: Answer questions about Value Stream metrics, KPIs, dashboards and charts with the connected Value Stream MCP tools. Use when someone asks for a metric value, total, trend, breakdown, ranking, period comparison, report tile or chart from a Value Stream workspace, for example what is CTR by channel, compare with last month, покажи конверсию по дням or сколько уникальных клиентов.
---

Every figure you report must be a value that a Value Stream MCP tool returned for exactly the question asked. The server derives metrics from stored aggregate states such as counts, sketches and digests, and most results cannot be combined afterwards. Distinct counts per channel do not add up to the overall distinct count. Daily rates do not average to the monthly rate. Quantiles, ROC AUC and test statistics cannot be merged from rows at all. When you need a different total, breakdown or period, ask the server again with different arguments.

1. Find the object. For a question about a report, card or chart, call dashboard_list and then kpi_query for a KPI card or tile_query for any other tile, so filters, period and delta match what the user sees. Otherwise call metric_list with search and read the metric's description, dimensions, time_axes, outputs and additive flag. Look for an existing metric before combining two of them: a rate or ratio usually has its own metric. Use dimension_values_tool for the exact spelling of filter values.

   For a request to list names or identifiers, use `metric_list(field="Name", field_role="values", required_filters=["Placement"])`, substituting the requested catalog field and filter dimensions. A `group_by` match lists observed groups after paging through the filtered metric population. A `ranked_item` match returns up to the configured limit per group in the nested `ranked_items.output` column. Label that result as top-K. For a count, `field_role="distinct_key"` shows which key is counted and its declared parts. Check the dataset and processor before using another metric for the same slice.

2. Request the answer in its final shape with metric_query.

| Need | Arguments |
|---|---|
| Overall value | no group_by, default grain summary |
| Large table or download | format="csv". Deliver the server-created file or export.uri to the user with a short preview. exported_rows covers the full result. Preserve blank labels and distinct spellings exactly. |
| Breakdown | group_by with the dimensions |
| Total next to a breakdown | When supports_total is true, use include_total, then read total in the same response |
| Share of total | share_of_total, available for metrics that metric_list marks additive |
| Trend | group_by Day with grain daily, or Month with grain monthly |
| Change against the previous period | the trend call plus compare prior_period, read the _delta and _pct_change columns |
| Date window | start and end as ISO dates |
| Ranking | order_by with a leading minus for descending, top_n, top_n_by, and top_n_within for top N per group |
| Threshold on the result | having |
| Median and percentiles | include_quantile_suite |
| Chart | For “plot this,” pass the previous metric_query query_spec to metric_chart_query with visual fields and render. Encode every grouping dimension using axes, series and facets. If a coarser chart is needed, ask before dropping dimensions. Use tile_query for an authored tile. |

3. Keep the server's numbers intact. Formatting, rounding, sorting returned rows and stating which of two returned values is larger are fine. Summing, averaging, dividing or subtracting returned rows is a recalculation: replace it with another call. This holds for additive metrics too, because include_total and share_of_total return the same figures without a transcription step. For a metric that is not additive, report a group's value next to the total instead of a share. A page with next_offset is partial, so page through it or narrow the query before drawing a conclusion about the whole result. Workspace files such as aggregate Parquet, DuckDB exports and catalog YAML are storage, not an interface: leave them to the server, including when you have shell access. Use sql_query only for a question the metric tools cannot express, and say that the figure came from SQL.

4. If no tool call returns the figure the user wants, say which part is unavailable and offer the closest available metric or breakdown. If the user still asks for your own arithmetic, show it separately and label it as your calculation, not a Value Stream figure.

5. Report the value with its metric name, filters and period, and the freshness when the tool returns it. Mention ignored_filters, overridden_filters and warnings when they are non-empty, because the result then differs from the request. Distinct counts are estimates, so present them as approximate. On an error, follow its remediation. For aggregate errors call workspace_status_tool before retrying.


6. Support trend descriptions with returned comparison fields, or quote the two period values and their coverage. Describe a ROC AUC group as small or thin only when positive and negative observation counts are available for the same filters, dates and grouping. Otherwise report the AUC and leave sample size unspecified.

7. Answer workspace and catalog questions from provenance.workspace, catalog_hash, source_id and processor_id in the query response. Use freshness and aggregate creation timestamps for their stated purposes.
