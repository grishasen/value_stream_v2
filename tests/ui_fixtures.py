"""Small context doubles shared by Streamlit tests and isolated AppTest scripts."""

from collections.abc import Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TypedDict, Unpack
from unittest.mock import Mock

from streamlit.testing.v1 import AppTest

from valuestream.config.model import Catalog
from valuestream.config.validate import CatalogValidationResult
from valuestream.ui.context import ValueStreamContext


class _ContextFields(TypedDict, total=False):
    workspace: Path | str
    catalog: Catalog | SimpleNamespace
    validation: CatalogValidationResult | SimpleNamespace
    catalog_hash: str


def stub_context(**attributes: Unpack[_ContextFields]) -> ValueStreamContext:
    """Expose only the fields supplied by the test, failing on unexpected reads."""
    if "workspace" in attributes:
        attributes["workspace"] = Path(attributes["workspace"])
    return Mock(spec_set=list(attributes), **attributes)


def app_test[**P](render: Callable[P, None], *args: P.args, **kwargs: P.kwargs) -> AppTest:
    """Run a test page with its module imports available on every Streamlit rerun."""

    # AppTest copies only the entry function's source into an isolated script.
    # Pass the original callable to that script so it keeps its module globals.
    def run(callback):
        callback()

    return AppTest.from_function(run, args=(partial(render, *args, **kwargs),))
