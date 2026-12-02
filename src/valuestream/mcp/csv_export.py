"""Full metric result exports, scoped to the serving workspace."""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import polars as pl
from pydantic_core import to_jsonable_python

from valuestream.reporting.render import RENDER_RETENTION_SECONDS, write_render


def export_directory(renders: Path, workspace: Path) -> Path:
    return renders / hashlib.sha256(str(workspace).encode()).hexdigest()


def export_csv(rows: pl.DataFrame, directory: Path) -> dict[str, Any]:
    # CSV has no nested type. Preserve curve points and top-K lists as JSON cells.
    nested = [name for name, dtype in rows.schema.items() if dtype.is_nested()]
    if nested:
        rows = rows.with_columns(
            pl.Series(
                name,
                [
                    json.dumps(to_jsonable_python(value), ensure_ascii=False)
                    if value is not None
                    else None
                    for value in rows[name].to_list()
                ],
                dtype=pl.String,
            )
            for name in nested
        )
    path = write_render(rows.write_csv, directory=directory, stem=uuid4().hex, suffix="csv")
    return {
        "uri": f"valuestream://exports/{path.name}",
        "path": str(path),
        "mime_type": "text/csv",
        "scope": "full_result",
        "exported_rows": rows.height,
    }


def read_export(directory: Path, filename: str) -> str:
    if not re.fullmatch(
        r"valuestream-render-[0-9a-f]{32}-[0-9]{8}T[0-9]{6}-[a-z0-9_]{8}\.csv", filename
    ):
        raise ValueError("Invalid CSV export identifier")
    path = directory / filename
    if (
        path.is_symlink()
        or not path.is_file()
        or time.time() - path.stat().st_mtime >= RENDER_RETENTION_SECONDS
    ):
        raise ValueError(
            "CSV export unavailable or expired. Run metric_query with format='csv' again."
        )
    return path.read_bytes().decode("utf-8")
