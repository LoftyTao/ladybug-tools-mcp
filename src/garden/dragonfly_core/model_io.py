"""Dragonfly model I/O, compact summary, and validation inside a Garden."""

from __future__ import annotations

from collections.abc import Sequence
from collections import Counter
import json
from pathlib import Path
from typing import Any

from dragonfly.model import Model

from garden.dragonfly_core.targets import (
    is_dragonfly_model_target,
    normalize_dragonfly_object_target,
)
from garden.manifest import GardenManifest
from garden.model_io import (
    _load_model,
    _save_model,
    resolve_model_target_for_object_targets,
)
from garden.paths import require_garden_root
from garden.contracts import make_report


def load_dragonfly_model(garden_root: Path, model_target: dict[str, Any]) -> Model:
    """Load a Dragonfly model from a Garden model target."""
    return _load_model(
        garden_root,
        model_target,
        target_kind="dragonfly",
        loader=lambda path: Model.from_dfjson(str(path), cleanup_irrational=False),
    )


def resolve_model_target(
    garden_root: Path,
    model_target: dict[str, Any] | None = None,
    *,
    object_targets: Sequence[dict[str, Any]] = (),
    target_labels: Sequence[str] | None = None,
    manifest: GardenManifest | None = None,
) -> tuple[GardenManifest, dict[str, Any]]:
    """Resolve an explicit Dragonfly model target, object-owned model, or Garden base model."""
    return resolve_model_target_for_object_targets(
        garden_root,
        domain="dragonfly",
        model_target=model_target,
        object_targets=object_targets,
        target_labels=target_labels,
        manifest=manifest,
    )


def save_dragonfly_model(
    garden_root: Path,
    manifest: GardenManifest,
    model: Model,
    *,
    name: str | None = None,
    indent: int | None = 2,
    included_prop: list[str] | None = None,
    set_base: bool = False,
    staged_deletes: Sequence[str] = (),
) -> tuple[dict[str, Any], str]:
    """Save a Dragonfly model into Garden authoring truth and update manifest."""
    output_name = name or model.identifier
    content = json.dumps(model.to_dict(included_prop=included_prop), indent=indent).encode("utf-8")
    return _save_model(
        garden_root,
        manifest,
        domain="dragonfly",
        output_name=output_name,
        content=content,
        set_base=set_base,
        staged_deletes=staged_deletes,
    )


def load_target_model(
    garden_root: str,
    model_target: dict[str, Any] | None,
    *,
    object_targets: Sequence[dict[str, Any]] = (),
    target_labels: Sequence[str] | None = None,
    host_target: dict[str, Any] | None = None,
    expected_host_type: str | None = None,
    story_target: dict[str, Any] | None = None,
    room2d_target: dict[str, Any] | None = None,
) -> tuple[Path, GardenManifest, dict[str, Any], Model]:
    """Resolve geometry hosts and selected objects against a single Garden snapshot."""
    root = require_garden_root(garden_root)
    manifest = GardenManifest.read(root)
    if host_target is not None and (
        expected_host_type == "model" or (expected_host_type is None and is_dragonfly_model_target(host_target))
    ):
        _, host_model = resolve_model_target(root, host_target, manifest=manifest)
        if model_target is not None:
            _, selected = resolve_model_target(root, model_target, manifest=manifest)
            if selected != host_model:
                raise ValueError("host_target and model_target identify different Dragonfly models.")
        model_target, host_target = host_model, None

    objects = list(object_targets)
    labels = list(target_labels) if target_labels is not None else [f"targets[{i}]" for i in range(len(objects))]
    for label, ref, expected in (
        ("host_target", host_target, expected_host_type),
        ("story_target", story_target, "story"),
        ("room2d_target", room2d_target, "room2d"),
    ):
        if ref is not None:
            objects.append(normalize_dragonfly_object_target(ref, expected_type=expected))
            labels.append(label)
    _, resolved = resolve_model_target(
        root, model_target, object_targets=objects, target_labels=labels, manifest=manifest,
    )
    return root, manifest, resolved, load_dragonfly_model(root, resolved)


def save_changed_model(
    garden_root: Path,
    manifest: GardenManifest,
    model_target: dict[str, Any],
    model: Model,
    *,
    staged_deletes: Sequence[str] = (),
) -> tuple[dict[str, Any], str]:
    """Keep the registered file name and base selection when saving edits."""
    return save_dragonfly_model(
        garden_root, manifest, model,
        name=model_target["model_identifier"],
        set_base=manifest.base_dragonfly_model == model_target,
        staged_deletes=staged_deletes,
    )


def get_dragonfly_model_summary(
    *,
    garden_root: str,
    model_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return compact Dragonfly model counts and metadata without DFJSON body."""
    garden_root_path = require_garden_root(garden_root)
    manifest, resolved_model_target = resolve_model_target(garden_root_path, model_target)
    model = load_dragonfly_model(garden_root_path, resolved_model_target)
    metadata: dict[str, Any] = {
        "identifier": model.identifier,
        "display_name": model.display_name,
        "units": model.units,
        "tolerance": model.tolerance,
        "angle_tolerance": model.angle_tolerance,
    }
    for attr in ("average_story_count", "average_height", "footprint_area", "floor_area", "volume"):
        value = getattr(model, attr, None)
        if value is not None:
            metadata[attr] = value
    return {
        "model_target": resolved_model_target,
        "summary_view": {
            "garden_target": manifest.target(),
            "model_target": resolved_model_target,
            "base_dragonfly_model": manifest.base_dragonfly_model,
            "counts": {
                "buildings": len(model.buildings),
                "stories": len(model.stories),
                "room2ds": len(model.room_2ds),
                "context_shades": len(model.context_shades),
            },
            "metadata": metadata,
        },
        "report": make_report(status="ok", message=f"Summarized Dragonfly model: {model.identifier}"),
    }


def validate_dragonfly_model(
    *,
    garden_root: str,
    model_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a Dragonfly model and return structured validation issues."""
    garden_root_path = require_garden_root(garden_root)
    manifest, resolved_model_target = resolve_model_target(garden_root_path, model_target)
    model = load_dragonfly_model(garden_root_path, resolved_model_target)

    try:
        issues = model.check_all(raise_exception=False, detailed=True)
    except Exception as exc:  # pragma: no cover - SDK-raised diagnostics
        raise ValueError(f"Failed to validate Dragonfly model. {exc}") from exc

    issue_codes = [issue["code"] for issue in issues if isinstance(issue, dict) and isinstance(issue.get("code"), str)]
    issue_types = [issue["error_type"] for issue in issues if isinstance(issue, dict) and isinstance(issue.get("error_type"), str)]
    element_types = [issue["element_type"] for issue in issues if isinstance(issue, dict) and isinstance(issue.get("element_type"), str)]
    is_valid = len(issues) == 0

    return {
        "model_target": resolved_model_target,
        "is_valid": is_valid,
        "valid": is_valid,
        "issues": issues,
        "summary_view": {
            "garden_target": manifest.target(),
            "model_target": resolved_model_target,
            "model_identifier": str(resolved_model_target["model_identifier"]),
            "is_valid": is_valid,
            "issue_count": len(issues),
            "issue_codes": sorted(set(issue_codes)),
            "issue_types": sorted(set(issue_types)),
            "issue_counts_by_code": dict(sorted(Counter(issue_codes).items())),
            "issue_counts_by_type": dict(sorted(Counter(issue_types).items())),
            "issue_element_types": sorted(set(element_types)),
            "object_counts": {
                "buildings": len(model.buildings),
                "stories": len(model.stories),
                "room2ds": len(model.room_2ds),
                "room3ds": len(model.room_3ds),
                "context_shades": len(model.context_shades),
            },
        },
        "report": make_report(
            status="ok" if is_valid else "invalid",
            message=(
                f"Dragonfly model is valid: {model.identifier}"
                if is_valid
                else f"Dragonfly model has {len(issues)} validation issue(s): {model.identifier}"
            ),
            details={
                "is_valid": is_valid,
                "issue_count": len(issues),
                "issue_codes": sorted(set(issue_codes)),
                "issue_types": sorted(set(issue_types)),
            },
        ),
    }
