# Value Stream

Value Stream is a configuration-driven, aggregate-first business intelligence platform. It ingests file-based exports (typically Pega CDH Interaction History and Product Holdings), reduces them to small mergeable sufficient statistics, and serves business reports and dashboards only from those persisted aggregates. Aggregate-first is the preferred storage shape and strict query contract; a bounded processor may retain minimal, versioned, non-queryable acceleration state when exact ingestion would otherwise require repeated source scans.

## Documentation

The docs are the spec and live in [`docs/`](docs/index.md), organized by
tutorials, guides, concepts, and reference, with role-based reading paths on
the home page. Serve them locally with `uv run mkdocs serve`.

- [Documentation home](docs/index.md) — start here; pick your reading path
- [Getting started tutorial](docs/tutorials/getting-started.md) — clean clone to first queried metric
- [Architecture](docs/concepts/architecture.md) and [domain model](docs/concepts/domain-model.md)
- [Replacement design](docs/design/replacement-design.md) — master design (storage, DSL, APIs)
- [CLI reference](docs/reference/cli.md)

## From Streams to Decisions on Medium

1. [Don’t Store Every Event](https://medium.com/@gregorysen/from-streams-to-decisions-part-1-dont-store-every-event-e9062291e826)
2. [Build the Metric Before the Dashboard](https://medium.com/@gregorysen/from-streams-to-decisions-part-2-build-the-metric-before-the-dashboard-c4f0ab3f44ae)
3. [When Should We Stop Showing an Offer?](https://medium.com/@gregorysen/from-streams-to-decisions-part-3-when-should-we-stop-showing-an-offer-efc879ed398e)

## Quickstart

Requires Python 3.13+ and [`uv`](https://docs.astral.sh/uv/).

```sh
uv sync --all-extras
uv run valuestream --help
uv run valuestream validate examples/demo
```

`examples/demo` ships its catalog only; the
[getting started tutorial](docs/tutorials/getting-started.md) shows how to
generate demo data, run ingestion, query metrics, and serve the UI:

```sh
uv run valuestream run examples/demo
uv run valuestream query examples/demo VS_Engagement_Rate --by Channel --grain Day
uv run valuestream serve examples/demo --port 8501 --headless
```

For a larger legacy-migration example, `examples/fat` contains a catalog-only
FAT workspace with two sources, all currently viable aggregate-first processor
families for those sources, and broad business KPI/report coverage. See its
[workspace notes](examples/fat/README.md) before supplying source exports.

## Tests and Quality

```sh
uv run ruff check .
uv run ruff format --check .
uv run python scripts/mypy_gate.py
uv run mypy
uv run pytest -m "not bench and not slow"
uv run mkdocs build --strict
```

Install all test dependencies with `uv sync --all-extras` before running
these checks. The mypy gate compares diagnostics in `src` against
`mypy-baseline.txt`. The reviewed baseline is empty, so any source error fails
the gate. Run `uv run mypy` to check both `src` and `tests` using `mypy.ini`.

## License

This project is licensed under the MIT License.
