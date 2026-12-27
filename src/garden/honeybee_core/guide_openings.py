"""Honeybee aperture creation from Ladybug Geometry guide surfaces."""

from __future__ import annotations

from typing import Any

from honeybee.boundarycondition import Outdoors

from garden.contracts import make_report
from garden.honeybee_core.creation import (
    _guide_surfaces_on_host,
    _load_target_model,
    _model_object_identifiers,
    _resolve_object_target_for_model,
    _save_changed_model,
    _save_receipt,
)
from garden.honeybee_core.geometry import validate_face_sub_faces
from garden.honeybee_core.locate import ensure_face_host, find_object
from garden.honeybee_core.postprocess import (
    apply_honeybee_postprocess,
    attach_postprocess_result,
)
from garden.honeybee_core.targets import object_summary


def create_honeybee_apertures_by_guide_surface(
    *,
    garden_root: str,
    host_target: dict[str, Any],
    guide_surfaces: list[dict[str, Any]],
    model_target: dict[str, Any] | None = None,
    tolerance: float = 0.01,
    identifier_prefix: str | None = None,
    postprocess_strategy: str | None = None,
) -> dict[str, Any]:
    """Create apertures from Face3D guide surfaces on a Honeybee Face."""
    if not isinstance(guide_surfaces, list) or not guide_surfaces:
        raise ValueError("guide_surfaces must contain at least one Face3D dictionary.")
    if tolerance <= 0:
        raise ValueError("tolerance must be greater than 0.")

    host_target = _resolve_object_target_for_model(host_target)
    garden_root_path, manifest, model_target, model = _load_target_model(
        garden_root,
        model_target,
        object_targets=[host_target],
        target_labels=["host_target"],
    )
    host = ensure_face_host(find_object(model, host_target))
    if not isinstance(host.boundary_condition, Outdoors):
        raise ValueError(
            "host_target must identify a Honeybee Face with an Outdoors "
            "boundary condition."
        )
    validate_face_sub_faces(host)

    model_identifier = str(model_target["model_identifier"])
    parent = {**host_target.get("parent", {}), "face_identifier": host.identifier}
    created, created_targets, reused_targets, skipped = _guide_surfaces_on_host(
        host,
        guide_surfaces=guide_surfaces,
        angle_tolerance=model.angle_tolerance,
        tolerance=tolerance,
        identifier_prefix=identifier_prefix,
        manifest=manifest,
        model_identifier=model_identifier,
        parent=parent,
        used_model_ids=_model_object_identifiers(model),
        allow_disambiguate=False,
        include_host_identifier=False,
    )

    object_summaries = [
        object_summary(target, aperture.to_dict())
        for target, aperture in zip(created_targets, created, strict=True)
    ]
    if created:
        model, postprocess = apply_honeybee_postprocess(
            model=model,
            garden_id=manifest.garden_id,
            model_identifier=model_identifier,
            operation="create_honeybee_apertures_by_guide_surface",
            target=host_target,
            object_type="aperture",
            strategy=postprocess_strategy,
        )
        updated_target, persisted_path = _save_changed_model(
            garden_root_path,
            manifest,
            model_target,
            model,
        )
        receipt = _save_receipt(
            garden_id=manifest.garden_id,
            model_target=updated_target,
            persisted_path=persisted_path,
            operation="create_honeybee_apertures_by_guide_surface",
            object_target=host_target,
            change_details={
                "created_targets": created_targets,
                "reused_targets": reused_targets,
                "skipped": skipped,
            },
        )
    else:
        postprocess = {}
        updated_target = model_target
        receipt = _save_receipt(
            garden_id=manifest.garden_id,
            model_target=model_target,
            persisted_path=str(model_target.get("path", "")),
            operation="create_honeybee_apertures_by_guide_surface",
            object_target=host_target,
            change_details={
                "created_targets": [],
                "reused_targets": reused_targets,
                "skipped": skipped,
            },
            status="no_change",
        )

    targets = [*created_targets, *reused_targets]
    response = {
        "target": targets[0] if targets else None,
        "aperture_target": targets[0] if targets else None,
        "targets": targets,
        "created_targets": created_targets,
        "reused_targets": reused_targets,
        "skipped": skipped,
        "model_target": updated_target,
        "summary_view": {
            "host_target": host_target,
            "guide_count": len(guide_surfaces),
            "created_count": len(created_targets),
            "reused_count": len(reused_targets),
            "skipped_count": len(skipped),
            "skipped": skipped,
            "objects": object_summaries,
        },
        "persistence_receipt": receipt,
        "report": make_report(
            status="ok",
            message=(
                f"Created {len(created_targets)} Honeybee aperture(s) from guide "
                f"surfaces on Face: {host.identifier}."
            ),
            warnings=[item["message"] for item in skipped],
        ),
    }
    if not created:
        response["runtime_status"] = "no_change"
    return attach_postprocess_result(response, postprocess)
