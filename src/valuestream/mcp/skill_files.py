"""Packaged agent skills: the one source for MCP serving and local installs.

The Markdown under ``valuestream/mcp/skills`` follows the Agent Skills layout
(``<name>/SKILL.md`` with ``name`` and ``description`` frontmatter), so the same
bytes work for Claude Code, Codex, OpenCode and any client that reads MCP
resources. This module needs no MCP SDK, so the CLI can install skills without
the ``ai`` extra.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

ANALYTICS_SKILL = "valuestream-analytics"
AUTHORING_SKILL = "valuestream-catalog-authoring"
SKILL_NAMES = (ANALYTICS_SKILL, AUTHORING_SKILL)

# Project-relative skill directories each client scans.
CLIENT_SKILL_DIRS = {
    "claude": Path(".claude") / "skills",
    "codex": Path(".agents") / "skills",
    "agents": Path(".agents") / "skills",
    "opencode": Path(".opencode") / "skills",
}


def skill_bytes(name: str) -> bytes:
    """Return the packaged SKILL.md for one skill, byte for byte."""

    if name not in SKILL_NAMES:
        raise ValueError(f"Unknown skill {name!r}. Available: {', '.join(SKILL_NAMES)}")
    return files("valuestream.mcp").joinpath("skills", name, "SKILL.md").read_bytes()


def install_skills(project_dir: str | Path, clients: tuple[str, ...] = ()) -> list[Path]:
    """Copy the packaged skills into a project's client skill directories."""

    unknown = [client for client in clients if client not in CLIENT_SKILL_DIRS]
    if unknown:
        raise ValueError(
            f"Unknown client {unknown[0]!r}. Available: {', '.join(CLIENT_SKILL_DIRS)}"
        )
    written: list[Path] = []
    for directory in dict.fromkeys(
        CLIENT_SKILL_DIRS[client] for client in clients or ("claude", "agents")
    ):
        for name in SKILL_NAMES:
            target = Path(project_dir) / directory / name / "SKILL.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(skill_bytes(name))
            written.append(target)
    return written


__all__ = [
    "ANALYTICS_SKILL",
    "AUTHORING_SKILL",
    "CLIENT_SKILL_DIRS",
    "SKILL_NAMES",
    "install_skills",
    "skill_bytes",
]
