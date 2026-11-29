"""Serve the packaged agent skills through the MCP Skills extension."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Any

import yaml
from mcp.server.context import ServerRequestContext
from mcp.server.extension import Extension, MethodBinding, ResourceBinding
from mcp.server.mcpserver.resources.types import TextResource
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, PaginatedRequestParams, RequestParams

from valuestream.mcp.skill_files import skill_bytes


def skill_uri(name: str) -> str:
    return f"skill://{name}/SKILL.md"


class SkillLookup(RequestParams):
    uri: str


class PackagedSkills(Extension):
    """Advertise the named packaged skills as manifests and Markdown resources."""

    identifier = "io.modelcontextprotocol/skills"

    def __init__(self, names: Sequence[str]) -> None:
        self.texts: dict[str, str] = {}
        self.entries: dict[str, dict[str, Any]] = {}
        for name in names:
            content = skill_bytes(name)
            text = content.decode("utf-8")
            uri = skill_uri(name)
            self.texts[name] = text
            self.entries[uri] = {
                "uri": uri,
                "frontmatter": yaml.safe_load(text.replace("\r\n", "\n").split("---\n", 2)[1]),
                "resources": [
                    {
                        "uri": uri,
                        "digest": f"sha256:{hashlib.sha256(content).hexdigest()}",
                        "size": len(content),
                    }
                ],
            }

    def resources(self) -> Sequence[ResourceBinding]:
        return [
            ResourceBinding(
                TextResource(uri=skill_uri(name), name=name, mime_type="text/markdown", text=text)
            )
            for name, text in self.texts.items()
        ]

    def methods(self) -> Sequence[MethodBinding]:
        return [
            MethodBinding("skills/list", PaginatedRequestParams, self.list_skills),
            MethodBinding("skills/get", SkillLookup, self.get_skill),
        ]

    async def list_skills(
        self, ctx: ServerRequestContext, params: PaginatedRequestParams
    ) -> dict[str, Any]:
        if params.cursor is not None:
            raise MCPError(code=INVALID_PARAMS, message="Unknown skill cursor")
        return {
            "resultType": "complete",
            "skills": list(self.entries.values()),
            "cacheScope": "public",
            "ttlMs": 300000,
        }

    async def get_skill(self, ctx: ServerRequestContext, params: SkillLookup) -> dict[str, Any]:
        if params.uri not in self.entries:
            raise MCPError(code=INVALID_PARAMS, message="Unknown skill URI")
        return {
            "resultType": "complete",
            "skill": self.entries[params.uri],
            "cacheScope": "public",
            "ttlMs": 300000,
        }
