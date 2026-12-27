"""Ladybug and Ladybug-Radiance fast solar geometry study services."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import math
import os
from pathlib import Path
from statistics import mean
import tempfile
import threading
from typing import Any, Iterator

from ladybug.color import Color, Colorset
from ladybug.datacollection import HourlyDiscontinuousCollection
from ladybug.datatype.fraction import Fraction
from ladybug.datatype.generic import GenericType
from ladybug.epw import EPW
from ladybug.graphic import GraphicContainer
from ladybug.legend import LegendParameters
from ladybug.location import Location
from ladybug.solarenvelope import SolarEnvelope
from ladybug.sunpath import Sunpath
from ladybug.viewsphere import ViewSphere
from ladybug_display.extension.study.directsun import direct_sun_study_to_vis_set
from ladybug_display.extension.study.radiation import radiation_study_to_vis_set
from ladybug_display.extension.viewsphere import view_sphere_to_vis_set
from ladybug_display.geometry3d import (
    DisplayFace3D,
    DisplayLineSegment3D,
    DisplayMesh3D,
    DisplayPoint3D,
    DisplayPolyline3D,
    DisplayText3D,
)
from ladybug_display.visualization import (
    AnalysisGeometry,
    ContextGeometry,
    VisualizationData,
    VisualizationSet,
)
from ladybug_geometry.bounding import bounding_box
from ladybug_geometry.geometry3d import (
    Face3D,
    LineSegment3D,
    Mesh3D,
    Point3D,
    Polyline3D,
    Vector3D,
)
from ladybug_radiance.intersection import sky_intersection_matrix
from ladybug_radiance.skymatrix import SkyMatrix
from ladybug_radiance.study.directsun import DirectSunStudy
from ladybug_radiance.study.radiation import RadiationStudy

from garden.analysis_period import analysis_period_from_input
from garden.contracts import make_report
from garden.data_collection import DATA_COLLECTION_TARGET_TYPE, load_data_collection
from garden.honeybee_core.locate import find_object
from garden.honeybee_core.model_io import load_honeybee_model, resolve_model_target
from garden.manifest import GardenManifest
from garden.paths import slugify_name
from garden.ray_intersect import (
    intersect_mesh_rays,
    intersect_mesh_rays_distance,
    intersect_rays_with_mesh_faces,
    trace_ray_bounces,
    triangulate_geometry,
)
from garden.run_energy.config import resolve_garden_weather_epw
from garden.visualize.artifacts import coerce_legend_parameter, save_visualization_set
from garden.visualize.sky import _sky_matrix_from_target


# Serialize calls into ladybug_radiance.intersection which mutate process cwd via os.chdir.
_RADIANCE_CWD_LOCK = threading.RLock()


@contextmanager
def _radiance_cwd_guard() -> Iterator[Path]:
    """Acquire process-wide lock, yield a temporary sim folder, and restore cwd safely."""
    with _RADIANCE_CWD_LOCK:
        saved_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as sim_dir:
            try:
                yield Path(sim_dir)
            finally:
                try:
                    os.chdir(saved_cwd)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Shared geometry, vector, sky, and output helpers
# ---------------------------------------------------------------------------

def _coerce_mesh3d(raw: dict[str, Any]) -> Mesh3D:
    if not isinstance(raw, dict):
        raise ValueError("study_mesh must be a Mesh3D or Face3D dictionary.")
    data = dict(raw)
    if data.get("type") == "Face3D":
        face = Face3D.from_dict(data)
        return Mesh3D.from_face_vertices([face.vertices])
    data.setdefault("type", "Mesh3D")
    return Mesh3D.from_dict(data)


def _coerce_context_item(raw: dict[str, Any]) -> Face3D | Mesh3D:
    if not isinstance(raw, dict):
        raise ValueError("Each context_geometry entry must be a Face3D or Mesh3D dict.")
    data = dict(raw)
    gtype = data.get("type")
    if gtype == "Mesh3D" or "faces" in data:
        data.setdefault("type", "Mesh3D")
        return Mesh3D.from_dict(data)
    data.setdefault("type", "Face3D")
    return Face3D.from_dict(data)


def _join_meshes(meshes: list[Mesh3D]) -> Mesh3D:
    if len(meshes) == 1:
        return meshes[0]
    return Mesh3D.join_meshes(meshes)


def _geometry_from_model(
    *,
    garden_root_path: Path,
    model_target: dict[str, Any] | None,
    study_face_targets: list[dict[str, Any]] | None,
    study_room_targets: list[dict[str, Any]] | None,
    face_type_filter: str | None,
    grid_size: float | None,
) -> tuple[Mesh3D | None, list[Face3D | Mesh3D], dict[str, Any]]:
    _, resolved_target = resolve_model_target(garden_root_path, model_target)
    model = load_honeybee_model(garden_root_path, resolved_target)

    study_faces: list[Face3D] = []
    selected_ids: set[str] = set()
    for tgt in study_face_targets or []:
        obj = find_object(model, tgt)
        if hasattr(obj, "geometry"):
            study_faces.append(obj.geometry)
            selected_ids.add(obj.identifier)
    for tgt in study_room_targets or []:
        room = find_object(model, tgt)
        for face in getattr(room, "faces", []):
            if face_type_filter and type(face.type).__name__.lower() != face_type_filter.lower():
                continue
            study_faces.append(face.geometry)
            selected_ids.add(face.identifier)

    all_context: list[Face3D | Mesh3D] = []
    for room in model.rooms:
        for face in room.faces:
            if not study_faces and face_type_filter and type(face.type).__name__.lower() == face_type_filter.lower():
                study_faces.append(face.geometry)
                selected_ids.add(face.identifier)
            if face.identifier not in selected_ids:
                all_context.append(face.geometry)
            for sh in face.shades:
                all_context.append(sh.geometry)
        for sh in room.shades:
            all_context.append(sh.geometry)
    for face in model.orphaned_faces:
        if not study_faces and face_type_filter and type(face.type).__name__.lower() == face_type_filter.lower():
            study_faces.append(face.geometry)
            selected_ids.add(face.identifier)
        if face.identifier not in selected_ids:
            all_context.append(face.geometry)
        for sh in face.shades:
            all_context.append(sh.geometry)
    for sh in model.shades:
        all_context.append(sh.geometry)

    if not study_faces:
        first_room_faces = [
            face.geometry
            for room in model.rooms
            for face in room.faces
            if type(face.type).__name__.lower() in {"roofceiling", "floor"}
        ]
        if first_room_faces:
            study_faces = first_room_faces
        elif model.rooms:
            study_faces = [model.rooms[0].faces[0].geometry]

    study_mesh: Mesh3D | None = None
    if study_faces:
        if grid_size is not None and grid_size > 0:
            meshes = [face.mesh_grid(grid_size) for face in study_faces]
        else:
            meshes = [Mesh3D.from_face_vertices([face.vertices]) for face in study_faces]
        study_mesh = _join_meshes(meshes)

    return study_mesh, all_context, resolved_target


def _resolve_study_geometry(
    *,
    garden_root_path: Path,
    study_mesh: dict[str, Any] | None,
    study_face: dict[str, Any] | None,
    context_geometry: list[dict[str, Any]] | None,
    model_target: dict[str, Any] | None,
    study_face_targets: list[dict[str, Any]] | None,
    study_room_targets: list[dict[str, Any]] | None,
    face_type_filter: str | None,
    grid_size: float | None,
    require_study_mesh: bool = True,
) -> tuple[Mesh3D | None, list[Face3D | Mesh3D], dict[str, Any] | None]:
    resolved_mesh: Mesh3D | None = None
    resolved_context: list[Face3D | Mesh3D] = []
    resolved_model_target: dict[str, Any] | None = None

    if model_target is not None or study_face_targets or study_room_targets:
        resolved_mesh, resolved_context, resolved_model_target = _geometry_from_model(
            garden_root_path=garden_root_path,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
        )

    if study_mesh is not None:
        resolved_mesh = _coerce_mesh3d(study_mesh)
    elif study_face is not None:
        face = Face3D.from_dict({"type": "Face3D", **study_face})
        resolved_mesh = (
            face.mesh_grid(grid_size)
            if (grid_size is not None and grid_size > 0)
            else Mesh3D.from_face_vertices([face.vertices])
        )

    if context_geometry is not None:
        resolved_context.extend(_coerce_context_item(item) for item in context_geometry)

    if require_study_mesh and resolved_mesh is None:
        raise ValueError(
            "Provide study_mesh, study_face, or model_target with study geometry."
        )
    return resolved_mesh, resolved_context, resolved_model_target


def _resolve_sun_vectors(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    vectors: list[list[float] | dict[str, Any]] | None,
    location: dict[str, Any] | None,
    weather_target: dict[str, Any] | None,
    epw_path: str | None,
    hoys: list[float] | None,
    analysis_period: dict[str, Any] | str | None,
    north_angle: float,
    solar_time: bool,
) -> list[Vector3D]:
    if vectors:
        vec_objs: list[Vector3D] = []
        for item in vectors:
            if isinstance(item, dict):
                data = dict(item)
                data.setdefault("type", "Vector3D")
                vec_objs.append(Vector3D.from_dict(data))
            elif isinstance(item, (list, tuple)) and len(item) >= 3:
                vec_objs.append(Vector3D(float(item[0]), float(item[1]), float(item[2])))
            else:
                raise ValueError("Each vector must be a 3-element list or Vector3D dict.")
        return vec_objs

    if location is not None:
        loc_data = dict(location)
        loc_data.setdefault("type", "Location")
        loc_obj = Location.from_dict(loc_data)
    elif weather_target is not None:
        epw_file = resolve_garden_weather_epw(
            garden_root=garden_root_path, manifest=manifest, weather_target=weather_target
        )
        loc_obj = EPW(str(epw_file)).location
    elif epw_path is not None:
        raw = Path(epw_path).expanduser()
        cand = raw.resolve() if raw.is_absolute() else (garden_root_path / raw).resolve()
        cand.relative_to(garden_root_path)
        loc_obj = EPW(str(cand)).location
    else:
        raise ValueError("Provide vectors or location/weather_target/epw_path.")

    sp = Sunpath.from_location(loc_obj, north_angle=north_angle)
    resolved_hoys = list(hoys or [])
    if not resolved_hoys and analysis_period is not None:
        ap = analysis_period_from_input(analysis_period)
        if ap is not None:
            resolved_hoys = list(ap.hoys)
    if not resolved_hoys:
        resolved_hoys = [12.0 + 24.0 * d for d in range(0, 365, 30)]

    day_vecs = []
    for hoy in resolved_hoys:
        sun = sp.calculate_sun_from_hoy(float(hoy), is_solar_time=solar_time)
        if sun.is_during_day:
            day_vecs.append(sun.sun_vector)
    if not day_vecs:
        raise ValueError("No daytime sun vectors found for the specified HOYs/analysis_period.")
    return day_vecs


def _resolve_sky_matrix(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    sky_matrix_target: dict[str, Any] | None,
    weather_target: dict[str, Any] | None,
    epw_path: str | None,
    location: dict[str, Any] | None,
    hoys: list[float] | None,
    analysis_period: dict[str, Any] | str | None,
    north_angle: float,
    high_density: bool,
    ground_reflectance: float,
    benefit: bool,
    balance_temperature: float,
    balance_offset: float,
) -> SkyMatrix:
    if sky_matrix_target is not None:
        sm, _, _ = _sky_matrix_from_target(
            garden_root=garden_root_path,
            manifest=manifest,
            sky_matrix_target=sky_matrix_target,
        )
        return sm

    resolved_hoys = list(hoys or [])
    if not resolved_hoys and analysis_period is not None:
        ap = analysis_period_from_input(analysis_period)
        if ap is not None:
            resolved_hoys = list(ap.hoys)

    if weather_target is not None or epw_path is not None:
        if weather_target is not None:
            epw_file = resolve_garden_weather_epw(
                garden_root=garden_root_path, manifest=manifest, weather_target=weather_target
            )
        else:
            raw = Path(str(epw_path)).expanduser()
            epw_file = raw.resolve() if raw.is_absolute() else (garden_root_path / raw).resolve()
            epw_file.relative_to(garden_root_path)
        if benefit:
            return SkyMatrix.from_epw_benefit(
                str(epw_file),
                balance_temperature=balance_temperature,
                balance_offset=balance_offset,
                hoys=resolved_hoys or None,
                north=north_angle,
                high_density=high_density,
                ground_reflectance=ground_reflectance,
            )
        return SkyMatrix.from_epw(
            str(epw_file),
            hoys=resolved_hoys or None,
            north=north_angle,
            high_density=high_density,
            ground_reflectance=ground_reflectance,
        )
    if location is not None:
        loc_data = dict(location)
        loc_data.setdefault("type", "Location")
        loc_obj = Location.from_dict(loc_data)
        return SkyMatrix.from_ashrae_clear_sky(
            loc_obj,
            hoys=resolved_hoys or None,
            north=north_angle,
            high_density=high_density,
            ground_reflectance=ground_reflectance,
        )
    raise ValueError("Provide sky_matrix_target, weather_target, epw_path, or location.")


def _persist_study_vis_set(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    vis_set: VisualizationSet,
    name: str,
    source: dict[str, Any],
    return_visualization_set: bool,
    extra_summary: dict[str, Any],
    message: str,
) -> dict[str, Any]:
    safe_name = slugify_name(name)
    vis_set.identifier = safe_name
    vis_set.display_name = name
    vis_dict = vis_set.to_dict()
    saved = save_visualization_set(
        garden_root=str(garden_root_path),
        visualization_set=vis_dict,
        name=safe_name,
        source=source,
    )
    summary_view = {
        "garden_target": manifest.target(),
        "visualization_set_target": saved["visualization_set_target"],
        "geometry_count": len(vis_dict.get("geometry", [])),
        **extra_summary,
    }
    res: dict[str, Any] = {
        "target": saved["target"],
        "visualization_set_target": saved["visualization_set_target"],
        "artifact": saved["artifact"],
        "persistence_receipt": saved["persistence_receipt"],
        "summary_view": summary_view,
        "report": make_report(status="ok", message=message),
    }
    if return_visualization_set:
        res["visualization_set"] = vis_dict
    return res


_VIEW_TYPE_MAP: dict[str, str] = {
    "horizontalradial": "HorizontalRadial",
    "horizontal_radial": "HorizontalRadial",
    "0": "HorizontalRadial",
    "horizontal30degreeoffset": "Horizontal30DegreeOffset",
    "horizontal_30_degree_offset": "Horizontal30DegreeOffset",
    "1": "Horizontal30DegreeOffset",
    "spherical": "Spherical",
    "2": "Spherical",
    "skyexposure": "SkyExposure",
    "sky_exposure": "SkyExposure",
    "3": "SkyExposure",
    "skyview": "SkyView",
    "sky_view": "SkyView",
    "4": "SkyView",
}


def _coerce_point3d(raw: dict[str, Any] | list[float] | tuple[float, ...], field_name: str = "point") -> Point3D:
    if isinstance(raw, dict):
        return Point3D(float(raw.get("x", 0.0)), float(raw.get("y", 0.0)), float(raw.get("z", 0.0)))
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        return Point3D(float(raw[0]), float(raw[1]), float(raw[2]))
    raise ValueError(f"{field_name} must be a 3-element list or Point3D dict.")


def _coerce_vector3d(raw: dict[str, Any] | list[float] | tuple[float, ...], field_name: str = "vector") -> Vector3D:
    if isinstance(raw, dict):
        return Vector3D(float(raw.get("x", 0.0)), float(raw.get("y", 0.0)), float(raw.get("z", 0.0)))
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        return Vector3D(float(raw[0]), float(raw[1]), float(raw[2]))
    raise ValueError(f"{field_name} must be a 3-element list or Vector3D dict.")


def _mesh_from_geometry_list(items: list[dict[str, Any]], grid_size: float | None) -> Mesh3D:
    meshes: list[Mesh3D] = []
    for raw in items:
        geo = _coerce_context_item(raw)
        if isinstance(geo, Mesh3D):
            meshes.append(geo)
        else:
            meshes.append(
                geo.mesh_grid(grid_size)
                if (grid_size is not None and grid_size > 0)
                else Mesh3D.from_face_vertices([geo.vertices])
            )
    if not meshes:
        raise ValueError("Geometry list must contain at least one Face3D or Mesh3D.")
    return _join_meshes(meshes)


def _normalize_view_type(view_type: str | int) -> str:
    key = str(view_type).strip().lower().replace(" ", "")
    canon = _VIEW_TYPE_MAP.get(key)
    if canon is None:
        raise ValueError(
            f"Unsupported view_type {view_type!r}. Choose from: HorizontalRadial, "
            "Horizontal30DegreeOffset, Spherical, SkyExposure, SkyView."
        )
    return canon


def _resolve_location_obj(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    location: dict[str, Any] | None,
    weather_target: dict[str, Any] | None,
    epw_path: str | None,
) -> tuple[Location, EPW | None]:
    if weather_target is not None:
        epw_file = resolve_garden_weather_epw(
            garden_root=garden_root_path, manifest=manifest, weather_target=weather_target
        )
        epw_obj = EPW(str(epw_file))
    elif epw_path is not None:
        raw = Path(epw_path).expanduser()
        cand = raw.resolve() if raw.is_absolute() else (garden_root_path / raw).resolve()
        cand.relative_to(garden_root_path)
        epw_obj = EPW(str(cand))
    else:
        epw_obj = None

    if location is not None:
        loc_data = dict(location)
        loc_data.setdefault("type", "Location")
        return Location.from_dict(loc_data), epw_obj
    if epw_obj is not None:
        return epw_obj.location, epw_obj
    raise ValueError("Provide location, weather_target, or epw_path.")


def _resolve_shade_and_study_points(
    *,
    garden_root_path: Path,
    shade_geometry: list[dict[str, Any]] | None,
    study_region: list[dict[str, Any]] | None,
    study_points: list[list[float] | dict[str, Any]] | None,
    study_directions: list[list[float] | dict[str, Any]] | None,
    study_mesh: dict[str, Any] | None,
    study_face: dict[str, Any] | None,
    context_geometry: list[dict[str, Any]] | None,
    model_target: dict[str, Any] | None,
    study_face_targets: list[dict[str, Any]] | None,
    study_room_targets: list[dict[str, Any]] | None,
    face_type_filter: str | None,
    grid_size: float | None,
    center_point: list[float] | dict[str, Any] | None,
    region_grid_divisor: float = 1.0,
) -> tuple[Mesh3D, list[Point3D], list[Vector3D] | None, list[Face3D | Mesh3D], dict[str, Any] | None]:
    res_mesh, ctx, res_model = _resolve_study_geometry(
        garden_root_path=garden_root_path,
        study_mesh=study_mesh,
        study_face=study_face,
        context_geometry=context_geometry,
        model_target=model_target,
        study_face_targets=study_face_targets,
        study_room_targets=study_room_targets,
        face_type_filter=face_type_filter,
        grid_size=grid_size,
        require_study_mesh=False,
    )

    if shade_geometry:
        shade_mesh = _mesh_from_geometry_list(shade_geometry, grid_size)
    elif res_mesh is not None and (study_mesh is not None or study_face is not None):
        shade_mesh = res_mesh
    elif model_target is not None:
        _, resolved_target = resolve_model_target(garden_root_path, model_target)
        model = load_honeybee_model(garden_root_path, resolved_target)
        shade_faces = (
            [sh.geometry for sh in model.shades]
            + [sh.geometry for r in model.rooms for sh in r.shades]
            + [sh.geometry for r in model.rooms for f in r.faces for sh in f.shades]
            + [sh.geometry for f in model.orphaned_faces for sh in f.shades]
        )
        if shade_faces:
            shade_meshes = [
                f.mesh_grid(grid_size)
                if (grid_size is not None and grid_size > 0)
                else Mesh3D.from_face_vertices([f.vertices])
                for f in shade_faces
            ]
            shade_mesh = _join_meshes(shade_meshes)
        elif res_mesh is not None:
            shade_mesh = res_mesh
        else:
            raise ValueError("Provide shade_geometry or a model_target with shade geometry.")
    else:
        raise ValueError("Provide shade_geometry, study_mesh, study_face, or model_target.")

    resolved_pts: list[Point3D] = []
    if study_points:
        resolved_pts = [_coerce_point3d(p, "study_points") for p in study_points]
    elif study_region:
        reg_grid = (grid_size / region_grid_divisor) if (grid_size is not None and grid_size > 0) else None
        reg_mesh = _mesh_from_geometry_list(study_region, reg_grid)
        resolved_pts = list(reg_mesh.face_centroids)
    elif res_mesh is not None and (study_mesh is not None or study_face is not None or study_face_targets or study_room_targets or model_target is not None) and shade_geometry:
        resolved_pts = list(res_mesh.face_centroids)
    elif center_point is not None:
        resolved_pts = [_coerce_point3d(center_point, "center_point")]
    else:
        raise ValueError(
            "Provide study_points, study_region, center_point, or model/study geometry for shade benefit."
        )

    resolved_dirs: list[Vector3D] | None = None
    if study_directions is not None:
        resolved_dirs = [_coerce_vector3d(v, "study_directions") for v in study_directions]
        if len(resolved_dirs) != len(resolved_pts):
            raise ValueError(
                f"study_directions length ({len(resolved_dirs)}) must match study_points ({len(resolved_pts)})."
            )

    return shade_mesh, resolved_pts, resolved_dirs, ctx, res_model


def _compute_view_rose_data(
    *,
    view_type: str,
    resolution: int,
    center_point: Point3D,
    radius: float,
    ctx_geometries: list[Face3D | Mesh3D],
    legend_parameters: LegendParameters | None,
    draw_view_rays: bool,
) -> tuple[VisualizationSet, dict[str, Any], list[float]]:
    vs = ViewSphere()
    rose_vt = "SkyExposure" if view_type == "SkyView" else view_type
    az_count = 72 * int(resolution)
    alt_count = 6 * int(resolution) if rose_vt == "Horizontal30DegreeOffset" else 18 * int(resolution)

    if rose_vt == "HorizontalRadial":
        _, view_vecs = vs.horizontal_circle_view_mesh(
            center_point=center_point, radius=float(radius), azimuth_count=az_count
        )
    elif rose_vt == "Horizontal30DegreeOffset":
        _, view_vecs = vs.horizontal_radial_view_mesh(
            center_point=center_point, radius=float(radius), azimuth_count=az_count, altitude_count=alt_count
        )
    elif rose_vt == "Spherical":
        _, view_vecs = vs.sphere_view_mesh(
            center_point=center_point, radius=float(radius), azimuth_count=az_count, altitude_count=alt_count
        )
    else:
        _, view_vecs = vs.dome_view_mesh(
            center_point=center_point, radius=float(radius), azimuth_count=az_count, altitude_count=alt_count
        )

    if ctx_geometries:
        ctx_tris = triangulate_geometry(ctx_geometries)
        distances = intersect_mesh_rays_distance(
            ctx_tris, center_point, list(view_vecs), max_dist=float(radius)
        )
    else:
        distances = [float(radius)] * len(view_vecs)

    vis_set = view_sphere_to_vis_set(
        vs,
        view_type=rose_vt,
        resolution=int(resolution),
        center_point=center_point,
        context_intersect_dist=distances,
        dist_units="m",
        radius=float(radius),
        legend_parameters=legend_parameters,
        draw_view_rays=draw_view_rays,
    )
    blocked_count = sum(1 for d in distances if d < float(radius) - 1e-6)
    ray_count = len(distances)
    unobstructed_pct = ((ray_count - blocked_count) / ray_count * 100.0) if ray_count else 0.0
    openness_pct = (mean(distances) / float(radius) * 100.0) if (distances and radius > 0) else 0.0
    summary = {
        "view_type": rose_vt,
        "resolution": int(resolution),
        "center_point": [center_point.x, center_point.y, center_point.z],
        "radius": float(radius),
        "ray_count": ray_count,
        "blocked_ray_count": blocked_count,
        "unobstructed_percent": unobstructed_pct,
        "openness_percent": openness_pct,
        "min_distance": min(distances) if distances else None,
        "max_distance": max(distances) if distances else None,
        "mean_distance": mean(distances) if distances else None,
    }
    return vis_set, summary, distances


def _append_context_geometry(vis_set: VisualizationSet, ctx: list[Face3D | Mesh3D]) -> None:
    if not ctx:
        return
    con_color = Color(125, 125, 125, 125)
    vis_set.add_geometry(
        ContextGeometry(
            "Context_Geometry",
            [
                DisplayMesh3D(g, con_color) if isinstance(g, Mesh3D) else DisplayFace3D(g, con_color)
                for g in ctx
            ],
        )
    )


def _geometry_signature(item: Face3D | Mesh3D) -> tuple[Any, ...]:
    """Build a canonical immutable signature for a Face3D or Mesh3D obstruction."""
    if isinstance(item, Mesh3D):
        verts = tuple((round(v.x, 9), round(v.y, 9), round(v.z, 9)) for v in item.vertices)
        faces = tuple(tuple(int(i) for i in f) for f in item.faces)
        return ("Mesh3D", verts, faces)
    verts = tuple((round(v.x, 9), round(v.y, 9), round(v.z, 9)) for v in item.vertices)
    holes = (
        tuple(
            tuple((round(v.x, 9), round(v.y, 9), round(v.z, 9)) for v in hole)
            for hole in (item.holes or ())
        )
        if getattr(item, "has_holes", False)
        else ()
    )
    return ("Face3D", verts, holes)


def _radiation_intersection_signature(
    *,
    mesh: Mesh3D,
    context_geometry: list[Face3D | Mesh3D],
    offset_distance: float,
    by_vertex: bool,
    use_radiance_mesh: bool,
    sky_matrix: SkyMatrix,
) -> tuple[Any, ...]:
    """Return a strict cache key for in-batch RadiationStudy intersection matrix reuse.

    Any change to target points, target normals, context geometry, offset,
    vertex/face mode, radiance mesh flag, sky north rotation, or sky patch
    density yields a distinct key and forces an immediate intersection rebuild.
    """
    raw_pts = mesh.vertices if by_vertex else mesh.face_centroids
    raw_norms = mesh.vertex_normals if by_vertex else mesh.face_normals
    pts_sig = tuple((round(p.x, 9), round(p.y, 9), round(p.z, 9)) for p in raw_pts)
    norms_sig = tuple((round(n.x, 9), round(n.y, 9), round(n.z, 9)) for n in raw_norms)
    ctx_sig = tuple(_geometry_signature(g) for g in context_geometry)
    return (
        pts_sig,
        norms_sig,
        ctx_sig,
        round(float(offset_distance), 9),
        bool(by_vertex),
        bool(use_radiance_mesh),
        round(float(sky_matrix.north) % 360.0, 9),
        bool(sky_matrix.high_density),
    )


# ---------------------------------------------------------------------------
# Stage 1–3 Typed Bundles & Focused Study Pipeline Helpers
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _OutputOptions:
    legend_parameters: LegendParameters | None
    include_title: bool
    include_context: bool
    include_values: bool
    name: str | None
    return_visualization_set: bool


@dataclass(frozen=True)
class _DirectSunInputs:
    mesh: Mesh3D
    context: list[Face3D | Mesh3D]
    model_target: dict[str, Any] | None
    sun_vectors: list[Vector3D]
    timestep: int
    offset_distance: float
    by_vertex: bool
    use_radiance_mesh: bool


@dataclass(frozen=True)
class _DirectSunResult:
    values: list[float]
    vis_set: VisualizationSet


@dataclass(frozen=True)
class _RadiationInputs:
    mesh: Mesh3D
    context: list[Face3D | Mesh3D]
    model_target: dict[str, Any] | None
    sky_matrix: SkyMatrix
    offset_distance: float
    by_vertex: bool
    use_radiance_mesh: bool
    plot_irradiance: bool


@dataclass(frozen=True)
class _RadiationResult:
    radiation_values: list[float]
    irradiance_values: list[float]
    total_radiation_kwh: float
    is_benefit: bool
    vis_set: VisualizationSet


@dataclass(frozen=True)
class _RadiationBatchCaseInputs:
    label: str
    mesh: Mesh3D
    context: list[Face3D | Mesh3D]
    model_target: dict[str, Any] | None
    sky_matrix: SkyMatrix
    offset_distance: float
    by_vertex: bool
    use_radiance_mesh: bool
    plot_irradiance: bool


@dataclass(frozen=True)
class _RadiationBatchCaseResult:
    label: str
    radiation_values: list[float]
    irradiance_values: list[float]
    total_radiation_kwh: float
    is_benefit: bool
    north: float
    high_density: bool
    reused_intersection_matrix: bool
    vis_set: VisualizationSet | None


@dataclass(frozen=True)
class _SolarEnvelopeInputs:
    mesh: Mesh3D
    obstacle_faces: list[Face3D]
    model_target: dict[str, Any] | None
    sun_vectors: list[Vector3D]
    height_limit: float
    solar_rights: bool


@dataclass(frozen=True)
class _SkyIntersectionInputs:
    mesh: Mesh3D
    context: list[Face3D | Mesh3D]
    model_target: dict[str, Any] | None
    sky_matrix: SkyMatrix
    offset_distance: float
    by_vertex: bool
    numericalize: bool
    use_radiance_mesh: bool


@dataclass(frozen=True)
class _ShadeBenefitInputs:
    shade_mesh: Mesh3D
    study_points: list[Point3D]
    study_directions: list[Vector3D] | None
    context: list[Face3D | Mesh3D]
    model_target: dict[str, Any] | None
    sun_vectors: list[Vector3D]
    timestep: int


@dataclass(frozen=True)
class _ThermalShadeBenefitInputs:
    shade_mesh: Mesh3D
    study_points: list[Point3D]
    study_directions: list[Vector3D] | None
    context: list[Face3D | Mesh3D]
    model_target: dict[str, Any] | None
    relevant_vectors: list[Vector3D]
    relevant_temps: list[float]
    t_step_per_day: float
    up_threshold: float
    low_threshold: float


@dataclass(frozen=True)
class _SurfaceRayTracingInputs:
    source_mesh: Mesh3D
    context: list[Face3D | Mesh3D]
    receiver_geometries: list[Face3D | Mesh3D]
    model_target: dict[str, Any] | None
    sun_vectors: list[Vector3D]
    bounce_count: int
    first_length: float
    last_length: float
    context_block: bool


@dataclass(frozen=True)
class _ViewPercentInputs:
    mesh: Mesh3D
    context: list[Face3D | Mesh3D]
    model_target: dict[str, Any] | None
    view_type: str
    resolution: int
    offset_distance: float
    geo_block: bool
    include_view_rose: bool
    center_point: list[float] | dict[str, Any] | None
    radius: float
    draw_view_rays: bool


# --- Direct Sun Study (Stage 1 -> Stage 2 -> Stage 3) ---

def _compute_direct_sun(
    inputs: _DirectSunInputs,
    output: _OutputOptions,
) -> _DirectSunResult:
    with _radiance_cwd_guard() as sim_dir:
        study = DirectSunStudy(
            inputs.sun_vectors,
            inputs.mesh,
            inputs.context,
            timestep=inputs.timestep,
            offset_distance=inputs.offset_distance,
            by_vertex=inputs.by_vertex,
            sim_folder=str(sim_dir),
            use_radiance_mesh=inputs.use_radiance_mesh,
        )
        vals = [float(v) for v in study.direct_sun_hours]
        vis_set = direct_sun_study_to_vis_set(
            study,
            legend_parameters=output.legend_parameters,
            include_title=output.include_title,
            include_context=output.include_context,
        )
    return _DirectSunResult(values=vals, vis_set=vis_set)


def _run_direct_sun_study(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    inputs: _DirectSunInputs,
    output: _OutputOptions,
) -> dict[str, Any]:
    computed = _compute_direct_sun(inputs, output)
    vals = computed.values
    extra: dict[str, Any] = {
        "study_type": "direct_sun",
        "value_count": len(vals),
        "sun_vector_count": len(inputs.sun_vectors),
        "min": min(vals) if vals else None,
        "max": max(vals) if vals else None,
        "mean": mean(vals) if vals else None,
    }
    if output.include_values:
        extra["values"] = vals
    return _persist_study_vis_set(
        garden_root_path=garden_root_path,
        manifest=manifest,
        vis_set=computed.vis_set,
        name=output.name or "direct_sun_study",
        source={
            "producer": "LB_Run_Solar_Geometry_Study",
            "study_type": "direct_sun",
            "model_target": inputs.model_target,
        },
        return_visualization_set=output.return_visualization_set,
        extra_summary=extra,
        message="DirectSunStudy completed and VisualizationSet persisted.",
    )


# --- Radiation Study (Stage 1 -> Stage 2 -> Stage 3) ---

def _compute_radiation(
    inputs: _RadiationInputs,
    output: _OutputOptions,
) -> _RadiationResult:
    with _radiance_cwd_guard() as sim_dir:
        if inputs.sky_matrix._metadata is None:
            inputs.sky_matrix.folder = str(sim_dir)
        study = RadiationStudy(
            inputs.sky_matrix,
            inputs.mesh,
            inputs.context,
            offset_distance=inputs.offset_distance,
            by_vertex=inputs.by_vertex,
            sim_folder=str(sim_dir),
            use_radiance_mesh=inputs.use_radiance_mesh,
        )
        rad_vals = [float(v) for v in study.radiation_values]
        irr_vals = [float(v) for v in study.irradiance_values]
        tot_rad = float(study.total_radiation())
        is_ben = bool(study.is_benefit)
        vis_set = radiation_study_to_vis_set(
            study,
            legend_parameters=output.legend_parameters,
            plot_irradiance=inputs.plot_irradiance,
            include_title=output.include_title,
            include_context=output.include_context,
        )
    return _RadiationResult(
        radiation_values=rad_vals,
        irradiance_values=irr_vals,
        total_radiation_kwh=tot_rad,
        is_benefit=is_ben,
        vis_set=vis_set,
    )


def _run_radiation_study(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    inputs: _RadiationInputs,
    output: _OutputOptions,
) -> dict[str, Any]:
    computed = _compute_radiation(inputs, output)
    active_vals = computed.irradiance_values if inputs.plot_irradiance else computed.radiation_values
    extra: dict[str, Any] = {
        "study_type": "radiation",
        "benefit": computed.is_benefit,
        "is_benefit": computed.is_benefit,
        "plot_irradiance": inputs.plot_irradiance,
        "unit": "W/m2" if inputs.plot_irradiance else "kWh/m2",
        "value_count": len(active_vals),
        "total_radiation_kwh": computed.total_radiation_kwh,
        "min": min(active_vals) if active_vals else None,
        "max": max(active_vals) if active_vals else None,
        "mean": mean(active_vals) if active_vals else None,
    }
    if output.include_values:
        extra["radiation_values"] = computed.radiation_values
        extra["irradiance_values"] = computed.irradiance_values
    return _persist_study_vis_set(
        garden_root_path=garden_root_path,
        manifest=manifest,
        vis_set=computed.vis_set,
        name=output.name or "radiation_study",
        source={
            "producer": "LB_Run_Solar_Geometry_Study",
            "study_type": "radiation",
            "is_benefit": computed.is_benefit,
            "model_target": inputs.model_target,
        },
        return_visualization_set=output.return_visualization_set,
        extra_summary=extra,
        message="RadiationStudy completed and VisualizationSet persisted.",
    )


# --- Fast Batch Radiation Recalculation (LB087) ---

def _compute_radiation_batch(
    cases: list[_RadiationBatchCaseInputs],
    output: _OutputOptions,
    *,
    build_vis_sets: bool = True,
) -> tuple[list[_RadiationBatchCaseResult], int, int]:
    """Evaluate a batch of skies reusing RadiationStudy.intersection_matrix only when safe.

    Reuse occurs strictly within this batch call when study points, normals,
    context geometry, offset_distance, by_vertex, use_radiance_mesh, sky north,
    and sky density are identical; any change triggers an immediate rebuild.
    """
    results: list[_RadiationBatchCaseResult] = []
    rebuilds = 0
    reuses = 0
    active_study: RadiationStudy | None = None
    active_signature: tuple[Any, ...] | None = None

    with _radiance_cwd_guard() as sim_dir:
        for idx, case in enumerate(cases):
            sky_mtx = case.sky_matrix
            if sky_mtx._metadata is None:
                sky_dir = sim_dir / f"sky_{idx}"
                sky_dir.mkdir(parents=True, exist_ok=True)
                sky_mtx.folder = str(sky_dir)

            signature = _radiation_intersection_signature(
                mesh=case.mesh,
                context_geometry=case.context,
                offset_distance=case.offset_distance,
                by_vertex=case.by_vertex,
                use_radiance_mesh=case.use_radiance_mesh,
                sky_matrix=sky_mtx,
            )

            if active_study is not None and signature == active_signature:
                active_study.sky_matrix = sky_mtx
                reused = True
                reuses += 1
            else:
                study_dir = sim_dir / f"study_{idx}"
                study_dir.mkdir(parents=True, exist_ok=True)
                active_study = RadiationStudy(
                    sky_mtx,
                    case.mesh,
                    case.context,
                    offset_distance=case.offset_distance,
                    by_vertex=case.by_vertex,
                    sim_folder=str(study_dir),
                    use_radiance_mesh=case.use_radiance_mesh,
                )
                active_signature = signature
                reused = False
                rebuilds += 1

            rad_vals = [float(v) for v in active_study.radiation_values]
            irr_vals = [float(v) for v in active_study.irradiance_values]
            tot_rad = float(active_study.total_radiation())
            is_ben = bool(active_study.is_benefit)
            vis_set = (
                radiation_study_to_vis_set(
                    active_study,
                    legend_parameters=output.legend_parameters,
                    plot_irradiance=case.plot_irradiance,
                    include_title=output.include_title,
                    include_context=output.include_context,
                )
                if build_vis_sets
                else None
            )
            results.append(
                _RadiationBatchCaseResult(
                    label=case.label,
                    radiation_values=rad_vals,
                    irradiance_values=irr_vals,
                    total_radiation_kwh=tot_rad,
                    is_benefit=is_ben,
                    north=float(sky_mtx.north),
                    high_density=bool(sky_mtx.high_density),
                    reused_intersection_matrix=reused,
                    vis_set=vis_set,
                )
            )
    return results, rebuilds, reuses


def run_radiation_study_batch(
    *,
    garden_root: str,
    sky_specs: list[dict[str, Any]],
    study_mesh: dict[str, Any] | None = None,
    study_face: dict[str, Any] | None = None,
    context_geometry: list[dict[str, Any]] | None = None,
    model_target: dict[str, Any] | None = None,
    study_face_targets: list[dict[str, Any]] | None = None,
    study_room_targets: list[dict[str, Any]] | None = None,
    face_type_filter: str | None = None,
    grid_size: float | None = None,
    weather_target: dict[str, Any] | None = None,
    epw_path: str | None = None,
    location: dict[str, Any] | None = None,
    north_angle: float = 0.0,
    high_density: bool = False,
    ground_reflectance: float = 0.2,
    benefit: bool = False,
    balance_temperature: float = 15.0,
    balance_offset: float = 2.0,
    plot_irradiance: bool = False,
    offset_distance: float = 0.0,
    by_vertex: bool = False,
    use_radiance_mesh: bool = False,
    legend_parameter: dict[str, Any] | None = None,
    include_title: bool = True,
    include_context: bool = True,
    include_values: bool = False,
    persist_visualization_sets: bool = True,
    name: str | None = None,
    return_visualization_set: bool = False,
) -> dict[str, Any]:
    """Run a batch of RadiationStudy skies, safely reusing the intersection matrix within the batch."""
    if not sky_specs:
        raise ValueError("sky_specs must contain at least one sky specification.")

    garden_root_path = Path(garden_root).expanduser().resolve()
    manifest = GardenManifest.read(garden_root_path)
    l_par = coerce_legend_parameter(legend_parameter)
    output = _OutputOptions(
        legend_parameters=l_par,
        include_title=include_title,
        include_context=include_context,
        include_values=include_values,
        name=name,
        return_visualization_set=return_visualization_set,
    )

    has_default_geo = any(
        x is not None
        for x in (study_mesh, study_face, model_target, study_face_targets, study_room_targets)
    )
    default_mesh: Mesh3D | None = None
    default_ctx: list[Face3D | Mesh3D] = []
    default_model_target: dict[str, Any] | None = None
    if has_default_geo:
        default_mesh, default_ctx, default_model_target = _resolve_study_geometry(
            garden_root_path=garden_root_path,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
            require_study_mesh=True,
        )

    case_inputs: list[_RadiationBatchCaseInputs] = []
    for idx, raw_spec in enumerate(sky_specs, start=1):
        if not isinstance(raw_spec, dict):
            raise ValueError(f"sky_specs[{idx - 1}] must be a dictionary.")
        spec = dict(raw_spec)
        label = str(spec.get("name") or spec.get("label") or f"sky_{idx}")

        has_geo_override = any(
            spec.get(k) is not None
            for k in (
                "study_mesh",
                "study_face",
                "context_geometry",
                "model_target",
                "study_face_targets",
                "study_room_targets",
                "face_type_filter",
                "grid_size",
            )
        )
        if has_geo_override or default_mesh is None:
            case_mesh, case_ctx, case_model_target = _resolve_study_geometry(
                garden_root_path=garden_root_path,
                study_mesh=spec.get("study_mesh", study_mesh),
                study_face=spec.get("study_face", study_face),
                context_geometry=(
                    spec["context_geometry"]
                    if "context_geometry" in spec
                    else context_geometry
                ),
                model_target=spec.get("model_target", model_target),
                study_face_targets=spec.get("study_face_targets", study_face_targets),
                study_room_targets=spec.get("study_room_targets", study_room_targets),
                face_type_filter=spec.get("face_type_filter", face_type_filter),
                grid_size=spec.get("grid_size", grid_size),
                require_study_mesh=True,
            )
        else:
            case_mesh, case_ctx, case_model_target = default_mesh, default_ctx, default_model_target

        assert case_mesh is not None
        sky_mtx = _resolve_sky_matrix(
            garden_root_path=garden_root_path,
            manifest=manifest,
            sky_matrix_target=spec.get("sky_matrix_target"),
            weather_target=spec.get("weather_target", weather_target),
            epw_path=spec.get("epw_path", epw_path),
            location=spec.get("location", location),
            hoys=spec.get("hoys"),
            analysis_period=spec.get("analysis_period"),
            north_angle=float(spec.get("north_angle", north_angle)),
            high_density=bool(spec.get("high_density", high_density)),
            ground_reflectance=float(spec.get("ground_reflectance", ground_reflectance)),
            benefit=bool(spec.get("benefit", benefit)),
            balance_temperature=float(spec.get("balance_temperature", balance_temperature)),
            balance_offset=float(spec.get("balance_offset", balance_offset)),
        )
        case_inputs.append(
            _RadiationBatchCaseInputs(
                label=label,
                mesh=case_mesh,
                context=case_ctx,
                model_target=case_model_target,
                sky_matrix=sky_mtx,
                offset_distance=float(spec.get("offset_distance", offset_distance)),
                by_vertex=bool(spec.get("by_vertex", by_vertex)),
                use_radiance_mesh=bool(spec.get("use_radiance_mesh", use_radiance_mesh)),
                plot_irradiance=bool(spec.get("plot_irradiance", plot_irradiance)),
            )
        )

    computed_cases, rebuilds, reuses = _compute_radiation_batch(
        case_inputs,
        output,
        build_vis_sets=persist_visualization_sets or return_visualization_set,
    )

    base_name = name or "radiation_batch"
    case_summaries: list[dict[str, Any]] = []
    vis_targets: dict[str, dict[str, Any]] = {}
    artifacts: dict[str, dict[str, Any]] = {}
    receipts: dict[str, dict[str, Any]] = {}
    vis_sets_out: dict[str, dict[str, Any]] = {}
    used_slugs: set[str] = set()

    for idx, (cin, cres) in enumerate(zip(case_inputs, computed_cases), start=1):
        active_vals = cres.irradiance_values if cin.plot_irradiance else cres.radiation_values
        item_summary: dict[str, Any] = {
            "label": cres.label,
            "benefit": cres.is_benefit,
            "is_benefit": cres.is_benefit,
            "plot_irradiance": cin.plot_irradiance,
            "unit": "W/m2" if cin.plot_irradiance else "kWh/m2",
            "north": cres.north,
            "high_density": cres.high_density,
            "reused_intersection_matrix": cres.reused_intersection_matrix,
            "value_count": len(active_vals),
            "total_radiation_kwh": cres.total_radiation_kwh,
            "min": min(active_vals) if active_vals else None,
            "max": max(active_vals) if active_vals else None,
            "mean": mean(active_vals) if active_vals else None,
        }
        if include_values:
            item_summary["radiation_values"] = cres.radiation_values
            item_summary["irradiance_values"] = cres.irradiance_values

        if persist_visualization_sets and cres.vis_set is not None:
            case_slug = slugify_name(f"{base_name}_{cres.label}")
            if case_slug in used_slugs:
                case_slug = f"{case_slug}_{idx}"
            used_slugs.add(case_slug)
            saved_case = _persist_study_vis_set(
                garden_root_path=garden_root_path,
                manifest=manifest,
                vis_set=cres.vis_set,
                name=case_slug,
                source={
                    "producer": "LB_Run_Solar_Geometry_Study",
                    "study_type": "radiation_batch",
                    "case_label": cres.label,
                    "is_benefit": cres.is_benefit,
                    "reused_intersection_matrix": cres.reused_intersection_matrix,
                    "model_target": cin.model_target,
                },
                return_visualization_set=return_visualization_set,
                extra_summary=item_summary,
                message=f"RadiationStudy batch case '{cres.label}' persisted.",
            )
            item_summary["visualization_set_target"] = saved_case["visualization_set_target"]
            vis_targets[cres.label] = saved_case["visualization_set_target"]
            artifacts[cres.label] = saved_case["artifact"]
            receipts[cres.label] = saved_case["persistence_receipt"]
            if return_visualization_set and "visualization_set" in saved_case:
                vis_sets_out[cres.label] = saved_case["visualization_set"]

        case_summaries.append(item_summary)

    first_label = computed_cases[0].label
    result: dict[str, Any] = {
        "target": vis_targets.get(first_label),
        "targets": vis_targets,
        "visualization_set_target": vis_targets.get(first_label),
        "visualization_set_targets": vis_targets,
        "artifact": artifacts.get(first_label),
        "artifacts": artifacts,
        "persistence_receipt": receipts.get(first_label),
        "persistence_receipts": receipts,
        "summary_view": {
            "garden_target": manifest.target(),
            "study_type": "radiation_batch",
            "case_count": len(case_summaries),
            "intersection_rebuilds": rebuilds,
            "intersection_reuses": reuses,
            "cases": case_summaries,
        },
        "report": make_report(
            status="ok",
            message=(
                f"RadiationStudy batch completed ({len(case_summaries)} skies: "
                f"{rebuilds} intersection build(s), {reuses} reuse(s))."
            ),
        ),
    }
    if return_visualization_set:
        result["visualization_sets"] = vis_sets_out
        if first_label in vis_sets_out:
            result["visualization_set"] = vis_sets_out[first_label]
    return result


# --- Solar Envelope Study ---

def _run_solar_envelope_study(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    inputs: _SolarEnvelopeInputs,
    output: _OutputOptions,
) -> dict[str, Any]:
    envelope = SolarEnvelope(
        inputs.mesh,
        inputs.obstacle_faces,
        inputs.sun_vectors,
        height_limit=float(inputs.height_limit),
        solar_rights=bool(inputs.solar_rights),
    )
    env_mesh = envelope.envelope_mesh()
    face_heights = [float(c.z) for c in env_mesh.face_centroids]
    vis_set = VisualizationSet.from_single_analysis_geo(
        slugify_name(output.name or "solar_envelope"),
        [env_mesh],
        face_heights or [0.0] * len(env_mesh.faces),
        legend_parameters=output.legend_parameters,
    )
    if output.include_context and inputs.obstacle_faces:
        con_color = Color(125, 125, 125, 125)
        vis_set.add_geometry(
            ContextGeometry(
                "Obstacle_Faces",
                [DisplayFace3D(f, con_color) for f in inputs.obstacle_faces],
            )
        )
    extra: dict[str, Any] = {
        "study_type": "solar_envelope",
        "solar_rights": bool(inputs.solar_rights),
        "height_limit": float(inputs.height_limit),
        "sun_vector_count": len(inputs.sun_vectors),
        "vertex_count": len(env_mesh.vertices),
        "face_count": len(env_mesh.faces),
        "min_height": min(face_heights) if face_heights else None,
        "max_height": max(face_heights) if face_heights else None,
        "mean_height": mean(face_heights) if face_heights else None,
    }
    if output.include_values:
        extra["envelope_mesh"] = env_mesh.to_dict()
    return _persist_study_vis_set(
        garden_root_path=garden_root_path,
        manifest=manifest,
        vis_set=vis_set,
        name=output.name or "solar_envelope",
        source={
            "producer": "LB_Run_Solar_Geometry_Study",
            "study_type": "solar_envelope",
            "model_target": inputs.model_target,
        },
        return_visualization_set=output.return_visualization_set,
        extra_summary=extra,
        message="SolarEnvelope computed and VisualizationSet persisted.",
    )


# --- Sky Intersection Study ---

def _compute_sky_intersection(
    inputs: _SkyIntersectionInputs,
) -> tuple[list[float], int, int]:
    pts = inputs.mesh.vertices if inputs.by_vertex else inputs.mesh.face_centroids
    norms = inputs.mesh.vertex_normals if inputs.by_vertex else inputs.mesh.face_normals
    with _radiance_cwd_guard() as sim_dir:
        int_mtx = sky_intersection_matrix(
            inputs.sky_matrix,
            pts,
            norms,
            inputs.context,
            offset_distance=inputs.offset_distance,
            numericalize=inputs.numericalize,
            sim_folder=str(sim_dir),
            use_radiance_mesh=inputs.use_radiance_mesh,
        )
    n_sky = 577 if inputs.sky_matrix.high_density else 145
    sky_view_factors = [
        float(
            sum(1 if (float(v) > 0 if inputs.numericalize else bool(v)) else 0 for v in row[:n_sky])
            / n_sky
        )
        for row in int_mtx
    ]
    return sky_view_factors, len(pts), n_sky


def _run_sky_intersection_study(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    inputs: _SkyIntersectionInputs,
    output: _OutputOptions,
) -> dict[str, Any]:
    sky_view_factors, point_count, n_sky = _compute_sky_intersection(inputs)
    vis_set = VisualizationSet.from_single_analysis_geo(
        slugify_name(output.name or "sky_intersection"),
        [inputs.mesh],
        sky_view_factors,
        legend_parameters=output.legend_parameters,
        data_type=Fraction("Sky View Factor"),
        unit="fraction",
    )
    if output.include_context:
        _append_context_geometry(vis_set, inputs.context)
    extra: dict[str, Any] = {
        "study_type": "sky_intersection",
        "point_count": point_count,
        "patch_count": n_sky,
        "min_svf": min(sky_view_factors) if sky_view_factors else None,
        "max_svf": max(sky_view_factors) if sky_view_factors else None,
        "mean_svf": mean(sky_view_factors) if sky_view_factors else None,
    }
    if output.include_values:
        extra["sky_view_factors"] = sky_view_factors
    return _persist_study_vis_set(
        garden_root_path=garden_root_path,
        manifest=manifest,
        vis_set=vis_set,
        name=output.name or "sky_intersection",
        source={
            "producer": "LB_Run_Solar_Geometry_Study",
            "study_type": "sky_intersection",
            "model_target": inputs.model_target,
        },
        return_visualization_set=output.return_visualization_set,
        extra_summary=extra,
        message="Sky intersection study completed and VisualizationSet persisted.",
    )


# --- View Sphere Study ---

def _run_view_sphere_study(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    context: list[Face3D | Mesh3D],
    model_target: dict[str, Any] | None,
    view_type: str,
    resolution: int,
    center_point: list[float] | dict[str, Any] | None,
    radius: float,
    output: _OutputOptions,
) -> dict[str, Any]:
    vs = ViewSphere()
    if isinstance(center_point, dict):
        cpt = Point3D(
            float(center_point.get("x", 0)),
            float(center_point.get("y", 0)),
            float(center_point.get("z", 0)),
        )
    elif isinstance(center_point, (list, tuple)) and len(center_point) >= 3:
        cpt = Point3D(float(center_point[0]), float(center_point[1]), float(center_point[2]))
    else:
        cpt = Point3D(0, 0, 0)

    vis_set = view_sphere_to_vis_set(
        vs,
        view_type=view_type,
        resolution=resolution,
        center_point=cpt,
        radius=radius,
        legend_parameters=output.legend_parameters,
        draw_view_rays=True,
    )
    if output.include_context:
        _append_context_geometry(vis_set, context)
    vs_vals = [
        float(v)
        for geo in vis_set.geometry
        for ds in getattr(geo, "data_sets", [])
        for v in ds.values
    ]
    extra: dict[str, Any] = {
        "study_type": "view_sphere",
        "view_type": view_type,
        "resolution": resolution,
        "value_count": len(vs_vals),
        "view_average": mean(vs_vals) if vs_vals else None,
        "min": min(vs_vals) if vs_vals else None,
        "max": max(vs_vals) if vs_vals else None,
    }
    if output.include_values:
        extra["values"] = vs_vals
    return _persist_study_vis_set(
        garden_root_path=garden_root_path,
        manifest=manifest,
        vis_set=vis_set,
        name=output.name or "view_sphere_study",
        source={
            "producer": "LB_Run_Solar_Geometry_Study",
            "study_type": "view_sphere",
            "view_type": view_type,
            "model_target": model_target,
        },
        return_visualization_set=output.return_visualization_set,
        extra_summary=extra,
        message="ViewSphere VisualizationSet persisted.",
    )


# --- Shade Benefit Study ---

def _compute_shade_benefit(inputs: _ShadeBenefitInputs) -> list[float]:
    rev_vecs = [v.reverse() for v in inputs.sun_vectors]
    shade_tris = triangulate_geometry([inputs.shade_mesh])
    ctx_tris = triangulate_geometry(inputs.context) if inputs.context else None
    face_int = intersect_rays_with_mesh_faces(
        shade_tris,
        inputs.study_points,
        rev_vecs,
        context_tris=ctx_tris,
        normals=inputs.study_directions,
    )
    eff_timestep = max(1, int(inputs.timestep))
    pt_count = len(inputs.study_points)
    shade_help: list[float] = []
    for face_res, face_area in zip(face_int, inputs.shade_mesh.face_areas):
        if face_area > 0:
            shade_help.append(((len(face_res) / face_area) / eff_timestep) / pt_count)
        else:
            shade_help.append(0.0)
    return shade_help


def _run_shade_benefit_study(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    inputs: _ShadeBenefitInputs,
    output: _OutputOptions,
) -> dict[str, Any]:
    shade_help = _compute_shade_benefit(inputs)
    l_par_shd = output.legend_parameters.duplicate() if output.legend_parameters is not None else LegendParameters()
    if l_par_shd.are_colors_default:
        l_par_shd.colors = Colorset.shade_benefit()
    if l_par_shd.min is None:
        l_par_shd.min = 0.0
    if l_par_shd.max is None and (not shade_help or max(shade_help) <= 0.0):
        l_par_shd.max = 1.0
    if l_par_shd.is_title_default:
        l_par_shd.title = "hrs/m2"

    vis_data = VisualizationData(
        shade_help,
        l_par_shd,
        GenericType("Shade Helpfulness", "hrs/m2"),
        "hrs/m2",
    )
    mesh_geo = AnalysisGeometry("Shade_Benefit", [inputs.shade_mesh], [vis_data])
    mesh_geo.display_name = "Shade Benefit"
    mesh_geo.display_mode = "Surface"
    vis_set = VisualizationSet("ShadeBenefit", [mesh_geo])
    vis_set.display_name = "Shade Benefit"

    if output.include_title:
        min_pt, max_pt = bounding_box((inputs.shade_mesh,) + tuple(inputs.context))
        graphic = GraphicContainer(
            shade_help,
            min_pt,
            max_pt,
            l_par_shd,
            GenericType("Shade Helpfulness", "hrs/m2"),
            "hrs/m2",
        )
        title_obj = DisplayText3D(
            "Shade Benefit",
            graphic.lower_title_location,
            graphic.legend_parameters.text_height,
            None,
            graphic.legend_parameters.font,
            "Left",
            "Top",
        )
        vis_set.add_geometry(ContextGeometry("Title", [title_obj]))

    vis_set.add_geometry(
        ContextGeometry(
            "Study_Points",
            [DisplayPoint3D(pt, color=Color(30, 120, 220), radius=3) for pt in inputs.study_points],
        )
    )
    if output.include_context:
        _append_context_geometry(vis_set, inputs.context)

    total_helpful_hours = sum(
        val * area for val, area in zip(shade_help, inputs.shade_mesh.face_areas)
    )
    extra: dict[str, Any] = {
        "study_type": "shade_benefit",
        "unit": "hrs/m2",
        "shade_face_count": len(shade_help),
        "study_point_count": len(inputs.study_points),
        "sun_vector_count": len(inputs.sun_vectors),
        "min": min(shade_help) if shade_help else None,
        "max": max(shade_help) if shade_help else None,
        "mean": mean(shade_help) if shade_help else None,
        "total_helpful_hours": total_helpful_hours,
    }
    if output.include_values:
        extra["values"] = shade_help
    return _persist_study_vis_set(
        garden_root_path=garden_root_path,
        manifest=manifest,
        vis_set=vis_set,
        name=output.name or "shade_benefit",
        source={
            "producer": "LB_Run_Solar_Geometry_Study",
            "study_type": "shade_benefit",
            "model_target": inputs.model_target,
        },
        return_visualization_set=output.return_visualization_set,
        extra_summary=extra,
        message="Shade benefit study completed and VisualizationSet persisted.",
    )


# --- Thermal Shade Benefit Study ---

def _prepare_thermal_shade_inputs(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    up_threshold: float,
    low_threshold: float,
    location: dict[str, Any] | None,
    weather_target: dict[str, Any] | None,
    epw_path: str | None,
    temperature_target: dict[str, Any] | None,
    analysis_period: dict[str, Any] | str | None,
    hoys: list[float] | None,
    timestep: int,
    north_angle: float,
    shade_geometry: list[dict[str, Any]] | None,
    study_region: list[dict[str, Any]] | None,
    study_points: list[list[float] | dict[str, Any]] | None,
    study_directions: list[list[float] | dict[str, Any]] | None,
    study_mesh: dict[str, Any] | None,
    study_face: dict[str, Any] | None,
    context_geometry: list[dict[str, Any]] | None,
    model_target: dict[str, Any] | None,
    study_face_targets: list[dict[str, Any]] | None,
    study_room_targets: list[dict[str, Any]] | None,
    face_type_filter: str | None,
    grid_size: float | None,
    center_point: list[float] | dict[str, Any] | None,
) -> _ThermalShadeBenefitInputs:
    up_thresh = float(up_threshold)
    low_thresh = float(low_threshold)
    if up_thresh <= low_thresh:
        raise ValueError(
            f"up_threshold ({up_thresh}) must be greater than low_threshold ({low_thresh})."
        )
    loc_obj, epw_obj = _resolve_location_obj(
        garden_root_path=garden_root_path,
        manifest=manifest,
        location=location,
        weather_target=weather_target,
        epw_path=epw_path,
    )
    if temperature_target is not None:
        if temperature_target.get("target_type") == DATA_COLLECTION_TARGET_TYPE:
            temp_col = load_data_collection(
                garden_root=garden_root_path, data_collection_target=temperature_target
            )
        else:
            raise ValueError(
                f"temperature_target.target_type must be {DATA_COLLECTION_TARGET_TYPE!r}."
            )
    elif epw_obj is not None:
        temp_col = epw_obj.dry_bulb_temperature
    else:
        raise ValueError(
            "thermal_shade_benefit requires temperature_target or weather_target/epw_path."
        )

    if not isinstance(temp_col, HourlyDiscontinuousCollection):
        raise ValueError("temperature_target must be an hourly DataCollection.")
    if getattr(temp_col.header, "unit", "C") == "F":
        temp_col = temp_col.to_si()
    elif getattr(temp_col.header, "unit", "C") != "C":
        raise ValueError(f"temperature_target unit must be C; got {temp_col.header.unit!r}.")

    if analysis_period is not None:
        ap = analysis_period_from_input(analysis_period)
        if ap is not None:
            temp_col = temp_col.filter_by_analysis_period(ap)
    if hoys:
        temp_col = temp_col.filter_by_hoys([float(h) for h in hoys])

    eff_timestep = max(1, int(timestep))
    col_tstep = temp_col.header.analysis_period.timestep
    if eff_timestep != col_tstep:
        if eff_timestep < col_tstep:
            temp_col = temp_col.cull_to_timestep(eff_timestep)
        else:
            temp_col = temp_col.interpolate_to_timestep(eff_timestep)

    t_step_per_day = float(temp_col.header.analysis_period.timestep * 24)
    sp = Sunpath.from_location(loc_obj, north_angle=north_angle)
    relevant_vecs: list[Vector3D] = []
    relevant_temps: list[float] = []
    for dt, temp in zip(temp_col.datetimes, temp_col.values):
        t_val = float(temp)
        if t_val > up_thresh or t_val < low_thresh:
            sun = sp.calculate_sun_from_date_time(dt)
            if sun.is_during_day:
                relevant_vecs.append(sun.sun_vector_reversed)
                relevant_temps.append(t_val)

    shade_mesh, study_pts, study_dirs, ctx, res_model = _resolve_shade_and_study_points(
        garden_root_path=garden_root_path,
        shade_geometry=shade_geometry,
        study_region=study_region,
        study_points=study_points,
        study_directions=study_directions,
        study_mesh=study_mesh,
        study_face=study_face,
        context_geometry=context_geometry,
        model_target=model_target,
        study_face_targets=study_face_targets,
        study_room_targets=study_room_targets,
        face_type_filter=face_type_filter,
        grid_size=grid_size,
        center_point=center_point,
        region_grid_divisor=2.0,
    )
    return _ThermalShadeBenefitInputs(
        shade_mesh=shade_mesh,
        study_points=study_pts,
        study_directions=study_dirs,
        context=ctx,
        model_target=res_model,
        relevant_vectors=relevant_vecs,
        relevant_temps=relevant_temps,
        t_step_per_day=t_step_per_day,
        up_threshold=up_thresh,
        low_threshold=low_thresh,
    )


def _compute_thermal_shade_benefit(
    inputs: _ThermalShadeBenefitInputs,
) -> tuple[list[float], list[float], list[float]]:
    if inputs.relevant_vectors:
        shade_tris = triangulate_geometry([inputs.shade_mesh])
        ctx_tris = triangulate_geometry(inputs.context) if inputs.context else None
        face_int = intersect_rays_with_mesh_faces(
            shade_tris,
            inputs.study_points,
            inputs.relevant_vectors,
            context_tris=ctx_tris,
            normals=inputs.study_directions,
        )
    else:
        face_int = [[] for _ in inputs.shade_mesh.face_areas]

    pt_div = 1.0 / float(len(inputs.study_points))
    shade_help: list[float] = []
    shade_harm: list[float] = []
    shade_net: list[float] = []
    for face_res, face_area in zip(face_int, inputs.shade_mesh.face_areas):
        f_help = 0.0
        f_harm = 0.0
        for t_idx in face_res:
            t_val = inputs.relevant_temps[t_idx]
            if t_val > inputs.up_threshold:
                f_help += t_val - inputs.up_threshold
            elif t_val < inputs.low_threshold:
                f_harm += t_val - inputs.low_threshold
        if face_area > 0:
            shd_help = ((f_help / face_area) / inputs.t_step_per_day) * pt_div
            shd_harm = ((f_harm / face_area) / inputs.t_step_per_day) * pt_div
        else:
            shd_help = 0.0
            shd_harm = 0.0
        shade_help.append(shd_help)
        shade_harm.append(shd_harm)
        shade_net.append(shd_help + shd_harm)
    return shade_net, shade_help, shade_harm


def _run_thermal_shade_benefit_study(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    inputs: _ThermalShadeBenefitInputs,
    output: _OutputOptions,
) -> dict[str, Any]:
    shade_net, shade_help, shade_harm = _compute_thermal_shade_benefit(inputs)

    l_par_net = output.legend_parameters.duplicate() if output.legend_parameters is not None else LegendParameters()
    if l_par_net.are_colors_default:
        l_par_net.colors = list(reversed(Colorset.shade_benefit_harm()))
    bnd_val = max(max(shade_net, default=0.0), abs(min(shade_net, default=0.0)))
    if bnd_val <= 0.0:
        bnd_val = 1.0
    if l_par_net.min is None:
        l_par_net.min = -bnd_val
    if l_par_net.max is None:
        l_par_net.max = bnd_val
    if l_par_net.is_title_default:
        l_par_net.title = "degC-days/m2"

    l_par_help = LegendParameters(
        min=0.0,
        max=max(shade_help) if (shade_help and max(shade_help) > 0.0) else 1.0,
        colors=Colorset.shade_benefit(),
        title="degC-days/m2",
    )
    l_par_harm = LegendParameters(
        min=min(shade_harm) if (shade_harm and min(shade_harm) < 0.0) else -1.0,
        max=0.0,
        colors=Colorset.shade_harm(),
        title="degC-days/m2",
    )
    vis_net = VisualizationData(
        shade_net, l_par_net, GenericType("Thermal Shade Net Benefit", "degC-days/m2"), "degC-days/m2"
    )
    vis_help = VisualizationData(
        shade_help, l_par_help, GenericType("Thermal Shade Helpfulness", "degC-days/m2"), "degC-days/m2"
    )
    vis_harm = VisualizationData(
        shade_harm, l_par_harm, GenericType("Thermal Shade Harmfulness", "degC-days/m2"), "degC-days/m2"
    )
    mesh_geo = AnalysisGeometry(
        "Thermal_Shade_Benefit",
        [inputs.shade_mesh],
        [vis_net, vis_help, vis_harm],
        active_data=0,
    )
    mesh_geo.display_name = "Thermal Shade Benefit"
    mesh_geo.display_mode = "Surface"
    vis_set = VisualizationSet("ThermalShadeBenefit", [mesh_geo])
    vis_set.display_name = "Thermal Shade Benefit"

    if output.include_title:
        min_pt, max_pt = bounding_box((inputs.shade_mesh,) + tuple(inputs.context))
        graphic = GraphicContainer(
            shade_net,
            min_pt,
            max_pt,
            l_par_net,
            GenericType("Thermal Shade Net Benefit", "degC-days/m2"),
            "degC-days/m2",
        )
        title_obj = DisplayText3D(
            "Thermal Shade Benefit",
            graphic.lower_title_location,
            graphic.legend_parameters.text_height,
            None,
            graphic.legend_parameters.font,
            "Left",
            "Top",
        )
        vis_set.add_geometry(ContextGeometry("Title", [title_obj]))

    vis_set.add_geometry(
        ContextGeometry(
            "Study_Points",
            [DisplayPoint3D(pt, color=Color(30, 120, 220), radius=3) for pt in inputs.study_points],
        )
    )
    if output.include_context:
        _append_context_geometry(vis_set, inputs.context)

    total_net_dd = sum(v * a for v, a in zip(shade_net, inputs.shade_mesh.face_areas))
    total_help_dd = sum(v * a for v, a in zip(shade_help, inputs.shade_mesh.face_areas))
    total_harm_dd = sum(v * a for v, a in zip(shade_harm, inputs.shade_mesh.face_areas))
    extra: dict[str, Any] = {
        "study_type": "thermal_shade_benefit",
        "unit": "degC-days/m2",
        "up_threshold": inputs.up_threshold,
        "low_threshold": inputs.low_threshold,
        "shade_face_count": len(shade_net),
        "study_point_count": len(inputs.study_points),
        "relevant_sun_vector_count": len(inputs.relevant_vectors),
        "net_min": min(shade_net) if shade_net else None,
        "net_max": max(shade_net) if shade_net else None,
        "net_mean": mean(shade_net) if shade_net else None,
        "help_max": max(shade_help) if shade_help else None,
        "help_mean": mean(shade_help) if shade_help else None,
        "harm_min": min(shade_harm) if shade_harm else None,
        "harm_mean": mean(shade_harm) if shade_harm else None,
        "total_net_degree_days": total_net_dd,
        "total_help_degree_days": total_help_dd,
        "total_harm_degree_days": total_harm_dd,
    }
    if output.include_values:
        extra["shade_net"] = shade_net
        extra["shade_help"] = shade_help
        extra["shade_harm"] = shade_harm
    return _persist_study_vis_set(
        garden_root_path=garden_root_path,
        manifest=manifest,
        vis_set=vis_set,
        name=output.name or "thermal_shade_benefit",
        source={
            "producer": "LB_Run_Solar_Geometry_Study",
            "study_type": "thermal_shade_benefit",
            "model_target": inputs.model_target,
        },
        return_visualization_set=output.return_visualization_set,
        extra_summary=extra,
        message="Thermal shade benefit study completed and VisualizationSet persisted.",
    )


# --- Surface Ray Tracing Study ---

def _compute_surface_ray_tracing(
    inputs: _SurfaceRayTracingInputs,
) -> tuple[list[list[Point3D]], list[list[Point3D]], int]:
    all_geos: list[Face3D | Mesh3D] = [inputs.source_mesh] + list(inputs.context)
    all_tris = triangulate_geometry(all_geos)
    ctx_tris = triangulate_geometry(inputs.context) if inputs.context else None
    rec_tris = triangulate_geometry(inputs.receiver_geometries) if inputs.receiver_geometries else None

    src_centroids = list(inputs.source_mesh.face_centroids)
    src_normals = list(inputs.source_mesh.face_normals)
    cutoff_ang = math.pi / 2.0

    ray_paths: list[list[Point3D]] = []
    hit_point_groups: list[list[Point3D]] = []

    for sun_vec in inputs.sun_vectors:
        lb_vec = sun_vec.normalize()
        neg_lb_vec = -lb_vec
        for centroid, norm in zip(src_centroids, src_normals):
            if norm.angle(neg_lb_vec) >= cutoff_ang:
                continue
            if inputs.context_block and ctx_tris is not None and ctx_tris.triangle_count > 0:
                check_pt = centroid.move(norm * 1e-4)
                blk_mtx, _ = intersect_mesh_rays(ctx_tris, [check_pt], [neg_lb_vec])
                if blk_mtx[0][0] == 0:
                    continue
            origin = centroid + (neg_lb_vec * inputs.first_length)
            all_pts, hit_pts = trace_ray_bounces(
                all_tris,
                origin,
                lb_vec,
                max_hits=inputs.bounce_count + 1,
                last_length=inputs.last_length,
            )
            if len(all_pts) < 2:
                continue
            if rec_tris is not None and rec_tris.triangle_count > 0:
                seg_vec = all_pts[-1] - all_pts[-2]
                seg_len = float(seg_vec.magnitude)
                if seg_len <= 0.0:
                    continue
                rec_dists = intersect_mesh_rays_distance(
                    rec_tris, all_pts[-2], [seg_vec.normalize()]
                )
                if not (0.0 < rec_dists[0] <= seg_len + 1e-3):
                    continue
            ray_paths.append(all_pts)
            hit_point_groups.append(hit_pts)
    return ray_paths, hit_point_groups, len(src_centroids)


def _run_surface_ray_tracing_study(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    inputs: _SurfaceRayTracingInputs,
    output: _OutputOptions,
) -> dict[str, Any]:
    ray_paths, hit_point_groups, source_point_count = _compute_surface_ray_tracing(inputs)

    ray_display_objs: list[Any] = []
    ray_color = Color(255, 195, 0)
    for pts in ray_paths:
        if len(pts) == 2:
            ray_display_objs.append(
                DisplayLineSegment3D(
                    LineSegment3D.from_end_points(pts[0], pts[1]),
                    color=ray_color,
                    line_width=2,
                )
            )
        elif len(pts) >= 3:
            ray_display_objs.append(
                DisplayPolyline3D(Polyline3D(pts), color=ray_color, line_width=2)
            )

    flat_hits = [pt for grp in hit_point_groups for pt in grp]
    pt_display_objs = [
        DisplayPoint3D(pt, color=Color(220, 50, 40), radius=3) for pt in flat_hits
    ]

    vis_set = VisualizationSet("SurfaceRayTracing", ())
    vis_set.display_name = "Surface Ray Tracing"
    vis_set.add_geometry(ContextGeometry("Sun_Rays", ray_display_objs))
    vis_set.add_geometry(ContextGeometry("Intersection_Points", pt_display_objs))
    vis_set.add_geometry(
        ContextGeometry(
            "Source_Geometry",
            [DisplayMesh3D(inputs.source_mesh, Color(180, 210, 240, 180))],
        )
    )
    if output.include_context:
        _append_context_geometry(vis_set, inputs.context)
    if inputs.receiver_geometries:
        rec_color = Color(80, 190, 120, 140)
        vis_set.add_geometry(
            ContextGeometry(
                "Receiver_Geometry",
                [
                    DisplayMesh3D(g, rec_color) if isinstance(g, Mesh3D) else DisplayFace3D(g, rec_color)
                    for g in inputs.receiver_geometries
                ],
            )
        )

    ray_count = len(ray_paths)
    total_intersections = len(flat_hits)
    avg_segs = sum(len(p) - 1 for p in ray_paths) / ray_count if ray_count > 0 else 0.0
    extra: dict[str, Any] = {
        "study_type": "surface_ray_tracing",
        "bounce_count": inputs.bounce_count,
        "context_block": bool(inputs.context_block),
        "first_length": inputs.first_length,
        "last_length": inputs.last_length,
        "sun_vector_count": len(inputs.sun_vectors),
        "source_point_count": source_point_count,
        "ray_count": ray_count,
        "total_intersections": total_intersections,
        "avg_segments_per_ray": avg_segs,
        "receiver_filtered": bool(inputs.receiver_geometries),
    }
    if output.include_values:
        extra["rays"] = [[[p.x, p.y, p.z] for p in path] for path in ray_paths]
        extra["intersection_points"] = [
            [[p.x, p.y, p.z] for p in grp] for grp in hit_point_groups
        ]
    return _persist_study_vis_set(
        garden_root_path=garden_root_path,
        manifest=manifest,
        vis_set=vis_set,
        name=output.name or "surface_ray_tracing",
        source={
            "producer": "LB_Run_Solar_Geometry_Study",
            "study_type": "surface_ray_tracing",
            "model_target": inputs.model_target,
        },
        return_visualization_set=output.return_visualization_set,
        extra_summary=extra,
        message="Surface ray tracing study completed and VisualizationSet persisted.",
    )


# --- View Percent & View Rose Studies ---

def _compute_view_percent(
    inputs: _ViewPercentInputs,
) -> tuple[list[float], list[Point3D], list[Face3D | Mesh3D], int]:
    norms = list(inputs.mesh.face_normals)
    pts = [pt.move(vec * inputs.offset_distance) for pt, vec in zip(inputs.mesh.face_centroids, norms)]

    vs = ViewSphere()
    patch_weights: list[float] | None = None
    if inputs.view_type == "HorizontalRadial":
        view_vecs = list(vs.horizontal_radial_vectors(30 * inputs.resolution))
    elif inputs.view_type == "Horizontal30DegreeOffset":
        _, raw_vecs = vs.horizontal_radial_patches(30, inputs.resolution)
        view_vecs = list(raw_vecs)
        patch_weights = list(vs.horizontal_radial_patch_weights(30, inputs.resolution))
    elif inputs.view_type == "Spherical":
        _, raw_vecs = vs.sphere_patches(inputs.resolution)
        view_vecs = list(raw_vecs)
        patch_weights = list(vs.sphere_patch_weights(inputs.resolution))
    else:  # SkyExposure / SkyView
        _, raw_vecs = vs.dome_patches(inputs.resolution)
        view_vecs = list(raw_vecs)
        patch_weights = list(vs.dome_patch_weights(inputs.resolution))

    block_geos: list[Face3D | Mesh3D] = (
        ([inputs.mesh] + list(inputs.context)) if inputs.geo_block else list(inputs.context)
    )
    block_tris = triangulate_geometry(block_geos)

    int_mtx, angles_mtx = intersect_mesh_rays(
        block_tris,
        pts,
        view_vecs,
        normals=norms if inputs.view_type == "SkyView" else None,
    )
    vec_count = len(view_vecs)
    results: list[float] = []
    if inputs.view_type == "SkyView" and angles_mtx is not None and patch_weights is not None:
        for int_vals, angs in zip(int_mtx, angles_mtx):
            w_res = (
                (iv * 2.0 * max(0.0, math.cos(ang))) * w
                for iv, ang, w in zip(int_vals, angs, patch_weights)
            )
            results.append(max(0.0, min(100.0, sum(w_res) * 100.0 / vec_count)))
    elif patch_weights is not None:
        for int_vals in int_mtx:
            val = sum(iv * w for iv, w in zip(int_vals, patch_weights)) * 100.0 / vec_count
            results.append(max(0.0, min(100.0, val)))
    else:
        for int_vals in int_mtx:
            results.append(max(0.0, min(100.0, sum(int_vals) * 100.0 / vec_count)))
    return results, pts, block_geos, vec_count


def _run_view_percent_study(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    inputs: _ViewPercentInputs,
    output: _OutputOptions,
) -> dict[str, Any]:
    results, pts, block_geos, vec_count = _compute_view_percent(inputs)

    l_par_vp = output.legend_parameters.duplicate() if output.legend_parameters is not None else LegendParameters()
    if l_par_vp.are_colors_default:
        l_par_vp.colors = Colorset.view_study()
    if l_par_vp.min is None:
        l_par_vp.min = 0.0
    if l_par_vp.max is None:
        l_par_vp.max = 100.0
    if l_par_vp.is_title_default:
        l_par_vp.title = "%"

    title_map = {
        "HorizontalRadial": "Horizontal Radial View",
        "Horizontal30DegreeOffset": "Horizontal 30-Degree Offset View",
        "Spherical": "Spherical View",
        "SkyExposure": "Sky Exposure",
        "SkyView": "Sky View",
    }
    title_txt = title_map[inputs.view_type]
    vis_data = VisualizationData(results, l_par_vp, Fraction(title_txt), "%")
    mesh_geo = AnalysisGeometry("View_Percent", [inputs.mesh], [vis_data])
    mesh_geo.display_name = title_txt
    mesh_geo.display_mode = "Surface"
    vis_set = VisualizationSet("ViewPercent", [mesh_geo])
    vis_set.display_name = title_txt

    if output.include_title:
        min_pt, max_pt = bounding_box((inputs.mesh,) + tuple(inputs.context))
        graphic = GraphicContainer(
            results, min_pt, max_pt, l_par_vp, Fraction(title_txt), "%"
        )
        title_obj = DisplayText3D(
            title_txt,
            graphic.lower_title_location,
            graphic.legend_parameters.text_height,
            None,
            graphic.legend_parameters.font,
            "Left",
            "Top",
        )
        vis_set.add_geometry(ContextGeometry("Title", [title_obj]))

    if output.include_context:
        _append_context_geometry(vis_set, inputs.context)

    rose_summary: dict[str, Any] | None = None
    if inputs.include_view_rose:
        if inputs.center_point is not None:
            rose_cpt = _coerce_point3d(inputs.center_point, "center_point")
        elif pts:
            rose_cpt = Point3D(
                mean(p.x for p in pts),
                mean(p.y for p in pts),
                mean(p.z for p in pts),
            )
        else:
            rose_cpt = Point3D(0.0, 0.0, 0.0)
        rose_vis_set, rose_summary, _ = _compute_view_rose_data(
            view_type=inputs.view_type,
            resolution=inputs.resolution,
            center_point=rose_cpt,
            radius=inputs.radius,
            ctx_geometries=block_geos,
            legend_parameters=output.legend_parameters,
            draw_view_rays=inputs.draw_view_rays,
        )
        for geo in rose_vis_set.geometry:
            if isinstance(geo, AnalysisGeometry):
                geo.identifier = "View_Rose"
                geo.display_name = "View Rose"
            elif geo.identifier == "View_Rays":
                geo.identifier = "View_Rose_Rays"
                geo.display_name = "View Rose Rays"
            vis_set.add_geometry(geo)

    extra: dict[str, Any] = {
        "study_type": "view_percent",
        "view_type": inputs.view_type,
        "resolution": inputs.resolution,
        "geo_block": inputs.geo_block,
        "offset_distance": inputs.offset_distance,
        "point_count": len(pts),
        "vector_count": vec_count,
        "unit": "%",
        "min": min(results) if results else None,
        "max": max(results) if results else None,
        "mean": mean(results) if results else None,
    }
    if rose_summary is not None:
        extra["view_rose"] = rose_summary
    if output.include_values:
        extra["values"] = results
    return _persist_study_vis_set(
        garden_root_path=garden_root_path,
        manifest=manifest,
        vis_set=vis_set,
        name=output.name or "view_percent",
        source={
            "producer": "LB_Run_Solar_Geometry_Study",
            "study_type": "view_percent",
            "view_type": inputs.view_type,
            "model_target": inputs.model_target,
        },
        return_visualization_set=output.return_visualization_set,
        extra_summary=extra,
        message="View percent study completed and VisualizationSet persisted.",
    )


def _run_view_rose_study(
    *,
    garden_root_path: Path,
    manifest: GardenManifest,
    context: list[Face3D | Mesh3D],
    model_target: dict[str, Any] | None,
    view_type: str,
    resolution: int,
    center_point: list[float] | dict[str, Any] | None,
    radius: float,
    draw_view_rays: bool,
    output: _OutputOptions,
) -> dict[str, Any]:
    cpt = _coerce_point3d(center_point, "center_point") if center_point is not None else Point3D(0.0, 0.0, 0.0)
    vis_set, rose_summary, distances = _compute_view_rose_data(
        view_type=view_type,
        resolution=resolution,
        center_point=cpt,
        radius=radius,
        ctx_geometries=context,
        legend_parameters=output.legend_parameters,
        draw_view_rays=draw_view_rays,
    )
    if output.include_context:
        _append_context_geometry(vis_set, context)
    extra: dict[str, Any] = {
        "study_type": "view_rose",
        **rose_summary,
    }
    if output.include_values:
        extra["values"] = distances
    return _persist_study_vis_set(
        garden_root_path=garden_root_path,
        manifest=manifest,
        vis_set=vis_set,
        name=output.name or "view_rose",
        source={
            "producer": "LB_Run_Solar_Geometry_Study",
            "study_type": "view_rose",
            "view_type": rose_summary["view_type"],
            "model_target": model_target,
        },
        return_visualization_set=output.return_visualization_set,
        extra_summary=extra,
        message="View rose study completed and VisualizationSet persisted.",
    )


# ---------------------------------------------------------------------------
# Public Dispatcher
# ---------------------------------------------------------------------------

def run_solar_geometry_study(
    *,
    garden_root: str,
    study_type: str,
    study_mesh: dict[str, Any] | None = None,
    study_face: dict[str, Any] | None = None,
    context_geometry: list[dict[str, Any]] | None = None,
    model_target: dict[str, Any] | None = None,
    study_face_targets: list[dict[str, Any]] | None = None,
    study_room_targets: list[dict[str, Any]] | None = None,
    face_type_filter: str | None = None,
    grid_size: float | None = None,
    # solar / sky inputs
    vectors: list[list[float] | dict[str, Any]] | None = None,
    sky_matrix_target: dict[str, Any] | None = None,
    sky_specs: list[dict[str, Any]] | None = None,
    weather_target: dict[str, Any] | None = None,
    epw_path: str | None = None,
    location: dict[str, Any] | None = None,
    hoys: list[float] | None = None,
    analysis_period: dict[str, Any] | str | None = None,
    north_angle: float = 0.0,
    solar_time: bool = False,
    timestep: int = 1,
    high_density: bool = False,
    ground_reflectance: float = 0.2,
    benefit: bool = False,
    balance_temperature: float = 15.0,
    balance_offset: float = 2.0,
    plot_irradiance: bool = False,
    # study options
    offset_distance: float = 0.0,
    by_vertex: bool = False,
    use_radiance_mesh: bool = False,
    # solar envelope options
    height_limit: float = 100.0,
    solar_rights: bool = False,
    # view_sphere / sky_intersection / view_percent / view_rose options
    view_type: str = "SkyExposure",
    resolution: int = 1,
    center_point: list[float] | dict[str, Any] | None = None,
    radius: float = 5.0,
    numericalize: bool = False,
    geo_block: bool | None = None,
    include_view_rose: bool = False,
    draw_view_rays: bool = True,
    # shade_benefit / thermal_shade_benefit options
    shade_geometry: list[dict[str, Any]] | None = None,
    study_region: list[dict[str, Any]] | None = None,
    study_points: list[list[float] | dict[str, Any]] | None = None,
    study_directions: list[list[float] | dict[str, Any]] | None = None,
    temperature_target: dict[str, Any] | None = None,
    up_threshold: float = 26.0,
    low_threshold: float = 9.0,
    # surface_ray_tracing options
    source_geometry: list[dict[str, Any]] | None = None,
    receiver_geometry: list[dict[str, Any]] | None = None,
    bounce_count: int = 1,
    first_length: float | None = None,
    last_length: float | None = None,
    context_block: bool = False,
    # output options
    legend_parameter: dict[str, Any] | None = None,
    include_title: bool = True,
    include_context: bool = True,
    include_values: bool = False,
    name: str | None = None,
    return_visualization_set: bool = True,
) -> dict[str, Any]:
    """Run DirectSunStudy, RadiationStudy (single or batch), SolarEnvelope, SkyIntersection, ViewSphere, ShadeBenefit, ThermalShadeBenefit, SurfaceRayTracing, ViewPercent, or ViewRose."""
    garden_root_path = Path(garden_root).expanduser().resolve()
    manifest = GardenManifest.read(garden_root_path)
    kind = str(study_type).strip().lower()
    output = _OutputOptions(
        legend_parameters=coerce_legend_parameter(legend_parameter),
        include_title=include_title,
        include_context=include_context,
        include_values=include_values,
        name=name,
        return_visualization_set=return_visualization_set,
    )

    if kind == "radiation_batch":
        return run_radiation_study_batch(
            garden_root=str(garden_root_path),
            sky_specs=sky_specs or [],
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
            weather_target=weather_target,
            epw_path=epw_path,
            location=location,
            north_angle=north_angle,
            high_density=high_density,
            ground_reflectance=ground_reflectance,
            benefit=benefit,
            balance_temperature=balance_temperature,
            balance_offset=balance_offset,
            plot_irradiance=plot_irradiance,
            offset_distance=offset_distance,
            by_vertex=by_vertex,
            use_radiance_mesh=use_radiance_mesh,
            legend_parameter=legend_parameter,
            include_title=include_title,
            include_context=include_context,
            include_values=include_values,
            name=name,
            return_visualization_set=return_visualization_set,
        )

    if kind == "direct_sun":
        mesh, ctx, res_model = _resolve_study_geometry(
            garden_root_path=garden_root_path,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
        )
        assert mesh is not None
        sun_vecs = _resolve_sun_vectors(
            garden_root_path=garden_root_path,
            manifest=manifest,
            vectors=vectors,
            location=location,
            weather_target=weather_target,
            epw_path=epw_path,
            hoys=hoys,
            analysis_period=analysis_period,
            north_angle=north_angle,
            solar_time=solar_time,
        )
        return _run_direct_sun_study(
            garden_root_path=garden_root_path,
            manifest=manifest,
            inputs=_DirectSunInputs(
                mesh=mesh,
                context=ctx,
                model_target=res_model,
                sun_vectors=sun_vecs,
                timestep=timestep,
                offset_distance=offset_distance,
                by_vertex=by_vertex,
                use_radiance_mesh=use_radiance_mesh,
            ),
            output=output,
        )

    if kind == "radiation":
        mesh, ctx, res_model = _resolve_study_geometry(
            garden_root_path=garden_root_path,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
        )
        assert mesh is not None
        sky_mtx = _resolve_sky_matrix(
            garden_root_path=garden_root_path,
            manifest=manifest,
            sky_matrix_target=sky_matrix_target,
            weather_target=weather_target,
            epw_path=epw_path,
            location=location,
            hoys=hoys,
            analysis_period=analysis_period,
            north_angle=north_angle,
            high_density=high_density,
            ground_reflectance=ground_reflectance,
            benefit=benefit,
            balance_temperature=balance_temperature,
            balance_offset=balance_offset,
        )
        return _run_radiation_study(
            garden_root_path=garden_root_path,
            manifest=manifest,
            inputs=_RadiationInputs(
                mesh=mesh,
                context=ctx,
                model_target=res_model,
                sky_matrix=sky_mtx,
                offset_distance=offset_distance,
                by_vertex=by_vertex,
                use_radiance_mesh=use_radiance_mesh,
                plot_irradiance=plot_irradiance,
            ),
            output=output,
        )

    if kind == "solar_envelope":
        mesh, ctx, res_model = _resolve_study_geometry(
            garden_root_path=garden_root_path,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
        )
        assert mesh is not None
        obstacle_faces: list[Face3D] = []
        for item in ctx:
            if isinstance(item, Face3D):
                obstacle_faces.append(item)
            elif isinstance(item, Mesh3D):
                for fv in item.face_vertices:
                    obstacle_faces.append(Face3D(fv))
        sun_vecs = _resolve_sun_vectors(
            garden_root_path=garden_root_path,
            manifest=manifest,
            vectors=vectors,
            location=location,
            weather_target=weather_target,
            epw_path=epw_path,
            hoys=hoys,
            analysis_period=analysis_period,
            north_angle=north_angle,
            solar_time=solar_time,
        )
        return _run_solar_envelope_study(
            garden_root_path=garden_root_path,
            manifest=manifest,
            inputs=_SolarEnvelopeInputs(
                mesh=mesh,
                obstacle_faces=obstacle_faces,
                model_target=res_model,
                sun_vectors=sun_vecs,
                height_limit=float(height_limit),
                solar_rights=bool(solar_rights),
            ),
            output=output,
        )

    if kind == "sky_intersection":
        mesh, ctx, res_model = _resolve_study_geometry(
            garden_root_path=garden_root_path,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
        )
        assert mesh is not None
        sky_mtx = _resolve_sky_matrix(
            garden_root_path=garden_root_path,
            manifest=manifest,
            sky_matrix_target=sky_matrix_target,
            weather_target=weather_target,
            epw_path=epw_path,
            location=location,
            hoys=hoys,
            analysis_period=analysis_period,
            north_angle=north_angle,
            high_density=high_density,
            ground_reflectance=ground_reflectance,
            benefit=False,
            balance_temperature=balance_temperature,
            balance_offset=balance_offset,
        )
        return _run_sky_intersection_study(
            garden_root_path=garden_root_path,
            manifest=manifest,
            inputs=_SkyIntersectionInputs(
                mesh=mesh,
                context=ctx,
                model_target=res_model,
                sky_matrix=sky_mtx,
                offset_distance=offset_distance,
                by_vertex=by_vertex,
                numericalize=numericalize,
                use_radiance_mesh=use_radiance_mesh,
            ),
            output=output,
        )

    if kind == "view_sphere":
        _, ctx, res_model = _resolve_study_geometry(
            garden_root_path=garden_root_path,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
            require_study_mesh=False,
        )
        return _run_view_sphere_study(
            garden_root_path=garden_root_path,
            manifest=manifest,
            context=ctx,
            model_target=res_model,
            view_type=view_type,
            resolution=resolution,
            center_point=center_point,
            radius=radius,
            output=output,
        )

    if kind == "shade_benefit":
        shade_mesh, study_pts, study_dirs, ctx, res_model = _resolve_shade_and_study_points(
            garden_root_path=garden_root_path,
            shade_geometry=shade_geometry,
            study_region=study_region,
            study_points=study_points,
            study_directions=study_directions,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
            center_point=center_point,
            region_grid_divisor=1.0,
        )
        sun_vecs = _resolve_sun_vectors(
            garden_root_path=garden_root_path,
            manifest=manifest,
            vectors=vectors,
            location=location,
            weather_target=weather_target,
            epw_path=epw_path,
            hoys=hoys,
            analysis_period=analysis_period,
            north_angle=north_angle,
            solar_time=solar_time,
        )
        return _run_shade_benefit_study(
            garden_root_path=garden_root_path,
            manifest=manifest,
            inputs=_ShadeBenefitInputs(
                shade_mesh=shade_mesh,
                study_points=study_pts,
                study_directions=study_dirs,
                context=ctx,
                model_target=res_model,
                sun_vectors=sun_vecs,
                timestep=timestep,
            ),
            output=output,
        )

    if kind == "thermal_shade_benefit":
        tsb_inputs = _prepare_thermal_shade_inputs(
            garden_root_path=garden_root_path,
            manifest=manifest,
            up_threshold=up_threshold,
            low_threshold=low_threshold,
            location=location,
            weather_target=weather_target,
            epw_path=epw_path,
            temperature_target=temperature_target,
            analysis_period=analysis_period,
            hoys=hoys,
            timestep=timestep,
            north_angle=north_angle,
            shade_geometry=shade_geometry,
            study_region=study_region,
            study_points=study_points,
            study_directions=study_directions,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
            center_point=center_point,
        )
        return _run_thermal_shade_benefit_study(
            garden_root_path=garden_root_path,
            manifest=manifest,
            inputs=tsb_inputs,
            output=output,
        )

    if kind == "surface_ray_tracing":
        eff_bounces = int(bounce_count)
        if eff_bounces < 1:
            raise ValueError(f"bounce_count must be >= 1; got {eff_bounces}.")
        res_mesh, ctx, res_model = _resolve_study_geometry(
            garden_root_path=garden_root_path,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
            require_study_mesh=False,
        )
        if source_geometry:
            source_mesh = _mesh_from_geometry_list(source_geometry, grid_size)
        elif res_mesh is not None:
            source_mesh = res_mesh
        else:
            raise ValueError(
                "surface_ray_tracing requires source_geometry, study_mesh, study_face, or model_target."
            )
        sun_vecs = _resolve_sun_vectors(
            garden_root_path=garden_root_path,
            manifest=manifest,
            vectors=vectors,
            location=location,
            weather_target=weather_target,
            epw_path=epw_path,
            hoys=hoys,
            analysis_period=analysis_period,
            north_angle=north_angle,
            solar_time=solar_time,
        )
        min_pt, max_pt = bounding_box([source_mesh] + list(ctx))
        diag_dist = float(max_pt.distance_to_point(min_pt))
        if diag_dist <= 0.0:
            diag_dist = 10.0
        eff_first = float(first_length) if first_length is not None else diag_dist
        eff_last = float(last_length) if last_length is not None else diag_dist
        receiver_geos = [_coerce_context_item(r) for r in (receiver_geometry or [])]
        return _run_surface_ray_tracing_study(
            garden_root_path=garden_root_path,
            manifest=manifest,
            inputs=_SurfaceRayTracingInputs(
                source_mesh=source_mesh,
                context=ctx,
                receiver_geometries=receiver_geos,
                model_target=res_model,
                sun_vectors=sun_vecs,
                bounce_count=eff_bounces,
                first_length=eff_first,
                last_length=eff_last,
                context_block=bool(context_block),
            ),
            output=output,
        )

    if kind == "view_percent":
        canon_vt = _normalize_view_type(view_type)
        eff_res = max(1, int(resolution))
        mesh, ctx, res_model = _resolve_study_geometry(
            garden_root_path=garden_root_path,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
        )
        assert mesh is not None
        eff_offset = float(offset_distance) if offset_distance != 0 else 0.1
        eff_geo_block = (
            (canon_vt in {"SkyExposure", "SkyView"})
            if geo_block is None
            else bool(geo_block)
        )
        return _run_view_percent_study(
            garden_root_path=garden_root_path,
            manifest=manifest,
            inputs=_ViewPercentInputs(
                mesh=mesh,
                context=ctx,
                model_target=res_model,
                view_type=canon_vt,
                resolution=eff_res,
                offset_distance=eff_offset,
                geo_block=eff_geo_block,
                include_view_rose=include_view_rose,
                center_point=center_point,
                radius=float(radius),
                draw_view_rays=draw_view_rays,
            ),
            output=output,
        )

    if kind == "view_rose":
        canon_vt = _normalize_view_type(view_type)
        eff_res = max(1, int(resolution))
        _, ctx, res_model = _resolve_study_geometry(
            garden_root_path=garden_root_path,
            study_mesh=study_mesh,
            study_face=study_face,
            context_geometry=context_geometry,
            model_target=model_target,
            study_face_targets=study_face_targets,
            study_room_targets=study_room_targets,
            face_type_filter=face_type_filter,
            grid_size=grid_size,
            require_study_mesh=False,
        )
        return _run_view_rose_study(
            garden_root_path=garden_root_path,
            manifest=manifest,
            context=ctx,
            model_target=res_model,
            view_type=canon_vt,
            resolution=eff_res,
            center_point=center_point,
            radius=float(radius),
            draw_view_rays=draw_view_rays,
            output=output,
        )

    raise ValueError(
        "study_type must be one of: direct_sun, radiation, radiation_batch, solar_envelope, "
        "sky_intersection, view_sphere, shade_benefit, thermal_shade_benefit, "
        "surface_ray_tracing, view_percent, view_rose."
    )


__all__ = ["run_radiation_study_batch", "run_solar_geometry_study"]
