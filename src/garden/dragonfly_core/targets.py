"""Dragonfly typed target helpers."""

from __future__ import annotations

from typing import Any, Literal

from garden.targets import ModelTarget, ObjectTarget

DRAGONFLY_OBJECT_TARGET_TYPE = "dragonfly_object"


class DragonflyModelTarget(ModelTarget):
    target_type: Literal["dragonfly_model"]


class DragonflyObjectTarget(ObjectTarget):
    target_type: Literal["dragonfly_object"]
    domain: Literal["dragonfly"]


def is_dragonfly_model_target(value: Any) -> bool:
    return DragonflyModelTarget.matches(value)


def normalize_dragonfly_model_target(value: Any) -> dict[str, Any]:
    return DragonflyModelTarget.normalize(value, "dragonfly")


def normalize_dragonfly_object_target(value: Any, *, expected_type: str | None = None) -> dict[str, Any]:
    target = DragonflyObjectTarget.parse(
        value, "Expected a Dragonfly object typed target dict with target_type 'dragonfly_object'."
    )
    if expected_type is not None and target["object_type"] != expected_type:
        raise ValueError(f"Expected a Dragonfly {expected_type} typed target dict.")
    return target


def make_dragonfly_object_target(
    *,
    garden_id: str,
    model_identifier: str,
    object_type: str,
    object_identifier: str,
    parent: dict[str, str] | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """Build a Dragonfly object typed target."""
    parsed = DragonflyObjectTarget(
        target_type=DRAGONFLY_OBJECT_TARGET_TYPE,
        domain="dragonfly",
        model_identifier=model_identifier,
        object_type=object_type,
        object_identifier=object_identifier,
    )
    target: dict[str, Any] = {
        "target_type": parsed.target_type,
        "garden_id": garden_id,
        "domain": parsed.domain,
        "model_identifier": parsed.model_identifier,
        "object_type": parsed.object_type,
        "object_identifier": parsed.object_identifier,
        "identifier": parsed.object_identifier,
        "parent": parent or {},
    }
    if path:
        target["path"] = path
    return target
