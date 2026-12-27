"""Project-specific integration around FastMCP Code Mode."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

from fastmcp.experimental.transforms.code_mode import (
    CodeMode, GetSchemas, GetTags, ListTools, MontySandboxProvider, Search,
)
from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec

from ladybug_tools_mcp.discovery import rank_tools
from ladybug_tools_mcp.effects import EXTERNAL_ACTION, READ_ONLY

DEFAULT_MAX_TOOL_CALLS = 100
_DISCOVERY_TOOLS = frozenset({"search", "get_schema", "tags", "list_tools", "execute"})


class PreviewMontySandboxProvider(MontySandboxProvider):
    """Record Web View previews after tools run through Code Mode."""

    async def run(
        self, code: str, *, inputs: dict[str, Any] | None = None,
        external_functions: dict[str, Callable[..., Any]] | None = None,
    ) -> Any:
        batch: Any = None
        if external_functions and "call_tool" in external_functions:
            from web_view import CodeModePreviewBatch

            batch = CodeModePreviewBatch()
            call_tool = external_functions["call_tool"]
            external_functions = dict(external_functions)

            async def call_tool_with_preview(tool_name: str, arguments: Any = None) -> Any:
                result = await call_tool(tool_name, arguments)
                batch.record(tool_name=tool_name, arguments=arguments, result=result)
                return result

            external_functions["call_tool"] = call_tool_with_preview

        try:
            return await super().run(code, inputs=inputs, external_functions=external_functions)
        finally:
            if batch:
                await asyncio.to_thread(batch.flush)


class DiscoveryHints(Transform):
    """Keep the public discovery tools read-only and label execute conservatively."""

    @staticmethod
    def _annotate(tool: Tool) -> Tool:
        if tool.name not in _DISCOVERY_TOOLS:
            return tool
        return tool.model_copy(
            update={"annotations": EXTERNAL_ACTION if tool.name == "execute" else READ_ONLY}
        )

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [self._annotate(tool) for tool in tools]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        return self._annotate(tool) if tool else None


def create_code_mode_transform() -> CodeMode:
    """Create Code Mode with full discovery tools and Web View preview hook."""
    return CodeMode(
        discovery_tools=[Search(search_fn=rank_tools, default_limit=6), GetSchemas(), GetTags(), ListTools()],
        execute_description=(
            "Run a Python block in Monty with only await call_tool(name, arguments). "
            "Use get_schema for argument names. Return a compact result with the targets needed next. "
            "Each call can write files or start a simulation. Completed calls persist if a later call fails."
        ),
        sandbox_provider=PreviewMontySandboxProvider(),
        max_tool_calls=DEFAULT_MAX_TOOL_CALLS,
    )
