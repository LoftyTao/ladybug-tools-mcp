"""Honeybee typed target helpers."""

from __future__ import annotations

from typing import Any, Literal

from garden.targets import ModelTarget, ObjectTarget, object_summary as object_summary


class HoneybeeModelTarget(ModelTarget):
    target_type: Literal["honeybee_model"]


class HoneybeeObjectTarget(ObjectTarget):
    target_type: Literal["honeybee_object"]
    domain: Literal["honeybee"]


def is_honeybee_model_target(value: Any) -> bool:
    return HoneybeeModelTarget.matches(value)


def is_honeybee_object_target(value: Any) -> bool:
    return HoneybeeObjectTarget.matches(value)


def normalize_honeybee_model_target(value: Any) -> dict[str, Any]:
    return HoneybeeModelTarget.normalize(value, "honeybee")


def normalize_honeybee_object_target(value: Any) -> dict[str, Any]:
    target = HoneybeeObjectTarget.parse(
        value, "Expected a Honeybee object typed target dict with target_type 'honeybee_object'. Pass only matches[0].target or a write tool result target."
    )
    return target


def normalize_honeybee_target(value: Any) -> dict[str, Any]:
    """Validate either a Honeybee model target or object target."""
    if is_honeybee_model_target(value):
        return normalize_honeybee_model_target(value)
    if is_honeybee_object_target(value):
        return normalize_honeybee_object_target(value)
    raise ValueError("Expected a Honeybee model or object typed target dict.")


def make_honeybee_object_target(
    *,
    garden_id: str,
    model_identifier: str,
    object_type: str,
    object_identifier: str,
    parent: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a Honeybee object typed target."""
    parsed = HoneybeeObjectTarget(
        target_type="honeybee_object",
        domain="honeybee",
        model_identifier=model_identifier,
        object_type=object_type,
        object_identifier=object_identifier,
    )
    return {
        "target_type": parsed.target_type,
        "garden_id": garden_id,
        "domain": parsed.domain,
        "model_identifier": parsed.model_identifier,
        "object_type": parsed.object_type,
        "object_identifier": parsed.object_identifier,
        "identifier": parsed.object_identifier,
        "parent": parent or {},
    }
