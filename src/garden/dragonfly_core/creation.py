"""Dragonfly object creation services."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from dragonfly.building import Building
from dragonfly.context import ContextShade
from dragonfly.model import Model
from dragonfly.roof import RoofSpecification
from dragonfly.room2d import Room2D
from dragonfly.story import Story
from honeybee.typing import clean_string
from ladybug_geometry.geometry3d.face import Face3D
from ladybug_geometry.geometry3d.pointvector import Point3D

from garden.manifest import GardenManifest
from garden.paths import resolve_contained_path, validate_portable_file_name, windows_path_key
from garden.dragonfly_core._schemas import validate_dragonfly_batch_item
from garden.dragonfly_core.model_io import (
    load_dragonfly_model,
    load_target_model,
    resolve_model_target,
    save_changed_model,
    save_dragonfly_model,
)
from garden.dragonfly_core.targets import (
    make_dragonfly_object_target,
    normalize_dragonfly_object_target,
)
from garden.targets import object_summary
from garden.contracts import make_persistence_receipt, make_report

DRAGONFLY_OBJECTS_DIR = Path("models") / "dragonfly" / "objects"


def _garden_root(garden_root: str) -> Path:
    return Path(garden_root).expanduser().resolve()


def _save_receipt(
    *,
    garden_id: str,
    model_target: dict[str, Any],
    persisted_path: str,
    operation: str,
    base_dragonfly_model_changed: bool = False,
    change_details: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    return make_persistence_receipt(
        status="persisted",
        garden_id=garden_id,
        base_dragonfly_model_changed=base_dragonfly_model_changed,
        model_target=model_target,
        persisted_path=persisted_path,
        warnings=warnings,
        change_summary={
            "operation": operation,
            "target": model_target,
            **(change_details or {}),
        },
    )


def create_dragonfly_model(
    *,
    garden_root: str,
    identifier: str,
    display_name: str | None = None,
    units: str = "Meters",
    tolerance: float | None = None,
    angle_tolerance: float = 1.0,
    save_back: bool = True,
    set_base: bool = True,
    include_body: bool = False,
    latitude: float | None = None,
    longitude: float | None = None,
) -> dict[str, Any]:
    """Create a Dragonfly Model and optionally persist it to a Garden."""
    garden_root_path = _garden_root(garden_root)
    manifest = GardenManifest.read(garden_root_path)
    resolved_identifier = _clean_dragonfly_identifier(identifier)
    model = Model(
        resolved_identifier,
        units=units,
        tolerance=tolerance,
        angle_tolerance=angle_tolerance,
    )
    resolved_display_name = display_name or (
        identifier if resolved_identifier != identifier else None
    )
    if resolved_display_name:
        model.display_name = resolved_display_name
    if latitude is not None or longitude is not None:
        model.user_data = {
            **(model.user_data or {}),
            "location_context": {
                "latitude": latitude,
                "longitude": longitude,
            },
        }
    receipt: dict[str, Any] | None = None
    if save_back:
        model_target, persisted_path = save_dragonfly_model(
            garden_root_path,
            manifest,
            model,
            set_base=set_base,
        )
        object_dict = model_target
        receipt = _save_receipt(
            garden_id=manifest.garden_id,
            model_target=model_target,
            persisted_path=persisted_path,
            operation="create_dragonfly_model",
            change_details={"base_dragonfly_model_changed": bool(set_base)},
        )
    else:
        model_target = None
        object_dict = model.to_dict() if include_body else None

    return {
        "object_dict": object_dict,
        "target": model_target,
        "model_target": model_target,
        "summary_view": {
            "model_identifier": resolved_identifier,
            "display_name": resolved_display_name,
            "units": units,
            "saved": save_back,
            "base_dragonfly_model_changed": bool(save_back and set_base),
        },
        "persistence_receipt": receipt,
        "report": make_report(
            status="ok",
            message=f"Created Dragonfly model: {resolved_identifier}",
        ),
    }


def draft_path(garden_root: Path, model_id: str, kind: str, identifier: str) -> str:
    """Use the same canonical path for draft creation, assembly and removal."""
    for value in (model_id, identifier):
        validate_portable_file_name(value, label="Dragonfly draft identifier")
    path = DRAGONFLY_OBJECTS_DIR / model_id / kind.replace("_", "") / f"{identifier}.json"
    resolved = resolve_contained_path(garden_root, path, label="Dragonfly draft path")
    if resolved != garden_root / path:
        raise ValueError("Dragonfly draft path cannot alias another location.")
    return path.as_posix()


def _stage_draft(
    root: Path, manifest: GardenManifest, model_id: str, kind: str,
    data: dict[str, Any], writes: dict[str, bytes], parent: dict[str, str] | None = None,
) -> dict[str, Any]:
    identifier = data["identifier"]
    path = draft_path(root, model_id, kind, identifier)
    writes[path] = (json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()
    return make_dragonfly_object_target(
        garden_id=manifest.garden_id, model_identifier=model_id, object_type=kind,
        object_identifier=identifier, parent=parent, path=path,
    )


def _load_object_dict(garden_root: Path, target: dict[str, Any]) -> dict[str, Any]:
    path = draft_path(garden_root, target["model_identifier"], target["object_type"], target["object_identifier"])
    if "path" in target and resolve_contained_path(garden_root, target["path"]) != garden_root / path:
        raise ValueError("Dragonfly draft path does not match its model and object identifiers.")
    data = json.loads((garden_root / path).read_text(encoding="utf-8"))
    if data.get("identifier") != target["object_identifier"]:
        raise ValueError("Dragonfly draft file contains a different object.")
    return data


def _target_from_response(value: dict[str, Any], expected_type: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Expected a Dragonfly {expected_type} target dictionary.")
    if value.get("target_type") == "dragonfly_object":
        return value
    for key in (f"{expected_type}_target", "object_target", "target"):
        candidate = value.get(key)
        if isinstance(candidate, dict):
            return candidate
    return value


def _model_object_identifiers(model: Model) -> set[tuple[str, str]]:
    identifiers: set[tuple[str, str]] = set()
    for building in model.buildings:
        identifiers.add(("building", building.identifier))
        for story in building.unique_stories:
            identifiers.add(("story", story.identifier))
            for room in story.room_2ds:
                identifiers.add(("room2d", room.identifier))
    for shade in model.context_shades:
        identifiers.add(("context_shade", shade.identifier))
    return identifiers


def _ensure_unique_model_objects(model: Model, objects: list[tuple[str, str]]) -> None:
    existing = _model_object_identifiers(model)
    duplicates = [
        f"{object_type}:{identifier}"
        for object_type, identifier in objects
        if (object_type, identifier) in existing
    ]
    if duplicates:
        raise ValueError(
            "Dragonfly object identifier already exists in the model: "
            + ", ".join(duplicates)
        )


def separate_building_top_bottom_stories(building: Building) -> None:
    """Use the Dragonfly SDK to separate repeated top/bottom Stories."""
    if not building.has_room_2ds:
        return
    for story in building.unique_stories:
        story.set_ground_contact(False)
        story.set_top_exposed(False)
    building.separate_top_bottom_floors()


def _created_object_response(
    *,
    object_dict: dict[str, Any],
    target: dict[str, Any],
    garden_id: str,
    model_target: dict[str, Any],
    persisted_path: str,
    operation: str,
    message: str,
    include_object_dict: bool = True,
    base_dragonfly_model_changed: bool = False,
) -> dict[str, Any]:
    object_type = str(target.get("object_type") or "")
    response = {
        "target": target,
        "object_target": target,
        "model_target": model_target,
        "summary_view": object_summary(target, object_dict),
        "persistence_receipt": _save_receipt(
            garden_id=garden_id,
            model_target=model_target,
            persisted_path=persisted_path,
            operation=operation,
            base_dragonfly_model_changed=base_dragonfly_model_changed,
            change_details={"target": target},
        ),
        "report": make_report(status="ok", message=message),
    }
    if include_object_dict:
        response["object_dict"] = object_dict
    if object_type:
        response[f"{object_type}_target"] = target
    return response


def create_dragonfly_objects(
    *, garden_root: str, object_type: str, items: list[dict[str, Any]],
    model_target: dict[str, Any] | None = None, return_object_dict: bool = True,
) -> dict[str, Any]:
    """Validate, construct and serialize a complete batch before committing one revision."""
    if not items:
        raise ValueError("items must contain at least one object definition.")
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    selected = None
    if model_target is not None:
        _, selected = resolve_model_target(root, model_target, manifest=manifest)
    identifiers: set[str] = set()
    objects = []
    for index, raw in enumerate(items):
        try:
            item = validate_dragonfly_batch_item(object_type, raw)
            requested = item.pop("model_target", None)
            if requested is not None:
                _, owner = resolve_model_target(root, requested, manifest=manifest)
                if selected is not None and owner != selected:
                    raise ValueError("One batch cannot span different Dragonfly models.")
                selected = owner
            obj = _make_room2d(**item) if object_type == "room2d" else _make_context_shade(**item)
            key = windows_path_key(obj.identifier)
            if key in identifiers:
                raise ValueError(f"Duplicate Dragonfly {object_type} identifier {obj.identifier!r}.")
            identifiers.add(key)
            objects.append(obj)
        except (ValueError, TypeError, IndexError, AssertionError) as exc:
            raise ValueError(f"items[{index}]: {exc}") from exc

    if selected is None:
        _, selected = resolve_model_target(root, manifest=manifest)
    model_id = selected["model_identifier"]
    data = [obj.to_dict() for obj in objects]
    changed_base = False
    if object_type == "room2d":
        writes: dict[str, bytes] = {}
        targets = [_stage_draft(root, manifest, model_id, object_type, item, writes) for item in data]
        persisted_path = targets[0]["path"] if len(targets) == 1 else str(Path(targets[0]["path"]).parent.as_posix())
        manifest.write(root, staged_writes=writes)
    else:
        model = load_dragonfly_model(root, selected)
        _ensure_unique_model_objects(model, [(object_type, obj.identifier) for obj in objects])
        changed_base = manifest.base_dragonfly_model == selected
        targets = [
            make_dragonfly_object_target(
                garden_id=manifest.garden_id, model_identifier=model_id,
                object_type=object_type, object_identifier=obj.identifier,
            ) for obj in objects
        ]
        for obj in objects:
            model.add_context_shade(obj)
        selected, persisted_path = save_changed_model(root, manifest, selected, model)

    results = []
    for target, item in zip(targets, data, strict=True):
        created = _created_object_response(
            object_dict=item, target=target, garden_id=manifest.garden_id, model_target=selected,
            persisted_path=target.get("path", persisted_path), operation=f"create_dragonfly_{object_type}",
            message=f"Created Dragonfly {item['type']}: {item['identifier']}",
            include_object_dict=return_object_dict, base_dragonfly_model_changed=changed_base,
        )
        if object_type == "context_shade":
            created["summary_view"]["face_count"] = len(item["geometry"])
        results.append(created)
    return {
        "results": results, "targets": targets, "model_target": selected,
        "summary_view": {"object_type": object_type, "created_count": len(results), "targets": targets},
        "persistence_receipt": _save_receipt(
            garden_id=manifest.garden_id, model_target=selected, persisted_path=persisted_path,
            operation="create_dragonfly_objects", base_dragonfly_model_changed=changed_base,
            change_details={"created_count": len(results), "object_type": object_type},
        ),
        "report": make_report("ok", f"Created {len(results)} Dragonfly {object_type} objects."),
    }


def create_dragonfly_room2d(
    *, garden_root: str, identifier: str, model_target: dict[str, Any] | None = None, **fields: Any,
) -> dict[str, Any]:
    """Create a single Room2D draft with the same validation as batch creation."""
    return create_dragonfly_objects(
        garden_root=garden_root, model_target=model_target, object_type="room2d",
        items=[{"identifier": identifier, **fields}],
    )["results"][0]


def create_dragonfly_context_shade(
    *, garden_root: str, identifier: str, model_target: dict[str, Any] | None = None, **fields: Any,
) -> dict[str, Any]:
    """Add a single ContextShade to the selected model."""
    return create_dragonfly_objects(
        garden_root=garden_root, model_target=model_target, object_type="context_shade",
        items=[{"identifier": identifier, **fields}],
    )["results"][0]


def _make_room2d(
    *,
    identifier: str,
    display_name: str | None = None,
    floor_height: float | None = None,
    vertices: Any = None,
    floor_to_ceiling_height: float | None = None,
    is_ground_contact: bool = False,
    is_top_exposed: bool = False,
    x_dim: float | None = None,
    y_dim: float | None = None,
    origin: list[float] | None = None,
    height: float | None = None,
    story_number: int | None = None,
    ceiling_plenum_depth: float | None = None,
    floor_plenum_depth: float | None = None,
) -> Room2D:
    if vertices is None:
        if x_dim is None or y_dim is None:
            raise ValueError(
                "create_dragonfly_room2d requires either vertices or rectangular "
                "dimensions x_dim and y_dim."
            )
        origin_x = float(origin[0]) if origin else 0.0
        origin_y = float(origin[1]) if origin and len(origin) > 1 else 0.0
        vertices = [
            [origin_x, origin_y],
            [origin_x + float(x_dim), origin_y],
            [origin_x + float(x_dim), origin_y + float(y_dim)],
            [origin_x, origin_y + float(y_dim)],
        ]
    vertices = _normalize_room2d_vertices(vertices)
    resolved_height = floor_to_ceiling_height if floor_to_ceiling_height is not None else height
    if resolved_height is None:
        resolved_height = 3.0
    if floor_height is None:
        floor_height = max(story_number - 1, 0) * resolved_height if story_number else 0.0
    resolved_identifier = _clean_dragonfly_identifier(identifier)
    room = Room2D.from_vertices(
        resolved_identifier,
        vertices,
        floor_height,
        resolved_height,
        is_ground_contact=is_ground_contact,
        is_top_exposed=is_top_exposed,
    )
    if ceiling_plenum_depth is not None:
        room.ceiling_plenum_depth = float(ceiling_plenum_depth)
    if floor_plenum_depth is not None:
        room.floor_plenum_depth = float(floor_plenum_depth)
    if display_name:
        room.display_name = display_name
    return room


def _face3d_from_points(points: list[list[float]]) -> Face3D:
    z_offset = 0.0
    if isinstance(points, dict):
        plane = points.get("plane")
        if isinstance(plane, dict):
            origin = plane.get("origin") or plane.get("o")
            if isinstance(origin, list) and len(origin) > 2:
                z_offset = float(origin[2])
        points = (
            points.get("vertices")
            or points.get("boundary")
        )
    if (
        isinstance(points, list)
        and points
        and isinstance(points[0], list)
        and points[0]
        and isinstance(points[0][0], list)
    ):
        points = points[0]
    if points is None:
        raise ValueError("ContextShade face dictionaries require vertices or boundary.")
    if len(points) < 3:
        raise ValueError("ContextShade geometry faces need at least three points.")
    vertices = []
    for point in points:
        if len(point) >= 3:
            vertices.append(Point3D(float(point[0]), float(point[1]), float(point[2])))
        else:
            vertices.append(Point3D(float(point[0]), float(point[1]), z_offset))
    return Face3D(vertices)


def _identifier_from_display_name(display_name: str | None) -> str | None:
    if not display_name:
        return None
    return _clean_dragonfly_identifier(display_name)


def _clean_dragonfly_identifier(identifier: str) -> str:
    return clean_string(identifier, "dragonfly object identifier")


def _normalize_room2d_vertices(vertices: Any) -> Any:
    if not isinstance(vertices, list):
        return vertices
    normalized = []
    for point in vertices:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            normalized.append(point)
            continue
        normalized.append([float(point[0]), float(point[1])])
    return normalized


def _make_context_shade(
    *,
    identifier: str,
    geometry: Any = None,
    vertices: Any = None,
    is_detached: bool = True,
    x_dim: float | None = None,
    y_dim: float | None = None,
    height: float | None = None,
    origin: list[float] | None = None,
    display_name: str | None = None,
    context_shade_type: str | None = None,
    is_vegetation: bool | None = None,
    cen_pt: list[float] | None = None,
    radius: float | None = None,
) -> ContextShade:
    resolved_identifier = _clean_dragonfly_identifier(identifier)
    raw_geometry = geometry
    if raw_geometry is None and x_dim is not None and y_dim is not None and height is not None:
        raw_geometry = _context_shade_box_faces(
            x_dim=float(x_dim),
            y_dim=float(y_dim),
            height=float(height),
            origin=origin,
        )
    if raw_geometry is None and vertices is not None:
        raw_geometry = _context_shade_faces_from_vertices(
            vertices,
            height=height,
            origin=origin,
        )
    if (
        isinstance(raw_geometry, list)
        and raw_geometry
        and isinstance(raw_geometry[0], list)
        and raw_geometry[0]
        and not isinstance(raw_geometry[0][0], list)
    ):
        raw_geometry = _context_shade_faces_from_vertices(
            raw_geometry,
            height=height,
            origin=origin,
        )
    if raw_geometry is None and cen_pt is not None and radius is not None:
        raw_geometry = _context_shade_from_center_radius(
            center=cen_pt,
            radius=float(radius),
            height=float(height or radius),
            context_shade_type=context_shade_type,
        )
    if raw_geometry is None:
        raise ValueError(
            "create_dragonfly_context_shade requires geometry, vertices, "
            "or x_dim/y_dim/height."
        )
    if isinstance(raw_geometry, dict):
        raw_geometry = [raw_geometry]
    faces = [_face3d_from_points(face_points) for face_points in raw_geometry]
    shade = ContextShade(resolved_identifier, faces, is_detached=is_detached)
    if display_name:
        shade.display_name = display_name
    if is_vegetation is not None:
        uwg = getattr(getattr(shade, "properties", None), "uwg", None)
        if uwg is not None and hasattr(uwg, "is_vegetation"):
            uwg.is_vegetation = bool(is_vegetation)
    return shade


def _context_shade_box_faces(
    *,
    x_dim: float,
    y_dim: float,
    height: float,
    origin: list[float] | None = None,
) -> list[list[list[float]]]:
    x = float(origin[0]) if origin else 0.0
    y = float(origin[1]) if origin and len(origin) > 1 else 0.0
    z = float(origin[2]) if origin and len(origin) > 2 else 0.0
    x2 = x + x_dim
    y2 = y + y_dim
    z2 = z + height
    return [
        [[x, y, z], [x2, y, z], [x2, y, z2], [x, y, z2]],
        [[x2, y, z], [x2, y2, z], [x2, y2, z2], [x2, y, z2]],
        [[x2, y2, z], [x, y2, z], [x, y2, z2], [x2, y2, z2]],
        [[x, y2, z], [x, y, z], [x, y, z2], [x, y2, z2]],
        [[x, y, z2], [x2, y, z2], [x2, y2, z2], [x, y2, z2]],
    ]


def _context_shade_faces_from_vertices(
    vertices: Any,
    *,
    height: float | None,
    origin: list[float] | None = None,
) -> list[list[list[float]]]:
    if not isinstance(vertices, list) or len(vertices) < 3:
        raise ValueError("ContextShade vertices must define at least three points.")
    first = vertices[0]
    if not isinstance(first, list):
        raise ValueError("ContextShade vertices must be a list of point lists.")
    if len(first) >= 3:
        return [vertices]
    if height is None:
        raise ValueError("ContextShade 2D vertices require height.")
    z = float(origin[2]) if origin and len(origin) > 2 else 0.0
    base = [[float(point[0]), float(point[1]), z] for point in vertices]
    top = [[point[0], point[1], z + float(height)] for point in base]
    faces: list[list[list[float]]] = []
    for index, point in enumerate(base):
        next_index = (index + 1) % len(base)
        faces.append([point, base[next_index], top[next_index], top[index]])
    faces.append(top)
    return faces


def _context_shade_from_center_radius(
    *,
    center: list[float],
    radius: float,
    height: float,
    context_shade_type: str | None = None,
) -> list[list[list[float]]]:
    cx = float(center[0])
    cy = float(center[1]) if len(center) > 1 else 0.0
    cz = float(center[2]) if len(center) > 2 else 0.0
    if str(context_shade_type or "").lower() == "tree":
        z = cz + height
        return [
            [
                [cx - radius, cy - radius, z],
                [cx + radius, cy - radius, z],
                [cx + radius, cy + radius, z],
                [cx - radius, cy + radius, z],
            ]
        ]
    return _context_shade_box_faces(
        x_dim=radius * 2,
        y_dim=radius * 2,
        height=height,
        origin=[cx - radius, cy - radius, cz],
    )


def create_dragonfly_story(
    *,
    garden_root: str,
    room2d_targets: list[dict[str, Any]] | None = None,
    identifier: str | None = None,
    model_target: dict[str, Any] | None = None,
    floor_to_floor_height: float | None = None,
    floor_height: float | None = None,
    multiplier: int = 1,
    story_type: str = "Standard",
    display_name: str | None = None,
) -> dict[str, Any]:
    """Create a Dragonfly Story draft object from Room2D targets."""
    resolved_identifier = (
        _clean_dragonfly_identifier(identifier)
        if identifier is not None
        else _identifier_from_display_name(display_name)
    )
    if resolved_identifier is None:
        raise ValueError("create_dragonfly_story requires identifier or display_name.")
    allowed_story_types = {"Standard", "CeilingPlenum", "FloorPlenum"}
    if story_type not in allowed_story_types:
        raise ValueError(
            "create_dragonfly_story story_type must be Standard, CeilingPlenum, or FloorPlenum."
        )
    if not room2d_targets:
        raise ValueError(
            "create_dragonfly_story requires room2d_targets. Use the room2d_target "
            "returned by create_dragonfly_room2d."
        )
    room_targets = [
        normalize_dragonfly_object_target(
            _target_from_response(target, "room2d"),
            expected_type="room2d",
        )
        for target in room2d_targets
    ]
    garden_root_path = _garden_root(garden_root)
    manifest, resolved_model_target = resolve_model_target(
        garden_root_path, model_target, object_targets=room_targets,
    )
    rooms = [
        Room2D.from_dict(_load_object_dict(garden_root_path, target))
        for target in room_targets
    ]
    if floor_height is not None:
        for room in rooms:
            room.floor_height = floor_height
    story = Story(
        resolved_identifier,
        rooms,
        floor_to_floor_height=floor_to_floor_height,
        floor_height=floor_height,
        multiplier=multiplier,
        type=story_type,
    )
    if display_name:
        story.display_name = display_name
    object_dict = story.to_dict()
    parent = {"room2d_identifiers": ",".join(room.identifier for room in rooms)}
    writes: dict[str, bytes] = {}
    target = _stage_draft(
        garden_root_path, manifest, resolved_model_target["model_identifier"], "story", object_dict, writes, parent,
    )
    persisted_path = target["path"]
    manifest.write(garden_root_path, staged_writes=writes)
    return _created_object_response(
        object_dict=object_dict,
        target=target,
        garden_id=manifest.garden_id,
        model_target=resolved_model_target,
        persisted_path=persisted_path,
        operation="create_dragonfly_story",
        message=f"Created Dragonfly Story: {resolved_identifier}",
    )


def _parse_face3d_input(raw_face: Any) -> Face3D:
    if isinstance(raw_face, Face3D):
        return raw_face
    if isinstance(raw_face, dict):
        if raw_face.get("type") == "Face3D":
            return Face3D.from_dict(raw_face)
        return _face3d_from_points(raw_face)
    return _footprint_face_from_points(raw_face)


def _apply_roof_and_basements(
    building: Building,
    *,
    roof_geometry: Any = None,
    basement_count: int = 0,
    basement_remove_windows: bool = False,
    tolerance: float = 0.01,
) -> None:
    if roof_geometry is not None:
        if isinstance(roof_geometry, dict):
            if "geometry" in roof_geometry:
                faces = [_parse_face3d_input(item) for item in roof_geometry["geometry"]]
                clerestory_raw = roof_geometry.get("clerestory_parameters")
                if clerestory_raw and building.unique_stories:
                    from dragonfly.clerestoryparameter import DetailedClerestory

                    clerestory = [
                        DetailedClerestory.from_dict(c) if isinstance(c, dict) else c
                        for c in clerestory_raw
                    ]
                    building.unique_stories[-1].roof = RoofSpecification(
                        faces,
                        clerestory_parameters=clerestory,
                    )
                else:
                    building.add_roof_geometry(faces, tolerance=tolerance)
            else:
                building.add_roof_geometry([_parse_face3d_input(roof_geometry)], tolerance=tolerance)
        elif isinstance(roof_geometry, list):
            if roof_geometry and isinstance(roof_geometry[0], dict) and "geometry" in roof_geometry[0]:
                all_faces = [
                    _parse_face3d_input(face)
                    for spec_item in roof_geometry
                    for face in spec_item["geometry"]
                ]
                building.add_roof_geometry(all_faces, tolerance=tolerance)
            else:
                faces = [_parse_face3d_input(item) for item in roof_geometry]
                building.add_roof_geometry(faces, tolerance=tolerance)
        else:
            raise ValueError(
                "roof_geometry must be a list of Face3D point loops/dicts or a RoofSpecification dict."
            )
    if basement_count and int(basement_count) > 0:
        building.make_basement_stories(
            int(basement_count),
            remove_windows=bool(basement_remove_windows),
            tolerance=tolerance,
        )


def create_dragonfly_building(
    *,
    garden_root: str,
    story_targets: list[dict[str, Any]] | None = None,
    identifier: str | None = None,
    model_target: dict[str, Any] | None = None,
    sort_stories: bool = True,
    display_name: str | None = None,
    separate_top_bottom_floors: bool = False,
    roof_geometry: Any = None,
    basement_count: int = 0,
    basement_remove_windows: bool = False,
    tolerance: float | None = None,
) -> dict[str, Any]:
    """Create a Dragonfly Building in a model from Story targets."""
    if not story_targets:
        raise ValueError(
            "create_dragonfly_building requires story_targets. Pass the "
            "story_target values returned by create_dragonfly_story."
        )
    normalized_story_targets = [
        normalize_dragonfly_object_target(
            _target_from_response(target, "story"),
            expected_type="story",
        )
        for target in story_targets
    ]
    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root, model_target, object_targets=normalized_story_targets,
    )
    stories = [
        Story.from_dict(_load_object_dict(garden_root_path, target))
        for target in normalized_story_targets
    ]
    resolved_identifier = identifier or _identifier_from_display_name(display_name)
    if resolved_identifier is not None:
        resolved_identifier = _clean_dragonfly_identifier(resolved_identifier)
    if resolved_identifier is None:
        raise ValueError("create_dragonfly_building requires identifier or display_name.")
    building = Building(
        resolved_identifier,
        unique_stories=stories,
        sort_stories=sort_stories,
    )
    if display_name:
        building.display_name = display_name
    if separate_top_bottom_floors:
        separate_building_top_bottom_stories(building)
    _apply_roof_and_basements(
        building,
        roof_geometry=roof_geometry,
        basement_count=basement_count,
        basement_remove_windows=basement_remove_windows,
        tolerance=0.01 if tolerance is None else float(tolerance),
    )
    objects_to_add = [("building", building.identifier)]
    for story in building.unique_stories:
        objects_to_add.append(("story", story.identifier))
        for room in story.room_2ds:
            objects_to_add.append(("room2d", room.identifier))
    _ensure_unique_model_objects(model, objects_to_add)
    base_dragonfly_model_changed = manifest.base_dragonfly_model == resolved_model_target
    model.add_building(building)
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
        object_identifier=resolved_identifier,
    )
    response = _created_object_response(
        object_dict=building.to_dict(),
        target=target,
        garden_id=manifest.garden_id,
        model_target=updated_model_target,
        persisted_path=persisted_path,
        operation="create_dragonfly_building",
        message=f"Created Dragonfly Building: {resolved_identifier}",
        base_dragonfly_model_changed=base_dragonfly_model_changed,
    )
    response["summary_view"]["story_count"] = len(building.unique_stories)
    response["summary_view"]["separate_top_bottom_floors"] = separate_top_bottom_floors
    response["summary_view"]["basement_count"] = int(basement_count)
    return response


def _footprint_face_from_points(points: Any) -> Face3D:
    if not isinstance(points, list) or len(points) < 3:
        raise ValueError("Each footprint must be a list of at least three points.")
    vertices = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            raise ValueError("Footprint points must be [x, y] or [x, y, z] lists.")
        z = float(point[2]) if len(point) > 2 else 0.0
        vertices.append(Point3D(float(point[0]), float(point[1]), z))
    return Face3D(vertices)


def create_dragonfly_building_from_footprint(
    *,
    garden_root: str,
    identifier: str,
    footprints: list[list[list[float]]],
    floor_to_floor_heights: list[float],
    perimeter_offset: float | None = None,
    model_target: dict[str, Any] | None = None,
    display_name: str | None = None,
    tolerance: float | None = None,
    roof_geometry: Any = None,
    basement_count: int = 0,
    basement_remove_windows: bool = False,
) -> dict[str, Any]:
    """Create a Dragonfly Building from explicit footprint point loops."""
    if not footprints:
        raise ValueError("create_dragonfly_building_from_footprint requires footprints.")
    if not floor_to_floor_heights:
        raise ValueError(
            "create_dragonfly_building_from_footprint requires floor_to_floor_heights."
        )
    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
    )
    resolved_identifier = _clean_dragonfly_identifier(identifier)
    footprint_faces = [_footprint_face_from_points(footprint) for footprint in footprints]
    resolved_tol = 0.01 if tolerance is None else float(tolerance)
    building = Building.from_footprint(
        resolved_identifier,
        footprint_faces,
        [float(height) for height in floor_to_floor_heights],
        perimeter_offset=0 if perimeter_offset is None else float(perimeter_offset),
        tolerance=0 if tolerance is None else float(tolerance),
    )
    if display_name:
        building.display_name = display_name
    _apply_roof_and_basements(
        building,
        roof_geometry=roof_geometry,
        basement_count=basement_count,
        basement_remove_windows=basement_remove_windows,
        tolerance=resolved_tol,
    )
    objects_to_add = [("building", building.identifier)]
    for story in building.unique_stories:
        objects_to_add.append(("story", story.identifier))
        for room in story.room_2ds:
            objects_to_add.append(("room2d", room.identifier))
    _ensure_unique_model_objects(model, objects_to_add)
    base_dragonfly_model_changed = manifest.base_dragonfly_model == resolved_model_target
    model.add_building(building)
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
        object_identifier=resolved_identifier,
    )
    response = _created_object_response(
        object_dict=building.to_dict(),
        target=target,
        garden_id=manifest.garden_id,
        model_target=updated_model_target,
        persisted_path=persisted_path,
        operation="create_dragonfly_building_from_footprint",
        message=f"Created Dragonfly Building from footprint: {resolved_identifier}",
        include_object_dict=False,
        base_dragonfly_model_changed=base_dragonfly_model_changed,
    )
    response["summary_view"].update(
        {
            "source_geometry": "footprint_points",
            "footprint_count": len(footprint_faces),
            "story_count": len(floor_to_floor_heights),
            "unique_story_count": len(building.unique_stories),
            "perimeter_offset": perimeter_offset,
            "basement_count": int(basement_count),
        }
    )
    return response


def create_dragonfly_building_from_all_story_geometry(
    *,
    garden_root: str,
    identifier: str,
    all_story_geometry: list[list[Any]],
    floor_to_floor_heights: list[float],
    perimeter_offset: float | None = None,
    model_target: dict[str, Any] | None = None,
    display_name: str | None = None,
    tolerance: float | None = None,
    roof_geometry: Any = None,
    basement_count: int = 0,
    basement_remove_windows: bool = False,
) -> dict[str, Any]:
    """Create a Dragonfly Building from per-story room floor Face3D geometry."""
    if not all_story_geometry:
        raise ValueError(
            "create_dragonfly_building_from_all_story_geometry requires all_story_geometry."
        )
    if not floor_to_floor_heights:
        raise ValueError(
            "create_dragonfly_building_from_all_story_geometry requires floor_to_floor_heights."
        )
    garden_root_path, manifest, resolved_model_target, model = load_target_model(
        garden_root,
        model_target,
    )
    resolved_identifier = _clean_dragonfly_identifier(identifier)
    story_face_lists = [
        [_parse_face3d_input(face) for face in story_faces]
        for story_faces in all_story_geometry
    ]
    resolved_tol = 0.01 if tolerance is None else float(tolerance)
    building = Building.from_all_story_geometry(
        resolved_identifier,
        story_face_lists,
        [float(height) for height in floor_to_floor_heights],
        perimeter_offset=0 if perimeter_offset is None else float(perimeter_offset),
        tolerance=resolved_tol,
    )
    if display_name:
        building.display_name = display_name
    _apply_roof_and_basements(
        building,
        roof_geometry=roof_geometry,
        basement_count=basement_count,
        basement_remove_windows=basement_remove_windows,
        tolerance=resolved_tol,
    )
    objects_to_add = [("building", building.identifier)]
    for story in building.unique_stories:
        objects_to_add.append(("story", story.identifier))
        for room in story.room_2ds:
            objects_to_add.append(("room2d", room.identifier))
    _ensure_unique_model_objects(model, objects_to_add)
    base_dragonfly_model_changed = manifest.base_dragonfly_model == resolved_model_target
    model.add_building(building)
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
        object_identifier=resolved_identifier,
    )
    response = _created_object_response(
        object_dict=building.to_dict(),
        target=target,
        garden_id=manifest.garden_id,
        model_target=updated_model_target,
        persisted_path=persisted_path,
        operation="create_dragonfly_building_from_all_story_geometry",
        message=f"Created Dragonfly Building from all story geometry: {resolved_identifier}",
        include_object_dict=False,
        base_dragonfly_model_changed=base_dragonfly_model_changed,
    )
    response["summary_view"].update(
        {
            "source_geometry": "all_story_geometry",
            "story_count": len(floor_to_floor_heights),
            "unique_story_count": len(building.unique_stories),
            "perimeter_offset": perimeter_offset,
            "basement_count": int(basement_count),
        }
    )
    return response
