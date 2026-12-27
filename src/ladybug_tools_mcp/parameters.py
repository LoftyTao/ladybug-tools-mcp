"""Publish a validated Garden argument model as flat, named MCP arguments."""

from __future__ import annotations

from collections.abc import Callable
from inspect import Parameter, Signature
from typing import Annotated, Any, get_type_hints

from fastmcp import FastMCP
from fastmcp.tools import FunctionTool
from pydantic import BaseModel, Field

from ladybug_tools_mcp.contracts import compact_schema_unions


def _compact_output_schema(schema: dict[str, Any] | None) -> None:
    """Collapse nullable object unions in output schemas without changing validity."""
    if not isinstance(schema, dict):
        return
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        defs = {}

    def _walk(node: dict[str, Any]) -> None:
        props = node.get("properties")
        if not isinstance(props, dict):
            return
        for prop in props.values():
            if not isinstance(prop, dict):
                continue
            branches = prop.get("anyOf")
            if isinstance(branches, list) and len(branches) == 2:
                null_branches = [b for b in branches if isinstance(b, dict) and b == {"type": "null"}]
                other_branches = [b for b in branches if b != {"type": "null"}]
                if len(null_branches) == 1 and len(other_branches) == 1 and isinstance(other_branches[0], dict):
                    other = other_branches[0]
                    ref = other.get("$ref")
                    if isinstance(ref, str) and ref.startswith("#/$defs/"):
                        def_name = ref.split("/", 2)[-1]
                        resolved = defs.get(def_name)
                        if isinstance(resolved, dict) and resolved.get("type") == "object":
                            other = resolved
                    if other.get("type") == "object":
                        merged = dict(other)
                        merged.pop("description", None)
                        merged.pop("title", None)
                        merged["type"] = ["object", "null"]
                        prop.clear()
                        prop.update(merged)
            _walk(prop)

    _walk(schema)
    schema.pop("description", None)
    if defs:
        serialized = str({k: v for k, v in schema.items() if k != "$defs"})
        for key in list(defs):
            if f"#/$defs/{key}" not in serialized:
                defs.pop(key, None)
        if not defs:
            schema.pop("$defs", None)


def register_flat_tool(
    mcp: FastMCP,
    *,
    args_model: type[BaseModel],
    handler: Callable[[dict[str, Any]], BaseModel],
    name: str,
    **options: Any,
) -> None:
    """Keep the Python call, FastMCP validation and published defaults in sync."""
    params = []
    for key, field in args_model.model_fields.items():
        if field.default_factory is not None or not field.description:
            raise ValueError(f"{name}.{key} requires a description and a static default if optional.")
        params.append(Parameter(
            key, Parameter.POSITIONAL_OR_KEYWORD,
            annotation=Annotated[field.rebuild_annotation(), Field(description=field.description)],
            default=Parameter.empty if field.is_required() else field.default,
        ))
    result = get_type_hints(handler)["return"]
    signature = Signature(params, return_annotation=result)

    def invoke(*args: Any, **kwargs: Any) -> BaseModel:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        return handler(dict(bound.arguments))

    invoke.__name__ = name
    invoke.__signature__ = signature  # type: ignore[attr-defined]
    invoke.__annotations__ = {p.name: p.annotation for p in params} | {"return": result}
    tool = FunctionTool.from_function(invoke, name=name, **options)
    for field_schema in tool.parameters["properties"].values():
        compact_schema_unions(field_schema)
        field_schema.pop("title", None)
        # Omission is already encoded by "required". Preserve explicit null in
        # the allowed types as well as all non-null defaults, including False/0.
        if field_schema.get("default") is None:
            field_schema.pop("default", None)
    _compact_output_schema(tool.output_schema)
    mcp.add_tool(tool)
