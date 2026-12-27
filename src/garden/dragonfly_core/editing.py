"""Dragonfly model editing services backed by public SDK methods."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dragonfly.building import Building
from dragonfly.model import Model
from dragonfly.room2d import Room2D
from dragonfly.story import Story

from garden.dragonfly_core.creation import (
    draft_path,
    _load_object_dict,
    separate_building_top_bottom_stories,
)
from garden.dragonfly_core.model_io import (
    resolve_model_target,
    load_target_model,
    save_changed_model,
)
from garden.dragonfly_core.targets import (
    make_dragonfly_object_target,
    normalize_dragonfly_object_target,
)
from garden.targets import object_summary
from garden.contracts import make_persistence_receipt, make_report


def _receipt(
    *,
    garden_id: str,
    model_target: dict[str, Any],
    persisted_path: str,
    operation: str,
    target: dict[str, Any],
    change_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return make_persistence_receipt(
        status="persisted",
        garden_id=garden_id,
        model_target=model_target,
        persisted_path=persisted_path,
        change_summary={
            "operation": operation,
            "target": target,
            **(change_details or {}),
        },
    )


def _one_by_identifier(objects: list[Any], identifier: str, object_type: str) -> Any:
    if len(objects) == 1:
        return objects[0]
    if not objects:
        raise ValueError(f"Dragonfly {object_type} not found: {identifier}.")
    raise ValueError(f"Dragonfly {object_type} identifier is ambiguous: {identifier}.")


def _require_edit(updated_fields: list[str], object_type: str) -> None:
    if not updated_fields:
        raise ValueError(
            f"edit_dragonfly_{object_type} requires at least one supported edit input."
        )


def _building_by_identifier(model: Model, identifier: str) -> Building:
    return _one_by_identifier(
        model.buildings_by_identifier([identifier]),
        identifier,
        "Building",
    )


def _room_by_identifier(model: Model, identifier: str) -> Room2D:
    return _one_by_identifier(
        model.room_2ds_by_identifier([identifier]),
        identifier,
        "Room2D",
    )


def _story_by_identifier(model: Model, identifier: str) -> Story:
    return _one_by_identifier(
        model.stories_by_identifier([identifier]),
        identifier,
        "Story",
    )


def _model_response(
    *,
    manifest: Any,
    updated_model_target: dict[str, Any],
    persisted_path: str,
    model: Model,
    updated_fields: list[str],
) -> dict[str, Any]:
    summary_view = {
        "target": updated_model_target,
        "identifier": model.identifier,
        "display_name": model.display_name,
        "type": model.to_dict().get("type"),
        "units": model.units,
        "tolerance": model.tolerance,
        "angle_tolerance": model.angle_tolerance,
        "updated_fields": updated_fields,
    }
    return {
        "object_dict": updated_model_target,
        "target": updated_model_target,
        "model_target": updated_model_target,
        "summary_view": summary_view,
        "persistence_receipt": _receipt(
            garden_id=manifest.garden_id,
            model_target=updated_model_target,
            persisted_path=persisted_path,
            operation="edit_dragonfly_model",
            target=updated_model_target,
            change_details={"updated_fields": updated_fields},
        ),
        "report": make_report(
            status="ok",
            message=f"Edited Dragonfly model: {updated_model_target['model_identifier']}",
        ),
    }


def _room_target(
    *,
    garden_id: str,
    model_identifier: str,
    room_identifier: str,
) -> dict[str, Any]:
    return make_dragonfly_object_target(
        garden_id=garden_id,
        model_identifier=model_identifier,
        object_type="room2d",
        object_identifier=room_identifier,
    )


def _story_target(
    *,
    garden_id: str,
    model_identifier: str,
    story_identifier: str,
) -> dict[str, Any]:
    return make_dragonfly_object_target(
        garden_id=garden_id,
        model_identifier=model_identifier,
        object_type="story",
        object_identifier=story_identifier,
    )


def _building_target(
    *,
    garden_id: str,
    model_identifier: str,
    building_identifier: str,
) -> dict[str, Any]:
    return make_dragonfly_object_target(
        garden_id=garden_id,
        model_identifier=model_identifier,
        object_type="building",
        object_identifier=building_identifier,
    )


def _compact_identifier(value: str) -> str:
    return "".join(ch for ch in value.lower() if ch.isalnum())


def _resolve_identifiers_from_targets(
    *,
    object_targets: list[dict[str, Any]] | None,
    identifiers: list[str] | None,
    expected_type: str,
) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    resolved: list[str] = []
    seen: set[str] = set()
    normalized_targets: list[dict[str, Any]] = []
    target_labels: list[str] = []
    for identifier in identifiers or []:
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError(
                f"Dragonfly {expected_type} identifier must be a non-empty string."
            )
        if identifier not in seen:
            resolved.append(identifier)
            seen.add(identifier)
    for index, target in enumerate(object_targets or []):
        normalized = normalize_dragonfly_object_target(
            target,
            expected_type=expected_type,
        )
        normalized_targets.append(normalized)
        target_labels.append(f"object_targets[{index}]")
        identifier = str(normalized["object_identifier"])
        if identifier not in seen:
            resolved.append(identifier)
            seen.add(identifier)
    if not resolved:
        raise ValueError(
            f"Provide object_targets or identifiers for Dragonfly {expected_type} removal."
        )
    return resolved, normalized_targets, target_labels


def _save_removal(
    root: Path, manifest: Any, target: dict[str, Any], model: Model,
    kind: str, identifiers: list[str],
) -> tuple[dict[str, Any], str, int]:
    paths = {
        draft_path(root, target["model_identifier"], kind, identifier)
        for identifier in identifiers
    }
    deletes = [path for path in paths if (root / path).is_file()]
    updated, saved = save_changed_model(root, manifest, target, model, staged_deletes=deletes)
    return updated, saved, len(deletes)


def _removed_model_response(
    *,
    garden_root_path: Path,
    manifest: Any,
    resolved_model_target: dict[str, Any],
    model: Model,
    operation: str,
    removed_key: str,
    removed_identifiers_key: str,
    removed_identifiers: list[str],
    relationship_cleanup: dict[str, Any] | None = None,
) -> dict[str, Any]:
    updated_model_target, persisted_path, deleted_draft_count = _save_removal(
        garden_root_path, manifest, resolved_model_target, model,
        removed_key.removesuffix("s"), removed_identifiers,
    )
    removed_counts = {removed_key: len(removed_identifiers)}
    cleanup = relationship_cleanup or {}
    summary_view = {
        "target": updated_model_target,
        "model_target": updated_model_target,
        "identifier": model.identifier,
        "display_name": model.display_name,
        "type": model.to_dict().get("type"),
        "removed_counts": removed_counts,
        removed_identifiers_key: removed_identifiers,
        "relationship_cleanup": cleanup,
        "deleted_draft_object_count": deleted_draft_count,
    }
    return {
        "target": updated_model_target,
        "model_target": updated_model_target,
        "summary_view": summary_view,
        "persistence_receipt": _receipt(
            garden_id=manifest.garden_id,
            model_target=updated_model_target,
            persisted_path=persisted_path,
            operation=operation,
            target=updated_model_target,
            change_details={
                "removed_counts": removed_counts,
                removed_identifiers_key: removed_identifiers,
                "relationship_cleanup": cleanup,
                "deleted_draft_object_count": deleted_draft_count,
            },
        ),
        "report": make_report(
            status="ok",
            message=f"Removed {len(removed_identifiers)} Dragonfly {removed_key}.",
        ),
    }


def edit_dragonfly_model(
    *,
    garden_root: str,
    model_target: dict[str, Any] | None = None,
    display_name: str | None = None,
    units: str | None = None,
    convert_geometry: bool = True,
    tolerance: float | None = None,
    angle_tolerance: float | None = None,
) -> dict[str, Any]:
    """Edit Dragonfly Model metadata using public SDK properties."""
    updated_fields: list[str] = []
    if display_name is not None:
        updated_fields.append("display_name")
    if units is not None:
        updated_fields.append("units")
    if tolerance is not None:
        updated_fields.append("tolerance")
    if angle_tolerance is not None:
        updated_fields.append("angle_tolerance")
    _require_edit(updated_fields, "model")

    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
    )
    if display_name is not None:
        model.display_name = display_name
    if units is not None:
        if convert_geometry:
            model.convert_to_units(units)
        else:
            model.units = units
    if tolerance is not None:
        model.tolerance = tolerance
    if angle_tolerance is not None:
        model.angle_tolerance = angle_tolerance

    updated_model_target, persisted_path = save_changed_model(
        garden_root_path,
        manifest,
        resolved_model_target,
        model,
    )
    return _model_response(
        manifest=manifest,
        updated_model_target=updated_model_target,
        persisted_path=persisted_path,
        model=model,
        updated_fields=updated_fields,
    )


def edit_dragonfly_story(
    *,
    garden_root: str,
    story_target: dict[str, Any] | None = None,
    story_identifier: str | None = None,
    model_target: dict[str, Any] | None = None,
    display_name: str | None = None,
    floor_height: float | None = None,
    floor_to_floor_height: float | None = None,
    multiplier: int | None = None,
) -> dict[str, Any]:
    """Edit an embedded Dragonfly Story using public SDK properties."""
    updated_fields: list[str] = []
    if display_name is not None:
        updated_fields.append("display_name")
    if floor_height is not None:
        updated_fields.append("floor_height")
    if floor_to_floor_height is not None:
        updated_fields.append("floor_to_floor_height")
    if multiplier is not None:
        updated_fields.append("multiplier")
    _require_edit(updated_fields, "story")

    normalized_story_targets: list[dict[str, Any]] = []
    if story_target is not None:
        normalized_target = normalize_dragonfly_object_target(
            story_target,
            expected_type="story",
        )
        normalized_story_targets.append(normalized_target)
        target_identifier = str(normalized_target["object_identifier"])
        if story_identifier is not None and story_identifier != target_identifier:
            raise ValueError(
                "story_identifier must match story_target.object_identifier when both are provided."
            )
        story_identifier = target_identifier
    if not story_identifier:
        raise ValueError("Provide story_target or story_identifier.")

    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
        object_targets=normalized_story_targets,
        target_labels=["story_target"] if normalized_story_targets else None,
    )
    story = _story_by_identifier(model, story_identifier)
    if display_name is not None:
        story.display_name = display_name
    if floor_height is not None:
        story.floor_height = floor_height
    if floor_to_floor_height is not None:
        story.floor_to_floor_height = floor_to_floor_height
    if multiplier is not None:
        story.multiplier = multiplier

    updated_model_target, persisted_path = save_changed_model(
        garden_root_path,
        manifest,
        resolved_model_target,
        model,
    )
    target = _story_target(
        garden_id=manifest.garden_id,
        model_identifier=str(updated_model_target["model_identifier"]),
        story_identifier=story.identifier,
    )
    summary_view = object_summary(target, story.to_dict())
    summary_view["updated_fields"] = updated_fields
    return {
        "object_dict": story.to_dict(),
        "target": target,
        "story_target": target,
        "model_target": updated_model_target,
        "summary_view": summary_view,
        "persistence_receipt": _receipt(
            garden_id=manifest.garden_id,
            model_target=updated_model_target,
            persisted_path=persisted_path,
            operation="edit_dragonfly_story",
            target=target,
            change_details={"updated_fields": updated_fields},
        ),
        "report": make_report(
            status="ok",
            message=f"Edited Dragonfly Story: {story.identifier}",
        ),
    }


def edit_dragonfly_building(
    *,
    garden_root: str,
    building_identifier: str | None = None,
    building_target: dict[str, Any] | None = None,
    model_target: dict[str, Any] | None = None,
    display_name: str | None = None,
    sort_stories: bool = False,
    separate_top_bottom_floors: bool = False,
) -> dict[str, Any]:
    """Edit an embedded Dragonfly Building using public SDK properties/methods."""
    updated_fields: list[str] = []
    if display_name is not None:
        updated_fields.append("display_name")
    if sort_stories:
        updated_fields.append("sort_stories")
    if separate_top_bottom_floors:
        updated_fields.append("separate_top_bottom_floors")
    _require_edit(updated_fields, "building")

    normalized_building_targets: list[dict[str, Any]] = []
    if building_target is not None:
        normalized_target = normalize_dragonfly_object_target(
            building_target,
            expected_type="building",
        )
        normalized_building_targets.append(normalized_target)
        target_identifier = str(normalized_target["object_identifier"])
        if building_identifier is not None and building_identifier != target_identifier:
            raise ValueError(
                "building_identifier must match building_target.object_identifier when both are provided."
            )
        building_identifier = target_identifier
    if not building_identifier or not str(building_identifier).strip():
        raise ValueError("Provide building_target or building_identifier.")

    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
        object_targets=normalized_building_targets,
        target_labels=["building_target"] if normalized_building_targets else None,
    )
    building = _building_by_identifier(model, building_identifier)
    if display_name is not None:
        building.display_name = display_name
    if sort_stories:
        building.sort_stories()
    if separate_top_bottom_floors:
        separate_building_top_bottom_stories(building)

    updated_model_target, persisted_path = save_changed_model(
        garden_root_path,
        manifest,
        resolved_model_target,
        model,
    )
    target = _building_target(
        garden_id=manifest.garden_id,
        model_identifier=str(updated_model_target["model_identifier"]),
        building_identifier=building.identifier,
    )
    summary_view = {
        **object_summary(target, building.to_dict()),
        "story_count": len(building.unique_stories),
        "updated_fields": updated_fields,
    }
    return {
        "object_dict": building.to_dict(),
        "target": target,
        "building_target": target,
        "model_target": updated_model_target,
        "summary_view": summary_view,
        "persistence_receipt": _receipt(
            garden_id=manifest.garden_id,
            model_target=updated_model_target,
            persisted_path=persisted_path,
            operation="edit_dragonfly_building",
            target=target,
            change_details={"updated_fields": updated_fields},
        ),
        "report": make_report(
            status="ok",
            message=f"Edited Dragonfly Building: {building.identifier}",
        ),
    }


def edit_dragonfly_room2d(
    *,
    garden_root: str,
    room2d_target: dict[str, Any] | None = None,
    room_identifier: str | None = None,
    model_target: dict[str, Any] | None = None,
    vertices: list[list[float]] | None = None,
    floor_height: float | None = None,
    floor_to_ceiling_height: float | None = None,
    display_name: str | None = None,
    zone: str | None = None,
    is_ground_contact: bool | None = None,
    is_top_exposed: bool | None = None,
    projection_distance: float = 0,
) -> dict[str, Any]:
    """Edit a model-embedded Dragonfly Room2D using public Room2D APIs."""
    normalized_room_targets: list[dict[str, Any]] = []
    if room2d_target is not None:
        normalized_target = normalize_dragonfly_object_target(
            room2d_target,
            expected_type="room2d",
        )
        normalized_room_targets.append(normalized_target)
        target_identifier = str(normalized_target["object_identifier"])
        if room_identifier is not None and room_identifier != target_identifier:
            raise ValueError(
                "room_identifier must match room2d_target.object_identifier when both are provided."
            )
        room_identifier = target_identifier
    if not room_identifier or not str(room_identifier).strip():
        raise ValueError("edit_dragonfly_room2d requires room2d_target or room_identifier.")
    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
        object_targets=normalized_room_targets,
        target_labels=["room2d_target"] if normalized_room_targets else None,
    )
    room = _room_by_identifier(
        model,
        room_identifier,
    )
    if vertices is not None:
        replacement = Room2D.from_vertices(
            room.identifier,
            vertices,
            room.floor_height if floor_height is None else floor_height,
            (
                room.floor_to_ceiling_height
                if floor_to_ceiling_height is None
                else floor_to_ceiling_height
            ),
            is_ground_contact=room.is_ground_contact,
            is_top_exposed=room.is_top_exposed,
        )
        room.replace_floor_geometry(
            replacement.floor_geometry,
            projection_distance=projection_distance,
            tolerance=model.tolerance,
            angle_tolerance=model.angle_tolerance,
        )
    elif floor_height is not None:
        room.floor_height = floor_height
    if floor_to_ceiling_height is not None:
        room.floor_to_ceiling_height = floor_to_ceiling_height
    if display_name is not None:
        room.display_name = display_name
    if zone is not None:
        room.zone = zone
    if is_ground_contact is not None:
        room.is_ground_contact = is_ground_contact
    if is_top_exposed is not None:
        room.is_top_exposed = is_top_exposed

    updated_model_target, persisted_path = save_changed_model(
        garden_root_path,
        manifest,
        resolved_model_target,
        model,
    )
    target = _room_target(
        garden_id=manifest.garden_id,
        model_identifier=str(updated_model_target["model_identifier"]),
        room_identifier=room.identifier,
    )
    return {
        "object_dict": room.to_dict(),
        "target": target,
        "object_target": target,
        "room2d_target": target,
        "model_target": updated_model_target,
        "summary_view": object_summary(target, room.to_dict()),
        "persistence_receipt": _receipt(
            garden_id=manifest.garden_id,
            model_target=updated_model_target,
            persisted_path=persisted_path,
            operation="edit_dragonfly_room2d",
            target=target,
        ),
        "report": make_report(
            status="ok",
            message=f"Edited Dragonfly Room2D: {room.identifier}",
        ),
    }


def add_dragonfly_stories_to_building(
    *,
    garden_root: str,
    building_identifier: str,
    story_targets: list[dict[str, Any]] | None = None,
    model_target: dict[str, Any] | None = None,
    story_identifiers: list[str] | None = None,
    separate_top_bottom_floors: bool = False,
) -> dict[str, Any]:
    """Add Story draft objects to an existing Building with Building.add_stories."""
    normalized_targets: list[dict[str, Any]] = []
    if story_targets is not None:
        if not story_targets:
            raise ValueError("story_targets must not be empty.")
        normalized_targets = [
            normalize_dragonfly_object_target(target, expected_type="story")
            for target in story_targets
        ]
    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
        object_targets=normalized_targets,
        target_labels=[f"story_targets[{idx}]" for idx in range(len(normalized_targets))]
        if normalized_targets
        else None,
    )
    if not normalized_targets and story_identifiers is not None:
        normalized_targets = [
            make_dragonfly_object_target(
                garden_id=manifest.garden_id,
                model_identifier=str(resolved_model_target["model_identifier"]),
                object_type="story",
                object_identifier=identifier,
            )
            for identifier in story_identifiers
        ]
    if not normalized_targets:
        raise ValueError(
            "add_dragonfly_stories_to_building requires story_targets. If you only "
            "have Story identifiers for draft Stories, pass story_identifiers."
        )
    building = _building_by_identifier(model, building_identifier)
    stories = [
        Story.from_dict(_load_object_dict(garden_root_path, target))
        for target in normalized_targets
    ]
    building.add_stories(stories, add_duplicate_ids=False)
    building.sort_stories()
    if separate_top_bottom_floors:
        separate_building_top_bottom_stories(building)
    updated_model_target, persisted_path = save_changed_model(
        garden_root_path,
        manifest,
        resolved_model_target,
        model,
    )
    target = make_dragonfly_object_target(
        garden_id=manifest.garden_id,
        model_identifier=str(updated_model_target["model_identifier"]),
        object_type="building",
        object_identifier=building.identifier,
    )
    return {
        "object_dict": building.to_dict(),
        "target": target,
        "building_target": target,
        "model_target": updated_model_target,
        "summary_view": {
            **object_summary(target, building.to_dict()),
            "story_count": len(building.unique_stories),
            "added_story_identifiers": [story.identifier for story in stories],
        },
        "persistence_receipt": _receipt(
            garden_id=manifest.garden_id,
            model_target=updated_model_target,
            persisted_path=persisted_path,
            operation="add_dragonfly_stories_to_building",
            target=target,
            change_details={
                "added_story_identifiers": [story.identifier for story in stories]
            },
        ),
        "report": make_report(
            status="ok",
            message=f"Added {len(stories)} Dragonfly Story object(s) to {building.identifier}.",
        ),
    }


def remove_dragonfly_stories_from_building(
    *,
    garden_root: str,
    building_identifier: str,
    story_identifiers: list[str],
    model_target: dict[str, Any] | None = None,
    separate_top_bottom_floors: bool = False,
    story_targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Remove Stories from a Building with Building.remove_stories_by_identifier."""
    normalized_story_targets = [
        normalize_dragonfly_object_target(item, expected_type="story")
        for item in (story_targets or [])
    ]
    combined_story_ids = list(story_identifiers or [])
    for item in normalized_story_targets:
        sid = str(item["object_identifier"])
        if sid not in combined_story_ids:
            combined_story_ids.append(sid)
    if not combined_story_ids:
        raise ValueError("story_identifiers must include at least one Story identifier.")
    story_identifiers = combined_story_ids
    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
        object_targets=normalized_story_targets,
        target_labels=[f"object_targets[{idx}]" for idx in range(len(normalized_story_targets))]
        if normalized_story_targets
        else None,
    )
    building = _building_by_identifier(model, building_identifier)
    existing_ids = {story.identifier for story in building.unique_stories}
    compact_existing_ids = {_compact_identifier(story_id): story_id for story_id in existing_ids}
    resolved_story_identifiers: list[str] = []
    missing: list[str] = []
    for identifier in story_identifiers:
        if identifier in existing_ids:
            resolved_story_identifiers.append(identifier)
            continue
        compact_match = compact_existing_ids.get(_compact_identifier(identifier))
        if compact_match is not None:
            resolved_story_identifiers.append(compact_match)
            continue
        candidates = sorted(
            story_id
            for story_id in existing_ids
            if story_id.endswith(f"_{identifier}") or story_id.startswith(f"{identifier}_")
        )
        if len(candidates) == 1:
            resolved_story_identifiers.append(candidates[0])
            continue
        missing.append(identifier)
    if missing:
        raise ValueError(
            "Dragonfly Story identifier(s) not found on building "
            f"{building_identifier}: {', '.join(missing)}."
        )
    building.remove_stories_by_identifier(resolved_story_identifiers)
    if not building.unique_stories and not building.room_3ds:
        raise ValueError(
            "Removing these Stories would leave the Dragonfly Building empty. "
            "Keep at least one Story or 3D Room."
        )
    building.sort_stories()
    if separate_top_bottom_floors:
        separate_building_top_bottom_stories(building)
    updated_model_target, persisted_path, deleted_draft_count = _save_removal(
        garden_root_path, manifest, resolved_model_target, model,
        "story", [*story_identifiers, *resolved_story_identifiers],
    )
    target = make_dragonfly_object_target(
        garden_id=manifest.garden_id,
        model_identifier=str(updated_model_target["model_identifier"]),
        object_type="building",
        object_identifier=building.identifier,
    )
    return {
        "object_dict": building.to_dict(),
        "target": target,
        "building_target": target,
        "model_target": updated_model_target,
        "summary_view": {
            **object_summary(target, building.to_dict()),
            "story_count": len(building.unique_stories),
            "removed_counts": {"stories": len(resolved_story_identifiers)},
            "removed_story_identifiers": resolved_story_identifiers,
            "deleted_draft_story_count": deleted_draft_count,
        },
        "persistence_receipt": _receipt(
            garden_id=manifest.garden_id,
            model_target=updated_model_target,
            persisted_path=persisted_path,
            operation="remove_dragonfly_stories_from_building",
            target=target,
            change_details={
                "removed_story_identifiers": resolved_story_identifiers,
                "removed_counts": {"stories": len(resolved_story_identifiers)},
                "deleted_draft_story_count": deleted_draft_count,
            },
        ),
        "report": make_report(
            status="ok",
            message=(
                f"Removed {len(resolved_story_identifiers)} Dragonfly Story object(s) "
                f"from {building.identifier}."
            ),
        ),
    }


def remove_dragonfly_room2ds(
    *,
    garden_root: str,
    object_targets: list[dict[str, Any]] | None = None,
    room2d_identifiers: list[str] | None = None,
    model_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Remove Room2Ds from a Dragonfly Model and clean empty parent objects."""
    identifiers, normalized_targets, target_labels = _resolve_identifiers_from_targets(
        object_targets=object_targets,
        identifiers=room2d_identifiers,
        expected_type="room2d",
    )
    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
        object_targets=normalized_targets,
        target_labels=target_labels if normalized_targets else None,
    )
    model_dict = model.to_dict()
    remaining_to_remove = set(identifiers)
    removed_identifiers: list[str] = []
    emptied_stories: list[str] = []
    emptied_buildings: list[str] = []
    kept_buildings: list[dict[str, Any]] = []
    for building in model_dict.get("buildings", []):
        kept_stories: list[dict[str, Any]] = []
        for story in building.get("unique_stories", []):
            kept_rooms: list[dict[str, Any]] = []
            removed_from_story = False
            for room in story.get("room_2ds", []):
                room_identifier = str(room.get("identifier"))
                if room_identifier in remaining_to_remove:
                    removed_identifiers.append(room_identifier)
                    removed_from_story = True
                    continue
                kept_rooms.append(room)
            story["room_2ds"] = kept_rooms
            if kept_rooms:
                kept_stories.append(story)
            elif removed_from_story:
                emptied_stories.append(str(story.get("identifier")))
        building["unique_stories"] = kept_stories
        if kept_stories or building.get("room_3ds"):
            kept_buildings.append(building)
        else:
            emptied_buildings.append(str(building.get("identifier")))
    missing = sorted(set(identifiers) - set(removed_identifiers))
    if missing:
        raise ValueError(
            "Dragonfly Room2D identifier(s) not found: " + ", ".join(missing) + "."
        )
    model_dict["buildings"] = kept_buildings
    updated_model = Model.from_dict(model_dict)
    return _removed_model_response(
        garden_root_path=garden_root_path,
        manifest=manifest,
        resolved_model_target=resolved_model_target,
        model=updated_model,
        operation="remove_dragonfly_room2ds",
        removed_key="room2ds",
        removed_identifiers_key="removed_room2d_identifiers",
        removed_identifiers=removed_identifiers,
        relationship_cleanup={
            "emptied_stories": emptied_stories,
            "emptied_buildings": emptied_buildings,
        },
    )


def remove_dragonfly_buildings(
    *,
    garden_root: str,
    object_targets: list[dict[str, Any]] | None = None,
    building_identifiers: list[str] | None = None,
    model_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Remove Buildings from a Dragonfly Model."""
    identifiers, normalized_targets, target_labels = _resolve_identifiers_from_targets(
        object_targets=object_targets,
        identifiers=building_identifiers,
        expected_type="building",
    )
    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
        object_targets=normalized_targets,
        target_labels=target_labels if normalized_targets else None,
    )
    model_dict = model.to_dict()
    kept_buildings: list[dict[str, Any]] = []
    removed_identifiers: list[str] = []
    for building in model_dict.get("buildings", []):
        identifier = str(building.get("identifier"))
        if identifier in identifiers:
            removed_identifiers.append(identifier)
            continue
        kept_buildings.append(building)
    missing = sorted(set(identifiers) - set(removed_identifiers))
    if missing:
        raise ValueError(
            "Dragonfly Building identifier(s) not found: " + ", ".join(missing) + "."
        )
    model_dict["buildings"] = kept_buildings
    updated_model = Model.from_dict(model_dict)
    return _removed_model_response(
        garden_root_path=garden_root_path,
        manifest=manifest,
        resolved_model_target=resolved_model_target,
        model=updated_model,
        operation="remove_dragonfly_buildings",
        removed_key="buildings",
        removed_identifiers_key="removed_building_identifiers",
        removed_identifiers=removed_identifiers,
        relationship_cleanup={
            "removed_embedded_story_scope": "building",
            "removed_embedded_room2d_scope": "building",
        },
    )


def remove_dragonfly_context_shades(
    *,
    garden_root: str,
    object_targets: list[dict[str, Any]] | None = None,
    context_shade_identifiers: list[str] | None = None,
    model_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Remove ContextShades from a Dragonfly Model."""
    identifiers, normalized_targets, target_labels = _resolve_identifiers_from_targets(
        object_targets=object_targets,
        identifiers=context_shade_identifiers,
        expected_type="context_shade",
    )
    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
        object_targets=normalized_targets,
        target_labels=target_labels if normalized_targets else None,
    )
    model_dict = model.to_dict()
    kept_shades: list[dict[str, Any]] = []
    removed_identifiers: list[str] = []
    for shade in model_dict.get("context_shades", []):
        identifier = str(shade.get("identifier"))
        if identifier in identifiers:
            removed_identifiers.append(identifier)
            continue
        kept_shades.append(shade)
    missing = sorted(set(identifiers) - set(removed_identifiers))
    if missing:
        raise ValueError(
            "Dragonfly ContextShade identifier(s) not found: "
            + ", ".join(missing)
            + "."
        )
    model_dict["context_shades"] = kept_shades
    updated_model = Model.from_dict(model_dict)
    return _removed_model_response(
        garden_root_path=garden_root_path,
        manifest=manifest,
        resolved_model_target=resolved_model_target,
        model=updated_model,
        operation="remove_dragonfly_context_shades",
        removed_key="context_shades",
        removed_identifiers_key="removed_context_shade_identifiers",
        removed_identifiers=removed_identifiers,
        relationship_cleanup={},
    )


def _infer_edit_object_type(
    *,
    object_type: str | None,
    target: dict[str, Any] | None,
    room2d_target: dict[str, Any] | None,
    room_identifier: str | None,
    story_target: dict[str, Any] | None,
    story_identifier: str | None,
    building_identifier: str | None,
    vertices: list[list[float]] | None,
    zone: str | None,
    is_ground_contact: bool | None,
    is_top_exposed: bool | None,
    floor_to_ceiling_height: float | None,
    floor_to_floor_height: float | None,
    multiplier: int | None,
    sort_stories: bool,
    units: str | None,
    tolerance: float | None,
    angle_tolerance: float | None,
) -> str:
    if object_type is not None:
        normalized = object_type.strip().lower().replace("-", "_")
        if normalized not in {"model", "building", "story", "room2d"}:
            raise ValueError("object_type must be model, building, story, or room2d.")
        return normalized
    if isinstance(target, dict):
        if target.get("target_type") == "dragonfly_model":
            return "model"
        target_object_type = str(target.get("object_type") or "").strip().lower()
        if target_object_type in {"building", "story", "room2d"}:
            return target_object_type
    if room2d_target is not None or room_identifier is not None or any(
        item is not None
        for item in (vertices, zone, is_ground_contact, is_top_exposed, floor_to_ceiling_height)
    ):
        return "room2d"
    if story_target is not None or story_identifier is not None or any(
        item is not None for item in (floor_to_floor_height, multiplier)
    ):
        return "story"
    if building_identifier is not None or sort_stories:
        return "building"
    if any(item is not None for item in (units, tolerance, angle_tolerance)):
        return "model"
    return "model"


def edit_dragonfly_object(
    *,
    garden_root: str,
    object_type: str | None = None,
    target: dict[str, Any] | None = None,
    model_target: dict[str, Any] | None = None,
    building_identifier: str | None = None,
    story_target: dict[str, Any] | None = None,
    story_identifier: str | None = None,
    room2d_target: dict[str, Any] | None = None,
    room_identifier: str | None = None,
    display_name: str | None = None,
    units: str | None = None,
    tolerance: float | None = None,
    angle_tolerance: float | None = None,
    sort_stories: bool = False,
    separate_top_bottom_floors: bool = False,
    convert_geometry: bool = True,
    floor_height: float | None = None,
    floor_to_floor_height: float | None = None,
    multiplier: int | None = None,
    vertices: list[list[float]] | None = None,
    floor_to_ceiling_height: float | None = None,
    zone: str | None = None,
    is_ground_contact: bool | None = None,
    is_top_exposed: bool | None = None,
    projection_distance: float = 0,
) -> dict[str, Any]:
    """Dispatch Dragonfly model, building, story, or room2d edits."""
    resolved_type = _infer_edit_object_type(
        object_type=object_type,
        target=target,
        room2d_target=room2d_target,
        room_identifier=room_identifier,
        story_target=story_target,
        story_identifier=story_identifier,
        building_identifier=building_identifier,
        vertices=vertices,
        zone=zone,
        is_ground_contact=is_ground_contact,
        is_top_exposed=is_top_exposed,
        floor_to_ceiling_height=floor_to_ceiling_height,
        floor_to_floor_height=floor_to_floor_height,
        multiplier=multiplier,
        sort_stories=sort_stories or separate_top_bottom_floors,
        units=units,
        tolerance=tolerance,
        angle_tolerance=angle_tolerance,
    )
    if resolved_type == "model":
        if target is not None and not (
            isinstance(target, dict) and target.get("target_type") == "dragonfly_model"
        ):
            raise ValueError("DF_Edit_Object with object_type='model' requires a Dragonfly model target.")
        if target is not None and model_target is not None:
            garden_root_path = Path(garden_root).expanduser().resolve()
            manifest, resolved_t = resolve_model_target(garden_root_path, target)
            _, resolved_mt = resolve_model_target(garden_root_path, model_target, manifest=manifest)
            if resolved_t != resolved_mt:
                raise ValueError("Provide either target or model_target, not conflicting targets.")
            resolved_model_target = resolved_t
        else:
            resolved_model_target = model_target if model_target is not None else target
        return edit_dragonfly_model(
            garden_root=garden_root,
            model_target=resolved_model_target,
            display_name=display_name,
            units=units,
            convert_geometry=convert_geometry,
            tolerance=tolerance,
            angle_tolerance=angle_tolerance,
        )
    if resolved_type == "building":
        if building_identifier is None and target is None:
            raise ValueError(
                "DF_Edit_Object with object_type='building' requires building_identifier or target."
            )
        return edit_dragonfly_building(
            garden_root=garden_root,
            building_identifier=building_identifier,
            building_target=target,
            model_target=model_target,
            display_name=display_name,
            sort_stories=sort_stories,
            separate_top_bottom_floors=separate_top_bottom_floors,
        )
    if resolved_type == "story":
        if story_target is not None and target is not None:
            norm_s = normalize_dragonfly_object_target(story_target, expected_type="story")
            norm_t = normalize_dragonfly_object_target(target, expected_type="story")
            if norm_s != norm_t:
                raise ValueError("Provide either target or story_target, not conflicting targets.")
            resolved_story_target = norm_s
        else:
            resolved_story_target = story_target if story_target is not None else target
        return edit_dragonfly_story(
            garden_root=garden_root,
            story_target=resolved_story_target,
            story_identifier=story_identifier,
            model_target=model_target,
            display_name=display_name,
            floor_height=floor_height,
            floor_to_floor_height=floor_to_floor_height,
            multiplier=multiplier,
        )
    if room2d_target is not None and target is not None:
        norm_r = normalize_dragonfly_object_target(room2d_target, expected_type="room2d")
        norm_t = normalize_dragonfly_object_target(target, expected_type="room2d")
        if norm_r != norm_t:
            raise ValueError("Provide either target or room2d_target, not conflicting targets.")
        resolved_room_target = norm_r
    else:
        resolved_room_target = room2d_target if room2d_target is not None else target
    if resolved_room_target is None and room_identifier is None:
        raise ValueError("DF_Edit_Object with object_type='room2d' requires room2d_target, target, or room_identifier.")
    return edit_dragonfly_room2d(
        garden_root=garden_root,
        room2d_target=resolved_room_target,
        room_identifier=room_identifier,
        model_target=model_target,
        vertices=vertices,
        floor_height=floor_height,
        floor_to_ceiling_height=floor_to_ceiling_height,
        display_name=display_name,
        zone=zone,
        is_ground_contact=is_ground_contact,
        is_top_exposed=is_top_exposed,
        projection_distance=projection_distance,
    )


def remove_dragonfly_objects(
    *,
    garden_root: str,
    object_type: str | None = None,
    object_targets: list[dict[str, Any]] | None = None,
    identifiers: list[str] | None = None,
    building_identifier: str | None = None,
    story_identifiers: list[str] | None = None,
    building_identifiers: list[str] | None = None,
    room2d_identifiers: list[str] | None = None,
    context_shade_identifiers: list[str] | None = None,
    model_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Dispatch removal of Buildings, Stories from a Building, Room2Ds, or ContextShades."""
    resolved_type = object_type.strip().lower().replace("-", "_") if object_type else None
    if resolved_type is None:
        if object_targets:
            resolved_type = str(normalize_dragonfly_object_target(object_targets[0])["object_type"])
        elif building_identifier is not None or story_identifiers is not None:
            resolved_type = "story"
        elif building_identifiers is not None:
            resolved_type = "building"
        elif room2d_identifiers is not None:
            resolved_type = "room2d"
        elif context_shade_identifiers is not None:
            resolved_type = "context_shade"
        else:
            raise ValueError(
                "Provide object_type or typed object_targets / identifier list."
            )
    if resolved_type == "building":
        return remove_dragonfly_buildings(
            garden_root=garden_root,
            object_targets=object_targets,
            building_identifiers=building_identifiers or identifiers,
            model_target=model_target,
        )
    if resolved_type in {"story", "stories_from_building"}:
        if not building_identifier:
            raise ValueError("Removing stories requires building_identifier.")
        resolved_story_ids = list(story_identifiers or identifiers or [])
        return remove_dragonfly_stories_from_building(
            garden_root=garden_root,
            building_identifier=building_identifier,
            story_identifiers=resolved_story_ids,
            story_targets=object_targets,
            model_target=model_target,
        )
    if resolved_type == "room2d":
        return remove_dragonfly_room2ds(
            garden_root=garden_root,
            object_targets=object_targets,
            room2d_identifiers=room2d_identifiers or identifiers,
            model_target=model_target,
        )
    if resolved_type == "context_shade":
        return remove_dragonfly_context_shades(
            garden_root=garden_root,
            object_targets=object_targets,
            context_shade_identifiers=context_shade_identifiers or identifiers,
            model_target=model_target,
        )
    raise ValueError("object_type must be building, story, room2d, or context_shade.")
