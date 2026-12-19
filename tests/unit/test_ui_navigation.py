"""Focused tests for the Streamlit shell navigation metadata."""

from __future__ import annotations

import logging
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from streamlit.runtime.forward_msg_queue import ForwardMsgQueue
from streamlit.testing.v1 import AppTest, local_script_runner

from tests.ui_fixtures import stub_context
from valuestream.ui import shell
from valuestream.ui.views import build as build_page
from valuestream.utils import logger as log_utils


def test_navigation_sections_group_pages_in_declared_order() -> None:
    pages = [
        shell.NavigationPage("Home", "Home", ":material/home:", lambda: None),
        shell.NavigationPage("Workspace", "Reports", ":material/area_chart:", lambda: None),
        shell.NavigationPage("Workspace", "Chat With Data", ":material/chat:", lambda: None),
    ]

    sections = shell._navigation_sections(pages)

    assert list(sections) == ["Home", "Workspace"]
    assert [page.title for page in sections["Workspace"]] == ["Reports", "Chat With Data"]


def test_navigation_search_matches_section_or_title() -> None:
    pages = [
        shell.NavigationPage("Home", "Home", ":material/home:", lambda: None),
        shell.NavigationPage("Workspace", "Reports", ":material/area_chart:", lambda: None),
        shell.NavigationPage("Workspace", "Chat With Data", ":material/chat:", lambda: None),
        shell.NavigationPage("Settings", "Catalog", ":material/database:", lambda: None),
    ]

    by_section = shell._navigation_sections(pages, query="workspace")
    by_title = shell._navigation_sections(pages, query="chat")

    assert [page.title for page in by_section["Workspace"]] == ["Reports", "Chat With Data"]
    assert list(by_title) == ["Workspace"]
    assert [page.title for page in by_title["Workspace"]] == ["Chat With Data"]


def test_active_navigation_section_prefers_selected_page_title() -> None:
    sections = {
        "Home": [shell.NavigationPage("Home", "Home", ":material/home:", lambda: None)],
        "Settings": [
            shell.NavigationPage("Settings", "Catalog", ":material/database:", lambda: None)
        ],
    }

    active = shell._active_navigation_section(sections, "Catalog", fallback="Home")

    assert active == "Settings"


def test_active_navigation_section_uses_fallback_or_first_section() -> None:
    sections = {
        "Home": [shell.NavigationPage("Home", "Home", ":material/home:", lambda: None)],
        "Settings": [
            shell.NavigationPage("Settings", "Catalog", ":material/database:", lambda: None)
        ],
    }

    assert shell._active_navigation_section(sections, "", fallback="Settings") == "Settings"
    assert shell._active_navigation_section(sections, "", fallback="Missing") == "Home"


def test_navigation_exposes_authoring_tools_under_configuration(monkeypatch) -> None:
    monkeypatch.setattr(shell, "authoring_v2_enabled", lambda: True)
    context = object()

    pages = shell._navigation_pages(context)  # type: ignore[arg-type]

    configuration_pages = [page.title for page in pages if page.section == "Configuration"]
    assert configuration_pages == [
        "Build",
        "Configuration Builder",
        "AI Configuration Studio",
        "Catalog",
    ]
    assert not [
        page for page in pages if page.section == "Settings" and "Configuration" in page.title
    ]


def test_navigation_flag_hides_build_landing_page(monkeypatch) -> None:
    monkeypatch.setattr(shell, "authoring_v2_enabled", lambda: False)
    context = object()

    pages = shell._navigation_pages(context)  # type: ignore[arg-type]

    assert not [page for page in pages if page.section == "Build"]
    settings = [page.title for page in pages if page.section == "Settings"]
    assert settings == ["Configuration Builder", "AI Configuration Studio"]
    assert [page.title for page in pages if page.section == "Configuration"] == ["Catalog"]


def test_workspace_identity_label_includes_catalog_name_and_directory() -> None:
    context = stub_context(
        workspace=Path("/srv/value-stream/test_config_editor"),
        catalog=SimpleNamespace(pipelines=SimpleNamespace(workspace="fat")),
    )

    assert shell._workspace_identity_label(context) == "fat · test_config_editor"


def test_build_landing_starts_both_authoring_paths_in_the_main_canvas() -> None:
    def app() -> None:
        from tests.ui_fixtures import stub_context  # noqa: PLC0415 - isolated AppTest source
        from valuestream.ui.views import build  # noqa: PLC0415 - isolated AppTest source

        build.render(stub_context())

    rendered = AppTest.from_function(app).run()

    assert not rendered.exception
    assert rendered.title[0].value == "Build"
    assert {button.label for button in rendered.button} >= {
        "Start from sample",
        "Configure manually",
    }
    page_text = " ".join(item.value for item in [*rendered.markdown, *rendered.caption])
    assert "Applying configuration never starts data processing" in page_text


def test_build_sample_choice_enters_studio_before_sample_without_new_journey(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(build_page.ai_config_studio, "render", lambda _ctx: None)

    def app() -> None:
        from tests.ui_fixtures import stub_context  # noqa: PLC0415 - isolated AppTest source
        from valuestream.ui.views import build  # noqa: PLC0415 - isolated AppTest source

        build.render(stub_context())

    rendered = AppTest.from_function(app).run()
    journey = rendered.session_state["vs_authoring_journey_id"]
    rendered = (
        next(button for button in rendered.button if button.label == "Start from sample")
        .click()
        .run()
    )

    assert not rendered.exception
    assert rendered.session_state["vs_authoring_journey_id"] == journey
    studio_entered = caplog.text.index("workflow=ai_studio event=entered")
    sample_chosen = caplog.text.index("workflow=ai_studio event=sample_chosen")
    assert studio_entered < sample_chosen
    assert "event=abandoned" not in caplog.text


@pytest.mark.parametrize(
    ("route", "query", "heading"),
    [
        ("configuration_builder", {"builder_step": "first-report"}, "Connect data"),
        ("reports", {}, "Reports"),
        ("missing-page", {}, None),
    ],
)
def test_direct_link_before_first_navigation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    query: dict[str, str],
    heading: str | None,
) -> None:
    """Only an unknown bookmark should produce a page-not-found dialog on cold start."""
    entry = Path(shell.__file__).with_name("app.py")
    monkeypatch.setattr(sys, "argv", [str(entry), "--workspace", str(tmp_path)])
    monkeypatch.setattr(log_utils, "configure", lambda **kwargs: None)

    # AppTest normally opens the default page and switches by hash afterwards.
    # A browser opening a bookmark sends a page name before it knows any hashes.
    monkeypatch.setattr(
        local_script_runner, "RerunData", partial(local_script_runner.RerunData, page_name=route)
    )
    messages = []
    enqueue = ForwardMsgQueue.enqueue

    def capture(queue, msg):
        messages.append(msg.WhichOneof("type"))
        return enqueue(queue, msg)

    # Page-not-found is a protocol message, invisible in the rendered element tree.
    monkeypatch.setattr(ForwardMsgQueue, "enqueue", capture)
    app = AppTest.from_file(str(entry), default_timeout=15)
    app.query_params.update(query)
    app.run()

    assert not app.exception
    if heading is None:
        assert "page_not_found" in messages
        return
    assert "page_not_found" not in messages
    assert heading in [item.value for item in [*app.title, *app.subheader]]
