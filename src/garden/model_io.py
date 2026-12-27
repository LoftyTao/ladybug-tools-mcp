"""Shared model-file persistence helpers for Garden model domains."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
from pathlib import Path
from typing import Any

from garden.manifest import GardenManifest, write_json_file
from garden.targets import ModelTarget
from garden.paths import (
    reject_windows_alias,
    require_garden_root,
    resolve_contained_path,
    slugify_name,
    to_posix_relative,
    validate_portable_file_name,
)
from garden.contracts import make_persistence_receipt, make_report

_MODEL_SUFFIXES = {
    "honeybee": ".hbjson",
    "dragonfly": ".dfjson",
    "fairyfly": ".ffjson",
}


def normalize_domain_model_target(value: Any, *, domain: str | None = None) -> tuple[str, dict[str, Any]]:
    """Normalize aliases without inventing an identity for an empty target."""
    if not isinstance(value, dict) or not value:
        raise ValueError("model_target must be a non-empty model target dictionary.")
    kind = value.get("target_type")
    resolved = domain.strip().lower() if domain is not None else str(kind).removesuffix("_model")
    if resolved not in _MODEL_SUFFIXES or kind != f"{resolved}_model":
        raise ValueError("model_target type must match the requested Honeybee, Dragonfly or Fairyfly domain.")
    if resolved == "fairyfly" and "id" not in value:
        value = {**value, "id": value.get("model_identifier")}
    return resolved, ModelTarget.normalize(value, resolved)


def resolve_garden_model_target(
    garden_root: str | Path,
    model_target: Any,
    *,
    domain: str | None = None,
    manifest: GardenManifest | None = None,
    allow_base_fallback: bool = False,
) -> tuple[GardenManifest, str, dict[str, Any]]:
    """Resolve a short or complete target to the one registered Garden file."""
    root = Path(garden_root).expanduser().resolve()
    manifest = manifest or GardenManifest.read(root)
    if model_target is None and allow_base_fallback and domain in _MODEL_SUFFIXES:
        model_target = getattr(manifest, f"base_{domain}_model")
        if model_target is None:
            raise ValueError(f"Garden has no base {domain.title()} model. Create or set one first.")
    domain, request = normalize_domain_model_target(model_target, domain=domain)
    if request.get("garden_id", manifest.garden_id) != manifest.garden_id:
        raise ValueError(f"{domain.title()} model target belongs to a different Garden.")
    identifier = request["id"]

    def matches(item: dict[str, Any]) -> bool:
        return item.get("domain") == domain and identifier in (item.get("id"), item.get("model_identifier"))

    candidates = [item for item in manifest.models if matches(item)]
    # Older Gardens may only have a base-model entry.
    base = getattr(manifest, f"base_{domain}_model")
    if not candidates and base and matches(base):
        candidates = [base]
    if len(candidates) != 1:
        reason = "ambiguous" if candidates else "not registered"
        raise ValueError(f"{domain.title()} model {identifier!r} is {reason} in this Garden.")
    _, registered = normalize_domain_model_target(candidates[0], domain=domain)
    if registered.get("garden_id", manifest.garden_id) != manifest.garden_id:
        raise ValueError("Registered model belongs to a different Garden.")
    path = resolve_contained_path(root, registered.get("path"), label="Registered model path")
    if "path" in request and resolve_contained_path(root, request["path"], label="Model target path") != path:
        raise ValueError(f"Model target path does not match registered path {registered['path']!r}.")
    if not path.is_file():
        raise ValueError(f"{domain.title()} model file not found in Garden: {registered['path']}")
    return manifest, domain, {**registered, "garden_id": manifest.garden_id}


def validate_object_target_ownership(
    target: dict[str, Any],
    *,
    manifest: GardenManifest,
    expected_domain: str,
    expected_model_identifier: str | None = None,
    label: str = "target",
) -> None:
    """Validate identity before looking up a local ID, even for single-object edits."""
    if not isinstance(target, dict) or target.get("domain") != expected_domain:
        raise ValueError(f"{label} must reference domain {expected_domain!r}.")
    owner = target.get("model_identifier")
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError(f"{label}.model_identifier is required.")
    if target.get("garden_id", manifest.garden_id) != manifest.garden_id:
        raise ValueError(f"{label} belongs to a different Garden.")
    if expected_model_identifier is not None and owner != expected_model_identifier:
        raise ValueError(f"{label} belongs to {expected_domain.title()} model {owner!r}, expected {expected_model_identifier!r}.")
    if target.get("model_target") is not None:
        _, embedded = normalize_domain_model_target(target["model_target"], domain=expected_domain)
        if embedded["id"] != owner or embedded.get("garden_id", manifest.garden_id) != manifest.garden_id:
            raise ValueError(f"{label}.model_target conflicts with its owner.")


def resolve_model_target_for_object_targets(
    garden_root: Path,
    *,
    domain: str,
    model_target: dict[str, Any] | None = None,
    object_targets: Sequence[dict[str, Any]] = (),
    target_labels: Sequence[str] | None = None,
    manifest: GardenManifest | None = None,
) -> tuple[GardenManifest, dict[str, Any]]:
    """Prefer explicit selection, then object ownership, then the base model."""
    manifest = manifest or GardenManifest.read(garden_root)
    labels = target_labels if target_labels is not None else [
        "target" if len(object_targets) == 1 else f"targets[{i}]" for i in range(len(object_targets))
    ]
    requested_id = None
    if model_target is not None:
        _, requested = normalize_domain_model_target(model_target, domain=domain)
        requested_id = requested["id"]
    owners = set()
    for target, label in zip(object_targets, labels, strict=True):
        validate_object_target_ownership(
            target, manifest=manifest, expected_domain=domain, expected_model_identifier=requested_id, label=label
        )
        owners.add(target["model_identifier"])
    if len(owners) > 1:
        raise ValueError(f"Targets identify different {domain.title()} models: {sorted(owners)}.")
    if model_target is None and owners:
        model_target = _model_target_for_manifest(manifest.garden_id, owners.pop(), domain)
    _, _, resolved = resolve_garden_model_target(
        garden_root, model_target, domain=domain, manifest=manifest, allow_base_fallback=True
    )
    return manifest, resolved


def _model_filename(identifier: str, domain: str) -> str:
    model_kind = f"{domain.title()} model"
    if not identifier.strip():
        raise ValueError(f"{model_kind} identifier must not be empty.")
    return validate_portable_file_name(
        f"{identifier}{_MODEL_SUFFIXES[domain]}", label=f"{model_kind} file name"
    )


def _model_target_for_manifest(
    garden_id: str, model_identifier: str, domain: str, path: str | None = None
) -> dict[str, Any]:
    target: dict[str, Any] = {
        "target_type": f"{domain}_model",
        "id": model_identifier,
        "garden_id": garden_id,
        "domain": domain,
        "model_identifier": model_identifier,
    }
    if path:
        target["path"] = path
    return target


def _load_model(
    garden_root: Path,
    model_target: dict[str, Any],
    *,
    target_kind: str,
    loader: Callable[[Path], Any],
) -> Any:
    _, _, registered = resolve_garden_model_target(garden_root, model_target, domain=target_kind)
    return loader(resolve_contained_path(garden_root, registered["path"], label="Model path"))


def _save_model(
    garden_root: Path,
    manifest: GardenManifest,
    *,
    domain: str,
    output_name: str,
    content: bytes,
    set_base: bool,
    set_default_base: bool = True,
    staged_writes: Mapping[str, bytes] | None = None,
    staged_deletes: Sequence[str] = (),
) -> tuple[dict[str, Any], str]:
    model_kind = f"{domain.title()} model"
    persisted_path = (
        Path("models") / domain / _model_filename(output_name, domain)
    ).as_posix()
    other_models = [item for item in manifest.models if item.get("domain") == domain and item.get("model_identifier") != output_name]
    reject_windows_alias(output_name, (item.get("model_identifier") for item in other_models), label=f"{model_kind} identifier")
    reject_windows_alias(persisted_path, (item.get("path") for item in other_models), label=f"{model_kind} path")
    target = _model_target_for_manifest(
        manifest.garden_id, output_name, domain, persisted_path
    )
    manifest.models = [
        item
        for item in manifest.models
        if not (
            item.get("domain") == domain
            and item.get("model_identifier") == output_name
        )
    ]
    manifest.models.append(target)
    if set_base or (
        set_default_base and getattr(manifest, f"base_{domain}_model") is None
    ):
        setattr(manifest, f"base_{domain}_model", target)
    manifest.write(
        garden_root,
        staged_writes={**(staged_writes or {}), persisted_path: content},
        staged_deletes=staged_deletes,
    )
    return target, persisted_path


def make_typed_object_target(
    *,
    target_type: str,
    domain: str,
    garden_id: str,
    kind: str,
    identifier: str,
    path: str,
    allowed_kinds: set[str],
    domain_label: str,
) -> dict[str, Any]:
    """Build a Garden-backed typed SDK object target."""
    if kind not in allowed_kinds:
        allowed = ", ".join(sorted(allowed_kinds))
        raise ValueError(f"Unsupported {domain_label} object kind: {kind}. Allowed: {allowed}.")
    return {
        "target_type": target_type,
        "domain": domain,
        "kind": kind,
        "id": identifier,
        "identifier": identifier,
        "path": path,
        "garden_id": garden_id,
    }


def normalize_typed_object_target(
    value: Any,
    *,
    target_type: str,
    domain: str,
    allowed_kinds: set[str],
    domain_label: str,
    expected_kind: str | None = None,
) -> dict[str, Any]:
    """Validate and copy a typed SDK object target dict."""
    if not isinstance(value, dict):
        raise ValueError(f"Expected a {domain_label} object target dict.")
    if "selector" in value:
        raise ValueError(f"{domain_label} object targets do not accept selector-shaped inputs.")
    if value.get("target_type") != target_type:
        raise ValueError(f"target must have target_type '{target_type}'.")
    if value.get("domain") != domain:
        raise ValueError(f"target must reference domain '{domain}'.")
    kind = value.get("kind")
    if kind not in allowed_kinds:
        allowed = ", ".join(sorted(allowed_kinds))
        raise ValueError(f"target kind must be one of: {allowed}.")
    if expected_kind is not None and kind != expected_kind:
        raise ValueError(f"Expected {domain_label} target kind '{expected_kind}'.")
    for field in ("id", "identifier", "path", "garden_id"):
        field_value = value.get(field)
        if not isinstance(field_value, str) or not field_value:
            raise ValueError(f"{domain_label} target requires non-empty '{field}'.")
    return dict(value)


def save_typed_object(
    *,
    garden_root: str | Path,
    domain: str,
    target_type: str,
    domain_label: str,
    kind: str,
    identifier: str,
    obj: Any,
    kind_to_class: Mapping[str, type],
    serializer: Callable[[Any], dict[str, Any]] | None = None,
    include_body: bool = False,
) -> dict[str, Any]:
    """Persist one SDK object under ``models/<domain>/<kind>/`` with compact handoff."""
    root = require_garden_root(garden_root)
    manifest = GardenManifest.read(root)
    expected_cls = kind_to_class.get(kind)
    if expected_cls is None:
        allowed = ", ".join(sorted(kind_to_class))
        raise ValueError(f"Unsupported {domain_label} object kind: {kind}. Allowed: {allowed}.")
    if not isinstance(obj, expected_cls):
        raise ValueError(f"Expected {expected_cls.__name__} for {domain_label} kind '{kind}'.")

    if serializer is not None:
        object_dict = serializer(obj)
    else:
        if not hasattr(obj, "to_dict"):
            raise ValueError(f"{domain_label} object must expose to_dict().")
        object_dict = obj.to_dict()

    object_path = root / "models" / domain / kind / f"{slugify_name(identifier)}.json"
    persisted_path = to_posix_relative(object_path, root)
    target = make_typed_object_target(
        target_type=target_type,
        domain=domain,
        garden_id=manifest.garden_id,
        kind=kind,
        identifier=identifier,
        path=persisted_path,
        allowed_kinds=set(kind_to_class),
        domain_label=domain_label,
    )
    write_json_file(object_path, object_dict, ensure_ascii=False)
    receipt = make_persistence_receipt(
        status="persisted",
        garden_id=manifest.garden_id,
        persisted_path=persisted_path,
        change_summary={"operation": f"save_{domain}_object", "target": target},
    )
    result = {
        "target": target,
        "summary_view": {
            "garden_target": manifest.target(),
            "target": target,
            "domain": domain,
            "kind": kind,
            "identifier": identifier,
            "object_type": object_dict.get("type") or obj.__class__.__name__,
            "body_returned": include_body,
        },
        "persistence_receipt": receipt,
        "report": make_report(status="ok", message=f"Saved {domain_label} object: {identifier}"),
    }
    if include_body:
        result["object_dict"] = object_dict
    return result


def load_typed_object(
    *,
    garden_root: str | Path,
    target: dict[str, Any],
    domain: str,
    target_type: str,
    domain_label: str,
    kind_to_class: Mapping[str, type],
    deserializer: Callable[[str, dict[str, Any]], Any] | None = None,
    expected_kind: str | None = None,
) -> Any:
    """Load one typed SDK object from a Garden-contained JSON file."""
    root = require_garden_root(garden_root)
    manifest = GardenManifest.read(root)
    normalized = normalize_typed_object_target(
        target,
        target_type=target_type,
        domain=domain,
        allowed_kinds=set(kind_to_class),
        domain_label=domain_label,
        expected_kind=expected_kind,
    )
    if normalized["garden_id"] != manifest.garden_id:
        raise ValueError(f"{domain_label} target belongs to a different Garden.")
    record_path = (root / normalized["path"]).resolve()
    record_path.relative_to(root)
    with record_path.open("r", encoding="utf-8") as handle:
        record = json.load(handle)
    if not isinstance(record, dict):
        raise ValueError(f"{domain_label} object file must contain a JSON object.")
    if "object_dict" in record:
        raise ValueError(f"{domain_label} storage must be native object JSON, not wrapped object_dict.")
    kind = str(normalized["kind"])
    if deserializer is not None:
        return deserializer(kind, record)
    cls = kind_to_class[kind]
    try:
        return cls.from_dict(record)
    except Exception as exc:  # pragma: no cover - SDK diagnostics vary by class
        raise ValueError(f"Could not load {domain_label} {kind} object. {exc}") from exc


def load_typed_objects(
    *,
    targets: list[dict[str, Any]],
    expected_kind: str,
    loader: Callable[..., Any],
    **kwargs: Any,
) -> list[Any]:
    """Load a non-empty list of typed SDK objects of one kind."""
    if not targets:
        raise ValueError(f"At least one {expected_kind} target is required.")
    return [loader(target=target, expected_kind=expected_kind, **kwargs) for target in targets]


def _numeric_coords(value: Any, *, length: int, field_name: str) -> tuple[float, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) != length:
        raise ValueError(f"{field_name} must be a Point{length}D coordinate list.")
    try:
        return tuple(float(item) for item in value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must contain numeric coordinates.") from exc


def points2d_polygon(points: list[list[float]], *, field_name: str) -> Any:
    """Create a Ladybug Polygon2D from 2D coordinate pairs."""
    from ladybug_geometry.geometry2d.pointvector import Point2D
    from ladybug_geometry.geometry2d.polygon import Polygon2D

    if len(points) < 3:
        raise ValueError(f"{field_name} must include at least three 2D points.")
    return Polygon2D(
        tuple(
            Point2D(*_numeric_coords(point, length=2, field_name=f"{field_name}[{index}]"))
            for index, point in enumerate(points)
        )
    )


def points2d_polyline(points: list[list[float]], *, field_name: str) -> Any:
    """Create a LineSegment2D (2 points) or Polyline2D (3+ points) from 2D pairs."""
    from ladybug_geometry.geometry2d.line import LineSegment2D
    from ladybug_geometry.geometry2d.pointvector import Point2D
    from ladybug_geometry.geometry2d.polyline import Polyline2D

    if len(points) < 2:
        raise ValueError(f"{field_name} must include at least two 2D points.")
    vertices = [
        Point2D(*_numeric_coords(point, length=2, field_name=f"{field_name}[{index}]"))
        for index, point in enumerate(points)
    ]
    if len(vertices) == 2:
        return LineSegment2D.from_end_points(vertices[0], vertices[1])
    return Polyline2D(tuple(vertices))


def points3d_list(points: list[list[float]] | None, *, field_name: str) -> list[Any] | None:
    """Convert optional 3D coordinate triples into Ladybug Point3D objects."""
    if points is None:
        return None
    from ladybug_geometry.geometry3d.pointvector import Point3D

    return [
        Point3D(*_numeric_coords(point, length=3, field_name=f"{field_name}[{index}]"))
        for index, point in enumerate(points)
    ]
