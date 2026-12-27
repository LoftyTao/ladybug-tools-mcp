"""FastMCP server factory for Ladybug Tools MCP."""

import asyncio
import logging
import os
from pathlib import Path
from typing import Literal

from fastmcp import FastMCP
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.transforms import Transform
from fastmcp.server.transforms.visibility import Visibility
from fastmcp.skills import Skill
from fastmcp.skills.provider import SkillCatalogProvider
from fastmcp.tools import ToolResult

from ladybug_tools_mcp import __version__
from ladybug_tools_mcp.code_mode import DiscoveryHints, create_code_mode_transform
from ladybug_tools_mcp.registry import register_tools
from ladybug_tools_mcp.workflows import register_workflows

SKILL_PATH = Path(__file__).resolve().parent / "resources" / "skills" / "ladybug-tools"
if not SKILL_PATH.is_dir():
    SKILL_PATH = Path(__file__).resolve().parents[2] / ".agents" / "skills" / "ladybug-tools"


class _NativePreview(Middleware):
    """Direct calls have one preview boundary per request, without a Monty batch."""

    async def on_call_tool(self, context: MiddlewareContext, call_next: CallNext) -> ToolResult:
        result = await call_next(context)
        if isinstance(result, ToolResult) and not result.is_error and isinstance(result.structured_content, dict):
            try:
                from web_view import maybe_record_code_mode_preview

                await asyncio.to_thread(
                    maybe_record_code_mode_preview,
                    tool_name=context.message.name,
                    arguments=context.message.arguments,
                    result=result.structured_content,
                )
            except Exception:
                logging.getLogger(__name__).debug("Rune preview unavailable", exc_info=True)
        return result


def create_mcp(*, tool_mode: Literal["code", "native"] | None = None) -> FastMCP:
    """Expose one registry as Code Mode by default or as native MCP tools."""
    mode = tool_mode if tool_mode is not None else os.getenv("LBT_MCP_TOOL_MODE", "code")
    if mode not in ("code", "native"):
        raise ValueError("LBT_MCP_TOOL_MODE must be 'code' or 'native'.")
    providers = []
    if SKILL_PATH.exists():
        providers.append(SkillCatalogProvider([Skill.from_directory(SKILL_PATH)]))

    transforms: list[Transform] = [Visibility(False, tags={"debug", "internal", "experimental"})]
    instructions = (
        "Use GD_List or GD_Get to locate an existing Garden. Create one only when needed. "
        "Pass garden_root and the returned model_target, object or run_target intact. "
        "Use GD_Poll_Run for background work. Check report.status, outputs and units before interpreting results. "
        "Read lbt://guides/workflows for examples."
    )
    if mode == "code":
        transforms.extend([create_code_mode_transform(), DiscoveryHints()])
        instructions = (
            "Search by English or Chinese task or exact tool name. Use get_schema, then execute "
            "with await call_tool(name, arguments). Return only useful fields and reusable targets. "
            + instructions
        )

    mcp = FastMCP(
        "Ladybug Tools MCP",
        instructions=instructions,
        description="Model, simulate and inspect building performance with Ladybug Tools and Garden projects.",
        version=__version__,
        providers=providers,
        transforms=transforms,
        middleware=[_NativePreview()] if mode == "native" else [],
        cache_ttl=60,
        cache_scope="private",
        on_duplicate="error",
        strict_input_validation=True,
        mask_error_details=False,
    )
    register_tools(mcp)
    register_workflows(mcp)
    return mcp


_DEFAULT_MCP: FastMCP | None = None


def __getattr__(name: str):
    """Build the default module-level server lazily when accessed."""
    global _DEFAULT_MCP
    if name == "mcp":
        if _DEFAULT_MCP is None:
            _DEFAULT_MCP = create_mcp()
        return _DEFAULT_MCP
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    create_mcp().run(show_banner=False)
