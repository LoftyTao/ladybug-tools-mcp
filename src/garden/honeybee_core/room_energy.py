"""Atomic batch assignment of Honeybee Room Energy properties."""

from __future__ import annotations

from typing import Any

from garden.contracts import make_persistence_receipt, make_report
from garden.honeybee_core.edit import ROOM_ENERGY_FIELDS, execute_honeybee_edit

_ENERGY_FIELD_SET = set(ROOM_ENERGY_FIELDS)
_MAX_IDENTIFIER_SAMPLE = 5


def apply_room_energy_properties(
    *,
    garden_root: str,
    energy_properties: dict[str, Any] | None = None,
    room_targets: list[dict[str, Any]] | None = None,
    room_identifiers: list[str] | None = None,
    model_target: dict[str, Any] | None = None,
    reset_fields: list[str] | None = None,
) -> dict[str, Any]:
    """Apply one shared Honeybee Energy property change to multiple Rooms."""
    _validate_room_inputs(room_targets, room_identifiers)
    merged_props = _validate_energy_properties(energy_properties, reset_fields)

    result = execute_honeybee_edit(
        garden_root=garden_root,
        targets=room_targets,
        room_identifiers=room_identifiers,
        model_target=model_target,
        fields=merged_props,
        operation="apply_room_energy_properties",
        expected_object_type="room",
        target_label_prefix="room_targets",
        postprocess_strategy="none",
        allow_no_change=True,
        validate_rooms_before_mutate=True,
    )

    sample = result.edited_identifiers[:_MAX_IDENTIFIER_SAMPLE]
    updated_sample = result.changed_identifiers[:_MAX_IDENTIFIER_SAMPLE]
    updated_fields = result.updated_fields
    room_count = len(result.normalized_targets)
    updated_room_count = len(result.changed_identifiers)

    change_summary = {
        "operation": "apply_room_energy_properties",
        "target": result.resolved_model_target,
        "model_target": result.updated_model_target,
        "updated_fields": updated_fields,
        "requested_room_count": result.requested_count,
        "room_count": room_count,
        "updated_room_count": updated_room_count,
        "room_identifiers_sample": sample,
        "updated_room_identifiers_sample": updated_sample,
    }

    response: dict[str, Any] = {
        "target": result.updated_model_target,
        "model_target": result.updated_model_target,
        "summary_view": {
            "model_target": result.updated_model_target,
            "room_count": room_count,
            "requested_room_count": result.requested_count,
            "updated_room_count": updated_room_count,
            "updated_fields": updated_fields,
            "room_identifiers_sample": sample,
            "updated_room_identifiers_sample": updated_sample,
        },
        "persistence_receipt": make_persistence_receipt(
            status=result.receipt_status,
            garden_id=result.manifest.garden_id,
            base_honeybee_model_changed=(
                result.receipt_status == "persisted"
                and result.base_honeybee_model_changed
            ),
            model_target=result.updated_model_target,
            persisted_path=result.persisted_path,
            change_summary=change_summary,
        ),
        "report": make_report(
            status="ok",
            message=(
                f"Applied Honeybee Energy properties to "
                f"{updated_room_count} of {room_count} Room(s)."
                if result.receipt_status == "persisted"
                else "Honeybee Room Energy properties already match the requested values."
            ),
        ),
    }
    if result.receipt_status == "no_change":
        response["runtime_status"] = "no_change"
    return response


def _validate_room_inputs(
    room_targets: list[dict[str, Any]] | None,
    room_identifiers: list[str] | None,
) -> list[Any]:
    if (room_targets is None) == (room_identifiers is None):
        raise ValueError("Provide exactly one of room_targets or room_identifiers.")
    values: list[Any] = (
        room_targets if room_targets is not None else room_identifiers or []
    )
    if not isinstance(values, list) or not values:
        raise ValueError("Room target or identifier collection must not be empty.")
    return values


def _validate_energy_properties(
    energy_properties: dict[str, Any] | None,
    reset_fields: list[str] | None,
) -> dict[str, Any]:
    merged_props = dict(energy_properties or {})
    if reset_fields is not None:
        if "reset_fields" in merged_props:
            raise ValueError(
                "Provide reset_fields either at top level or inside energy_properties, not both."
            )
        merged_props["reset_fields"] = reset_fields
    if not isinstance(merged_props, dict) or not merged_props:
        raise ValueError("energy_properties must contain at least one supported field.")
    unknown = sorted(set(merged_props) - _ENERGY_FIELD_SET)
    if unknown:
        raise ValueError(
            "energy_properties contains unsupported field(s): "
            f"{', '.join(unknown)}. Supported fields: {', '.join(ROOM_ENERGY_FIELDS)}."
        )
    ordered: dict[str, Any] = {}
    for field in ROOM_ENERGY_FIELDS:
        if field not in merged_props:
            continue
        value = merged_props[field]
        if value is None:
            raise ValueError(f"energy_properties.{field} must not be null.")
        ordered[field] = value
    return ordered
