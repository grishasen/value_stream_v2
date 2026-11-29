# CLI Reference

The `valuestream` command line, transcribed from `src/valuestream/cli.py`.
Run any command with `-h`/`--help` for the live version; if this page and the
CLI ever disagree, the CLI is right and this page has a doc bug.

Global options:

| Option | Meaning |
|---|---|
| `-V`, `--version` | Print version and exit |
| `--logging-config PATH` | Logging config YAML file; uses the bundled config when omitted |

The bundled console logger writes to stderr and colors only the timestamp,
severity, and module when stderr is an interactive terminal. Its light/dark
palettes mirror the application chrome and Plotly qualitative colors. Redirected
output, `TERM=dumb`, and environments containing `NO_COLOR` remain plain text;
`FORCE_COLOR=1` forces ANSI color, and `VALUESTREAM_LOG_THEME=light|dark`
overrides terminal-background detection. A custom `--logging-config` remains
authoritative and is not recolored unless it selects the Value Stream color
handler itself.

Conventions: `WORKSPACE` is a workspace directory containing `catalog/`.
Commands exit 0 on success and non-zero on failure, so they are safe to gate
scripts and cron jobs on.

## validate

```sh
uv run valuestream validate WORKSPACE
```

Loads the catalog from `WORKSPACE/catalog/`, validates each YAML against its
JSON Schema, type-checks every expression in transforms/processors/metrics,
and prints a structured pass/fail summary (errors and warnings with
locations). Exit code 0 on success, 1 on failure.

## probe

```sh
uv run valuestream probe WORKSPACE SOURCE_ID [--limit N]
```

Inspects a source after discovery and transforms: chunk and file counts,
calendar columns, the transformed schema, and sample rows.

| Option | Default | Meaning |
|---|---|---|
| `--limit N` | `10` | Sample rows to show |

## run

```sh
uv run valuestream run WORKSPACE [SOURCE_ID] [--force] [--parallel N]
```

Runs ingestion for one source, or all sources when `SOURCE_ID` is omitted.
Prints per-source and per-chunk results (ok/skipped/failed, rows kept, files
written, elapsed time).

| Option | Default | Meaning |
|---|---|---|
| `--force` | off | Process chunks even if the ledger says they are done; prior aggregate files are not deleted |
| `--parallel N` | `1` | Number of chunk worker processes |

For a guarded rebuild that removes old physical aggregates only after all
selected sources succeed, use **Data Load → Rebuild from scratch**. `--force`
alone is intentionally non-destructive.

## query

```sh
uv run valuestream query WORKSPACE METRIC_NAME [options]
```

Queries a metric from aggregate parquet and prints the resulting frame.

| Option | Default | Meaning |
|---|---|---|
| `--by COLUMN` | — | Column to group by; repeatable |
| `--where KEY=VALUE` | — | Filter by column; repeatable, comma-separate values for an in-list |
| `--grain GRAIN` | `daily` | Query grain; coarser buckets are rolled up from stored aggregates |
| `--from YYYY-MM-DD` | — | Inclusive start date |
| `--to YYYY-MM-DD` | — | Inclusive end date |
| `--raw` | off | Include underlying aggregate state columns |

## serve

```sh
uv run valuestream serve WORKSPACE [--port N] [--browser/--headless]
```

Starts the Streamlit dashboard UI for a workspace.

| Option | Default | Meaning |
|---|---|---|
| `--port N` | `8501` | Streamlit server port |
| `--browser/--headless` | `--browser` | Open a browser, or run headless |

## serve-mcp

```sh
uv run valuestream serve-mcp WORKSPACE [--enable-sql] [--enable-authoring]
```

Starts MCP for one fixed workspace. Requires the `ai` extra
(`uv sync --extra ai`). Both transports expose the same tools, resources, and
prompts. Governed SQL is absent unless `--enable-sql` is passed.

| Option | Default / behavior |
|---|---|
| `--transport stdio\|http` | `stdio`; `http` serves Streamable HTTP at `/mcp` |
| `--host` | HTTP bind address, `127.0.0.1` |
| `--port` | HTTP port, `8001` (1–65535) |
| `--token` | HTTP token; otherwise `VALUESTREAM_MCP_TOKEN`. Required even on localhost; empty/whitespace-containing tokens are rejected |
| `--allowed-host` | Repeatable extra Host header value, e.g. `metrics.example.com` or `metrics.example.com:443`. Loopback and a concrete bind host are allowed automatically, with or without a port; wildcard binds (`0.0.0.0`, `::`) require an explicit allowed host |
| `--allowed-origin` | Repeatable allowed Origin value, e.g. `https://client.example.com` (the SDK also supports an explicit `:*` port suffix). Origins are rejected unless listed; requests without Origin are accepted |
| `--enable-sql` | Off; enables bounded read-only aggregate SQL tools |
| `--enable-authoring` | Off; enables sample-backed catalog draft/review/apply tools and startup in an absent/empty workspace |
| `--render-dir` | HTML render output directory; defaults to the system temp directory |

HTTP options require `--transport http`. The MCP token environment variable
does not change stdio behavior. HTTP is a single Uvicorn worker with SDK
stateless handling and JSON responses. It is separate from `serve-api`.
Tools are listed in the [API & MCP reference](api-and-mcp.md); launch and
connection instructions are in [MCP clients](../guides/users/mcp-clients.md).

## install-skills

```sh
uv run valuestream install-skills [PROJECT_DIR] [--client claude|codex|agents|opencode]
```

Copies the packaged agent skills (`valuestream-analytics` and
`valuestream-catalog-authoring`) into a project so a coding agent opened there
loads them. `PROJECT_DIR` defaults to the current directory. Existing copies are
overwritten. The command needs no optional extra.

| `--client` | Directory |
|---|---|
| `claude` | `.claude/skills/` |
| `codex`, `agents` | `.agents/skills/` |
| `opencode` | `.opencode/skills/` |

The option is repeatable. Without it the command writes `.claude/skills/` and
`.agents/skills/`. OpenCode also reads both of those, so `--client opencode` is
needed only for a project that keeps OpenCode skills separate. The skills are
described in the [API & MCP reference](api-and-mcp.md#agent-skills).

## serve-api

```sh
uv run valuestream serve-api WORKSPACE [--host H] [--port N] [--token T] [--enable-sql]
```

Starts the read-only HTTP API. Requires the `api` extra
(`uv sync --extra api`).

| Option | Default | Meaning |
|---|---|---|
| `--host H` | `127.0.0.1` | Bind address; non-loopback binds require a token |
| `--port N` | `8000` | Port |
| `--token T` | `$VALUESTREAM_API_TOKEN` | Bearer token required on every request (except `/health`) |
| `--enable-sql` | off | Expose governed aggregate SQL endpoints |

## export-duckdb

```sh
uv run valuestream export-duckdb WORKSPACE [--grain G] [--output PATH] [--replace/--no-replace]
```

Exports one materialized DuckDB table per metric at a selected grain, through
the same metric query layer as the UI. Prints exported tables, rows, and any
skipped metrics with reasons.

| Option | Default | Meaning |
|---|---|---|
| `--grain G` | `summary` | Metric grain to export |
| `--output PATH` | `meta/metric_export_<grain>.duckdb` | Target DuckDB file |
| `--replace/--no-replace` | `--replace` | Replace an existing export file |

## generate-pega-dummy

```sh
uv run valuestream generate-pega-dummy --source SAMPLE --output-dir DIR --start-date YYYY-MM-DD (--days N | --end-date YYYY-MM-DD) [options]
```

Generates synthetic Pega-shaped interaction-history Parquet data, deriving the
schema from a real export sample.

| Option | Default | Meaning |
|---|---|---|
| `--source PATH` | required | Pega JSON/NDJSON export, or zip/gzip/tar.gz archive of JSON records |
| `--output-dir DIR` | required | One Parquet file per generated day is written here |
| `--start-date` | required | Inclusive start date |
| `--end-date` / `--days N` | one required | Inclusive end date, or number of days (mutually exclusive) |
| `--rows-per-day N` | `1000000` | Rows per generated day |
| `--batch-size N` | `100000` | Generation batch size |
| `--customer-count N` | `250000` | Distinct synthetic customers |
| `--positive-rate F` | `0.12` | Share of rows with `pyOutcome=Clicked` |
| `--seed N` | `13` | Random seed |
| `--file-prefix S` | `pega_interactions` | Output filename prefix |
| `--compression S` | `zstd` | Parquet compression |
| `--overwrite` | off | Replace existing generated files for the same days |

## vacuum

```sh
uv run valuestream vacuum WORKSPACE [--tmp/--no-tmp] [--dry-run]
```

Prunes superseded aggregate files and orphan reader temp directories, then
refreshes the aggregate DuckDB views.

| Option | Default | Meaning |
|---|---|---|
| `--tmp/--no-tmp` | `--tmp` | Also remove orphan reader temp directories |
| `--dry-run` | off | Report deletions without removing files |
