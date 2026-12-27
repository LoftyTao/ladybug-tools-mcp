"""Shared public contract helpers and Pydantic schemas for Ladybug Tools MCP tools."""

from __future__ import annotations

from typing import Any, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    SerializerFunctionWrapHandler,
    model_serializer,
)
from pydantic_core import CoreSchema

from garden.contracts import (
    ArtifactTargetRef,
    BuildingModelTargetRef,
    BuildingObjectTargetRef,
    DataCollectionTargetRef,
    GardenTargetRef,
    IronbugModelTargetRef,
    LibraryObjectTargetRef,
    MappingReadMixin,
    RunTargetRef,
    SkyTargetRef,
    WeatherTargetRef,
    dump_input,
    make_artifact_receipt,
    make_garden_properties_library_target,
    make_garden_target,
    make_garden_version_target,
    make_persistence_receipt,
    make_report,
)

T = TypeVar("T", bound=BaseModel)


def make_flowerpot(
    *,
    kind: str,
    label: str,
    target: dict[str, Any] | None = None,
    payload_context: dict[str, Any] | None = None,
    platform: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the minimal opaque Flowerpot shape."""
    return {
        "type": "Flowerpot",
        "schema_version": "1",
        "kind": kind,
        "label": label,
        "target": target or {},
        "payload_context": payload_context or {},
        "platform": platform or {},
    }


def dump_target(target: BaseModel | dict[str, Any] | None) -> dict[str, Any] | None:
    """Convert an optional target ref model or dict into a plain dict."""
    return dump_input(target)


def dump_targets(targets: list[BaseModel | dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """Convert an optional list of targets into plain dicts."""
    return dump_input(targets)


def dump_models(items: list[Any] | None) -> list[dict[str, Any]] | None:
    """Convert a list of Pydantic models or dict-like payloads into plain dicts."""
    if items is None:
        return None
    return [
        item.model_dump(exclude_none=True) if isinstance(item, BaseModel) else dump_input(dict(item))
        for item in items
    ]


def validate_output(model_cls: type[T], payload: Any) -> T:
    """Validate and coerce a tool payload into a Pydantic output model instance."""
    if isinstance(payload, model_cls):
        return payload
    return model_cls.model_validate(payload)


class FlowerpotRef(MappingReadMixin, BaseModel):
    """Typed reference for opaque Flowerpot handoff envelopes."""

    model_config = ConfigDict(extra="allow")

    type: str | None = Field(default=None, description="Envelope type marker, typically 'Flowerpot'.")
    schema_version: str | None = Field(default=None, description="Flowerpot schema version.")
    kind: str | None = Field(default=None, description="Flowerpot kind discriminator.")
    label: str | None = Field(default=None, description="Human-readable Flowerpot label.")
    target: dict[str, Any] | None = Field(default=None, description="Referenced Garden target metadata.")
    payload_context: dict[str, Any] | None = Field(default=None, description="Contextual payload metadata.")
    platform: dict[str, Any] | None = Field(default=None, description="Target platform metadata.")

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> dict[str, Any]:
        """Emit a compact object schema while preserving runtime FlowerpotRef validation."""
        return {
            "type": "object",
            "title": cls.__name__,
            "additionalProperties": True,
        }


_BASE_COMPACT_UNION_KEYS = frozenset({
    "type",
    "items",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
})
_OBJECT_COMPACT_UNION_KEYS = _BASE_COMPACT_UNION_KEYS | frozenset({
    "properties",
    "required",
    "additionalProperties",
    "description",
})


def compact_schema_unions(
    node: dict[str, Any],
    *,
    allowed_keys: frozenset[str] = _BASE_COMPACT_UNION_KEYS,
    preserve_object_additional_properties: bool = False,
) -> None:
    """Shorten simple disjoint unions in a JSON schema node without changing validity."""
    if node.get("additionalProperties") is True and (
        not preserve_object_additional_properties or "properties" not in node
    ):
        node.pop("additionalProperties", None)
    if isinstance(node.get("items"), dict):
        compact_schema_unions(
            node["items"],
            allowed_keys=allowed_keys,
            preserve_object_additional_properties=preserve_object_additional_properties,
        )
    branches = node.get("anyOf")
    if not isinstance(branches, list) or not branches:
        return
    for branch in branches:
        if isinstance(branch, dict):
            compact_schema_unions(
                branch,
                allowed_keys=allowed_keys,
                preserve_object_additional_properties=preserve_object_additional_properties,
            )
    # Only merge disjoint primitive/container types with type-specific constraints.
    # Keep enums, references, overlapping alternatives, and complex unions intact.
    types = [branch.get("type") if isinstance(branch, dict) else None for branch in branches]
    if (
        all(isinstance(kind, str) for kind in types)
        and len(set(types)) == len(types)
        and not ({"integer", "number"} <= set(types))
        and all(isinstance(branch, dict) and not (branch.keys() - allowed_keys) for branch in branches)
    ):
        del node["anyOf"]
        for branch in branches:
            node.update(branch)
        node["type"] = types


def _compact_object_properties(schema: dict[str, Any]) -> None:
    props = schema.get("properties")
    if not isinstance(props, dict):
        return
    for prop in props.values():
        if isinstance(prop, dict):
            compact_schema_unions(
                prop,
                allowed_keys=_OBJECT_COMPACT_UNION_KEYS,
                preserve_object_additional_properties=True,
            )
            prop.pop("title", None)
            if prop.get("default") is None:
                prop.pop("default", None)


class _CompactSchemaModel(MappingReadMixin, BaseModel):
    """Base model emitting compact JSON Schema while preserving runtime validation."""

    model_config = ConfigDict(extra="allow")

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> dict[str, Any]:
        schema = handler(core_schema)
        resolved = handler.resolve_ref_schema(schema)
        if isinstance(resolved, dict):
            _compact_object_properties(resolved)
        return schema


class ToolReportModel(_CompactSchemaModel):
    """Compact tool report returned alongside structured payloads."""

    status: str = "ok"
    message: str = ""
    warnings: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


class PersistenceReceiptModel(_CompactSchemaModel):
    """Receipt describing Garden persistence and base-model mutations."""

    status: str = "ok"
    garden_id: str | None = None
    base_honeybee_model_changed: bool = False
    base_dragonfly_model_changed: bool = False
    base_fairyfly_model_changed: bool = False
    warnings: list[str] = Field(default_factory=list)
    model_target: dict[str, Any] = Field(default_factory=dict)
    persisted_path: str | None = None
    change_summary: dict[str, Any] = Field(default_factory=dict)


class ArtifactReceiptModel(_CompactSchemaModel):
    """Receipt describing a generated Garden artifact."""

    status: str = "ok"
    garden_id: str | None = None
    artifact_type: str | None = None
    artifact_path: str | None = None
    absolute_path: str | None = None
    source: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class ToolResultModel(_CompactSchemaModel):
    """Base structured MCP tool output envelope."""

    garden_root: str | None = None
    status: str | None = None
    summary_view: dict[str, Any] | None = None
    report: ToolReportModel | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_none_fields(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if not isinstance(data, dict):
            return data
        return {
            key: value
            for key, value in data.items()
            if value is not None or key in self.model_fields_set
        }


class MutationResultModel(ToolResultModel):
    """Output envelope for tools that create or mutate Garden-managed models/assets."""

    target: dict[str, Any] | None = None
    targets: list[dict[str, Any]] | dict[str, Any] | None = None
    model_target: dict[str, Any] | None = None
    units: str | dict[str, Any] | list[Any] | None = None
    persistence_receipt: PersistenceReceiptModel | None = None


class ArtifactResultModel(ToolResultModel):
    """Output envelope for tools that export or generate Garden artifacts."""

    target: dict[str, Any] | None = None
    targets: list[dict[str, Any]] | dict[str, Any] | None = None
    model_target: dict[str, Any] | None = None
    model_targets: list[dict[str, Any]] | None = None
    run_target: dict[str, Any] | None = None
    outputs: dict[str, Any] | list[Any] | None = None
    units: str | dict[str, Any] | list[Any] | None = None
    artifact_receipt: ArtifactReceiptModel | None = None
    persistence_receipt: PersistenceReceiptModel | None = None


class RunResultModel(ToolResultModel):
    """Output envelope for simulation and analysis run tools."""

    run_id: str | None = None
    target: dict[str, Any] | None = None
    run_target: dict[str, Any] | None = None
    model_target: dict[str, Any] | None = None
    outputs: dict[str, Any] | list[Any] | None = None
    units: str | dict[str, Any] | list[Any] | None = None
    persistence_receipt: PersistenceReceiptModel | None = None


class QueryResultModel(ToolResultModel):
    """Output envelope for search, inspect, and listing tools."""

    target: dict[str, Any] | None = None
    targets: list[dict[str, Any]] | dict[str, Any] | None = None
    model_target: dict[str, Any] | None = None
    run_target: dict[str, Any] | None = None
    matches: list[dict[str, Any]] | None = None
    outputs: dict[str, Any] | list[Any] | None = None
    units: str | dict[str, Any] | list[Any] | None = None
    count: int | None = None


class ValidationResultModel(ToolResultModel):
    """Output envelope for validation and check tools."""

    valid: bool | None = None
    is_valid: bool | None = None
    target: dict[str, Any] | None = None
    model_target: dict[str, Any] | None = None
    errors: list[Any] | None = None
    warnings: list[Any] | None = None
    issues: list[Any] | None = None


class RuntimeConfigResultModel(ToolResultModel):
    """Output envelope for LB_Get_Runtime_Config."""

    missing_engine_guidance: list[dict[str, Any]] | None = None
    runtime_requirement_guidance: dict[str, Any] | None = None


__all__ = [
    "ArtifactReceiptModel",
    "ArtifactResultModel",
    "ArtifactTargetRef",
    "BuildingModelTargetRef",
    "BuildingObjectTargetRef",
    "DataCollectionTargetRef",
    "FlowerpotRef",
    "GardenTargetRef",
    "IronbugModelTargetRef",
    "LibraryObjectTargetRef",
    "MappingReadMixin",
    "MutationResultModel",
    "PersistenceReceiptModel",
    "QueryResultModel",
    "RunResultModel",
    "RunTargetRef",
    "RuntimeConfigResultModel",
    "SkyTargetRef",
    "ToolReportModel",
    "ToolResultModel",
    "ValidationResultModel",
    "WeatherTargetRef",
    "compact_schema_unions",
    "dump_input",
    "dump_models",
    "dump_target",
    "dump_targets",
    "make_artifact_receipt",
    "make_flowerpot",
    "make_garden_properties_library_target",
    "make_garden_target",
    "make_garden_version_target",
    "make_persistence_receipt",
    "make_report",
    "validate_output",
]
