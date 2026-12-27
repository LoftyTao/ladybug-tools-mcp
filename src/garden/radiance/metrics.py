"""Radiance metric report and honeybee-radiance-postprocess result services."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from math import isfinite
from pathlib import Path
from statistics import mean, median
from typing import Any

from garden.libraries.properties import save_garden_properties_library_object
from garden.manifest import GardenManifest, atomic_write_bytes
from garden.paths import resolve_contained_path, slugify_name, to_posix_relative
from garden.radiance.grids import grid_files, grid_unit, output_paths, result_identifier, select_grid_folder
from garden.radiance.run import (
    materialize_schedule_values,
)
from garden.radiance.visual import (
    _run_record,
    _validate_run_target_garden,
    list_radiance_grid_results,
    list_radiance_hdr_images,
)
from garden.contracts import make_artifact_receipt, make_report


def _import_postprocess() -> dict[str, Any]:
    """Import honeybee_radiance_postprocess while silencing any CuPy banner on stdio."""
    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        from honeybee_radiance_postprocess.ies.lm import dynamic_schedule_direct_illuminance
        from honeybee_radiance_postprocess.leed.leed import leed_states_schedule
        from honeybee_radiance_postprocess.results.annual_daylight import AnnualDaylight
        from honeybee_radiance_postprocess.results.annual_irradiance import AnnualIrradiance
        from honeybee_radiance_postprocess.results.results import Results
        from honeybee_radiance_postprocess.dynamic import DynamicSchedule

    return {
        "AnnualDaylight": AnnualDaylight,
        "AnnualIrradiance": AnnualIrradiance,
        "Results": Results,
        "DynamicSchedule": DynamicSchedule,
        "lm_states_schedule": dynamic_schedule_direct_illuminance,
        "leed_states_schedule": leed_states_schedule,
    }


def _garden_root(root: str) -> Path:
    path = Path(root).expanduser().resolve()
    if not (path / "garden.json").is_file():
        raise ValueError(f"Garden root does not contain garden.json: {root}")
    return path


def _require_completed(record: dict[str, Any]) -> None:
    if record.get("status") != "completed":
        raise ValueError("Radiance metric summaries require a completed Radiance run.")


def _existing_output_root(
    garden_root: Path,
    record: dict[str, Any],
    output_name: str,
) -> Path | None:
    result_path = output_paths(record).get(output_name)
    if not result_path:
        return None
    path = resolve_contained_path(garden_root, result_path, label="Radiance output")
    return path if path.is_dir() else None


def _results_root(garden_root: Path, record: dict[str, Any]) -> Path:
    path = _existing_output_root(garden_root, record, "results")
    if path is None:
        raise ValueError("Radiance run has no results output.")
    if not path.is_dir():
        raise ValueError("Radiance results folder is missing.")
    return path


def _read_numbers(path: Path) -> list[float]:
    values: list[float] = []
    for token in path.read_text(encoding="utf-8").replace(",", " ").split():
        try:
            values.append(float(token))
        except ValueError:
            continue
    return values


_METRIC_SUFFIXES = {
    "ase": {".ase"},
    "cda": {".cda"},
    "da": {".da"},
    "sda": {".sda", ".res", ".txt"},
    "udi": {".udi"},
    "udi_lower": {".udi"},
    "udi_upper": {".udi"},
    "ga": {".ga"},
}


def _metric_folder_summary(
    folder: Path,
    *,
    metric: str,
    include_values: bool,
) -> dict[str, Any]:
    allowed_suffixes = _METRIC_SUFFIXES.get(metric)
    files = [
        item
        for item in folder.iterdir()
        if item.is_file()
        and item.name not in {"grids_info.json", "vis_metadata.json"}
        and (allowed_suffixes is None or item.suffix.lower() in allowed_suffixes)
    ]
    values: list[float] = []
    for file_path in files:
        values.extend(_read_numbers(file_path))
    summary: dict[str, Any] = {
        "grid_count": len(files),
        "sensor_count": len(values),
        "min": min(values) if values else None,
        "max": max(values) if values else None,
        "mean": mean(values) if values else None,
        "source_files": [file_path.name for file_path in files],
    }
    if include_values:
        summary["values"] = values
    return summary


def _save_report(
    *,
    garden_root: Path,
    identifier: str,
    payload: dict[str, Any],
    target_type: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    safe_id = slugify_name(identifier)
    path = resolve_contained_path(garden_root, f"artifacts/radiance/metric_reports/{safe_id}.json")
    atomic_write_bytes(path, json.dumps(payload, indent=2, allow_nan=False).encode("utf-8"))
    target = {
        "target_type": target_type,
        "identifier": safe_id,
        "path": to_posix_relative(path, garden_root),
    }
    return target, {"path": to_posix_relative(path, garden_root), "saved": True}


def summarize_annual_daylight_metrics(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    run_id: str | None = None,
    grid_identifier: str | None = None,
    metrics: list[str] | None = None,
    save_report: bool = True,
    include_values: bool = False,
) -> dict[str, Any]:
    """Summarize completed annual daylight result folders into a compact report."""
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    record = _run_record(root, run_target=run_target, run_id=run_id)
    _validate_run_target_garden(record, manifest)
    _require_completed(record)
    result_root = _results_root(root, record)
    metrics_root = _existing_output_root(root, record, "metrics")
    folder_names_by_metric = {
        "da": ("da",),
        "cda": ("cda",),
        "udi": ("udi",),
        "udi_lower": ("udi_lower", "udi-lower"),
        "udi_upper": ("udi_upper", "udi-upper"),
        "ase": ("ase", "ASE"),
        "sda": ("sda", "sDA"),
    }
    requested = [
        metric.strip().lower().replace("-", "_")
        for metric in (metrics or list(folder_names_by_metric))
    ]
    metric_summaries: dict[str, Any] = {}
    warnings: list[str] = []
    for metric in requested:
        folder_names = folder_names_by_metric.get(metric, (metric,))
        folder = next(
            (
                candidate
                for root_candidate in (metrics_root, result_root)
                if root_candidate is not None
                for folder_name in folder_names
                for candidate in [root_candidate / folder_name]
                if candidate.is_dir()
            ),
            None,
        )
        if folder is None:
            warnings.append(
                f"Metric {metric} was not found in completed annual daylight results."
            )
            continue
        metric_summaries[metric] = _metric_folder_summary(
            folder,
            metric=metric,
            include_values=include_values,
        )
    payload = {
        "target_type": "radiance_metric_report",
        "run_id": record.get("run_id"),
        "recipe": record.get("recipe"),
        "grid_identifier": grid_identifier,
        "metrics": metric_summaries,
        "warnings": warnings,
        "provenance": {"results_path": to_posix_relative(result_root, root)},
    }
    result: dict[str, Any] = {
        "summary_view": {
            "garden_target": manifest.target(),
            "run_id": record.get("run_id"),
            "recipe": record.get("recipe"),
            "metrics": metric_summaries,
            "warnings": warnings,
            "body_returned": False,
        },
        "report": make_report(
            status="ok" if metric_summaries else "blocked",
            message=(
                "Annual daylight metric summary returned."
                if metric_summaries
                else "No requested annual daylight metrics were found."
            ),
            warnings=warnings,
        ),
    }
    if save_report:
        target, receipt = _save_report(
            garden_root=root,
            identifier=f"{record.get('run_id')}_annual_daylight_metrics",
            payload=payload,
            target_type="radiance_metric_report",
        )
        result["target"] = target
        result["radiance_metric_report_target"] = target
        result["persistence_receipt"] = receipt
        result["summary_view"]["target"] = target
    return result


def _find_dgp_files(results_root: Path) -> list[Path]:
    return sorted(
        path
        for path in results_root.rglob("*")
        if path.is_file()
        and (
            path.suffix.lower() == ".dgp"
            or (
                path.suffix.lower() in {".ill", ".txt", ".res"}
                and "dgp" in path.name.lower()
            )
        )
    )


def summarize_radiance_glare_metrics(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    run_id: str | None = None,
    view_identifier: str | None = None,
    dgp_threshold: float = 0.4,
    save_report: bool = True,
    include_values: bool = False,
) -> dict[str, Any]:
    """Summarize DGP result files, blocking image-only glare claims."""
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    record = _run_record(root, run_target=run_target, run_id=run_id)
    _validate_run_target_garden(record, manifest)
    _require_completed(record)
    result_root = _results_root(root, record)
    dgp_files = _find_dgp_files(result_root)
    ga_folder = _existing_output_root(root, record, "ga")
    if ga_folder is None:
        metrics_root = _existing_output_root(root, record, "metrics")
        ga_folder = metrics_root / "ga" if metrics_root is not None else None
    ga_summary = (
        _metric_folder_summary(ga_folder, metric="ga", include_values=include_values)
        if ga_folder is not None and ga_folder.is_dir()
        else None
    )
    ga_available = bool(ga_summary and ga_summary["sensor_count"])
    warnings: list[str] = []
    if not ga_available:
        warnings.append(
            "Glare autonomy (GA) output was not found in the completed run."
        )
    values: list[float] = []
    for file_path in dgp_files:
        values.extend(_read_numbers(file_path))
    if not values:
        message = (
            "No DGP result data found. HDR, GIF, and falsecolor outputs are "
            "qualitative glare-risk evidence only."
        )
        return {
            "summary_view": {
                "garden_target": manifest.target(),
                "run_id": record.get("run_id"),
                "recipe": record.get("recipe"),
                "view_identifier": view_identifier,
                "dgp_available": False,
                "ga_available": ga_available,
                "ga": ga_summary,
                "available_result_files": [
                    to_posix_relative(path, root)
                    for path in sorted(result_root.rglob("*"))
                    if path.is_file()
                ][:50],
            },
            "report": make_report(
                status="blocked",
                message=message,
                warnings=warnings,
            ),
        }
    exceedance_count = sum(1 for value in values if value > dgp_threshold)
    dgp: dict[str, Any] = {
        "count": len(values),
        "min": min(values),
        "max": max(values),
        "mean": mean(values),
        "threshold": dgp_threshold,
        "exceedance_count": exceedance_count,
        "exceedance_fraction": exceedance_count / len(values),
        "source_files": [to_posix_relative(path, root) for path in dgp_files],
    }
    if include_values:
        dgp["values"] = values
    payload = {
        "target_type": "radiance_glare_report",
        "run_id": record.get("run_id"),
        "recipe": record.get("recipe"),
        "view_identifier": view_identifier,
        "dgp": dgp,
        "ga": ga_summary,
        "ga_available": ga_available,
        "provenance": {"results_path": to_posix_relative(result_root, root)},
    }
    result: dict[str, Any] = {
        "summary_view": {
            "garden_target": manifest.target(),
            "run_id": record.get("run_id"),
            "recipe": record.get("recipe"),
            "view_identifier": view_identifier,
            "dgp_available": True,
            "dgp": dgp,
            "ga_available": ga_available,
            "ga": ga_summary,
            "body_returned": False,
        },
        "report": make_report(
            status="ok",
            message="Radiance DGP/glare summary returned.",
            warnings=warnings,
        ),
    }
    if save_report:
        target, receipt = _save_report(
            garden_root=root,
            identifier=f"{record.get('run_id')}_glare_metrics",
            payload=payload,
            target_type="radiance_glare_report",
        )
        result["target"] = target
        result["radiance_glare_report_target"] = target
        result["persistence_receipt"] = receipt
        result["summary_view"]["target"] = target
    return result


def _numeric_stats(values: list[float], *, include_values: bool) -> dict[str, Any]:
    if not values:
        stats: dict[str, Any] = {
            "count": 0,
            "min": None,
            "max": None,
            "mean": None,
            "median": None,
            "p10": None,
            "p90": None,
        }
    else:
        ordered = sorted(values)
        n = len(ordered)
        stats = {
            "count": n,
            "min": float(ordered[0]),
            "max": float(ordered[-1]),
            "mean": float(mean(ordered)),
            "median": float(median(ordered)),
            "p10": float(ordered[max(0, min(n - 1, int(0.1 * (n - 1))))]),
            "p90": float(ordered[max(0, min(n - 1, int(0.9 * (n - 1))))]),
        }
    if include_values:
        stats["values"] = [float(v) for v in values]
    return stats


def _scalar_grid_values(folder: Path, grid_filter: str):
    for gid, path, count in grid_files(folder, grid_filter):
        values = [float(token) for token in path.read_text(encoding="utf-8").replace(",", " ").split()]
        if len(values) != count or not all(map(isfinite, values)):
            raise ValueError(f"Grid {gid!r} requires one finite value for each of its {count} sensors.")
        yield gid, path, values


def summarize_radiance_grid_results(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    run_id: str | None = None,
    output_name: str | None = None,
    grid_filter: str = "*",
    save_report: bool = True,
    include_values: bool = False,
) -> dict[str, Any]:
    """Summarize numeric grid outputs for point-in-time-grid, radiation, sun hours, DF, sky-view, or comfort grids."""
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    record = _run_record(root, run_target=run_target, run_id=run_id)
    _validate_run_target_garden(record, manifest)
    _require_completed(record)

    selected = select_grid_folder(root, record, output_name)
    grids: dict[str, Any] = {}
    all_values: list[float] = []
    unit = None
    if selected:
        output_name, folder = selected
        unit = grid_unit(folder, output_name, record["recipe"])
        for gid, path, values in _scalar_grid_values(folder, grid_filter):
            all_values.extend(values)
            grids[gid] = {
                "file": to_posix_relative(path, root),
                "output_name": output_name,
                **_numeric_stats(values, include_values=include_values),
            }

    payload = {
        "target_type": "radiance_grid_summary_report",
        "run_id": record["run_id"],
        "run_target": record["target"],
        "recipe": record["recipe"],
        "output_name": output_name,
        "unit": unit,
        "grid_filter": grid_filter,
        "grid_count": len(grids),
        "overall": _numeric_stats(all_values, include_values=False),
        "grids": grids,
    }
    result: dict[str, Any] = {
        "run_target": record["target"],
        "summary_view": {**payload, "garden_target": manifest.target(), "body_returned": include_values},
        "report": make_report(
            status="ok" if grids else "blocked",
            message=(
                f"Summarized {len(grids)} sensor grid(s) from {output_name}."
                if grids else f"No grids matched {grid_filter!r}." if selected else
                "No scalar grid output found. Select a metric such as da or average-irradiance, "
                "or use annual_postprocess for time series."
            ),
        ),
    }
    if save_report and grids:
        target, receipt = _save_report(
            garden_root=root,
            identifier=result_identifier(record["run_id"], f"grid_{output_name}", grid_filter, include_values),
            payload=payload,
            target_type=payload["target_type"],
        )
        result["target"] = target
        result["persistence_receipt"] = receipt
        result["summary_view"]["target"] = target
    return result


def _load_dynamic_schedule_arg(
    pp: dict[str, Any],
    *,
    garden_root: Path,
    dynamic_schedule: Any,
) -> Any:
    if dynamic_schedule is None:
        return None
    DynamicSchedule = pp["DynamicSchedule"]
    if isinstance(dynamic_schedule, dict):
        if dynamic_schedule.get("target_type") and dynamic_schedule.get("path"):
            p = (garden_root / str(dynamic_schedule["path"])).resolve()
            p.relative_to(garden_root)
            return DynamicSchedule.from_json(str(p))
        return DynamicSchedule.from_dict(dynamic_schedule)
    if isinstance(dynamic_schedule, str):
        p = Path(dynamic_schedule).expanduser()
        if not p.is_absolute():
            p = (garden_root / p).resolve()
        p.relative_to(garden_root)
        return DynamicSchedule.from_json(str(p))
    raise ValueError("dynamic_schedule must be a target, file path, or DynamicSchedule dict.")


def _resolve_results_folder_for_annual(root: Path, record: dict[str, Any]) -> Path:
    for out_name in ("results", "annual-daylight", "annual-irradiance"):
        p = _existing_output_root(root, record, out_name)
        if p is not None and (p / "grids_info.json").is_file():
            return p
    return _results_root(root, record)


def _static_irradiance(
    root: Path, record: dict[str, Any], folder: Path, grid_filter: str,
    hoys: list[float] | None, res_type: str,
):
    """Use published annual metrics or the SDK's array functions for a static .ill layout."""
    names = ("average-irradiance", "peak-irradiance", "cumulative-radiation")
    if not hoys and res_type == "total" and set(names) <= output_paths(record).keys():
        sources = [select_grid_folder(root, record, name) for name in names]
        if all(sources):
            series = [_scalar_grid_values(source[1], grid_filter) for source in sources if source]
            by_grid = [{gid: values for gid, _, values in grids} for grids in series]
            avg, peak, cumulative = by_grid
            if avg.keys() != peak.keys() or avg.keys() != cumulative.keys():
                raise ValueError("Annual irradiance outputs have different grid IDs.")
            for gid in avg:
                yield gid, avg[gid], peak[gid], cumulative[gid]
            return

    from honeybee_radiance_postprocess.metrics import (
        average_values_array2d, cumulative_values_array2d, peak_values_array2d,
    )
    from honeybee_radiance_postprocess.reader import ascii_to_array
    from honeybee_radiance_postprocess.util import hoys_mask
    from ladybug.analysisperiod import AnalysisPeriod

    if res_type == "direct":
        direct = _existing_output_root(root, record, "results-direct")
        if direct is None:
            raise ValueError("This irradiance run does not contain direct results.")
        folder = direct
    timestep_path = resolve_contained_path(folder, "timestep.txt")
    timestep = int(timestep_path.read_text()) if timestep_path.is_file() else 1
    study = resolve_contained_path(folder, "study_info.json")
    if study.is_file():
        metadata = json.loads(study.read_text(encoding="utf-8"))
        timestep, length = int(metadata["timestep"]), len(metadata["study_hours"])
    else:
        length = len(AnalysisPeriod(timestep=timestep))
    hours = _read_numbers(resolve_contained_path(folder, "sun-up-hours.txt"))
    if not hours or length <= 0 or timestep <= 0:
        raise ValueError("Annual irradiance requires study hours, sun-up hours and a positive timestep.")
    mask = hoys_mask(hours, hoys or [])
    for gid, path, count in grid_files(folder, grid_filter, suffixes={".ill"}):
        with path.open("rb") as stream:
            header = stream.read(10).startswith(b"#?RADIANCE")
        array = ascii_to_array(str(path)) if header else ascii_to_array(str(path), count, len(hours), 1)
        if array.shape != (count, len(hours)):
            raise ValueError(f"Grid {gid!r} does not match the recorded sensors and sun-up hours.")
        if mask is not None:
            array = array[:, mask]
        average = average_values_array2d(array, full_length=length)
        peak, _ = peak_values_array2d(array)
        cumulative = cumulative_values_array2d(array, timestep, 1000)
        yield gid, average.tolist(), peak.tolist(), cumulative.tolist()


def run_annual_postprocess(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    run_id: str | None = None,
    grid_filter: str = "*",
    thresholds: dict[str, Any] | None = None,
    threshold: float = 300.0,
    min_threshold: float = 100.0,
    max_threshold: float = 3000.0,
    target_time: float = 50.0,
    ase_threshold: float = 1000.0,
    ase_occ_hours: int = 250,
    uniformity_threshold: float = 0.5,
    schedule: Any = None,
    dynamic_schedule: Any = None,
    hoys: list[float] | None = None,
    res_type: str = "total",
    mode: str = "auto",
    save_report: bool = True,
    include_values: bool = False,
) -> dict[str, Any]:
    """Run post-hoc honeybee_radiance_postprocess analytics (DA/cDA/UDI/sDA/ASE/uniformity or annual irradiance)."""
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    record = _run_record(root, run_target=run_target, run_id=run_id)
    _validate_run_target_garden(record, manifest)
    _require_completed(record)
    results_folder = _resolve_results_folder_for_annual(root, record)

    t_cfg = dict(thresholds or {})
    da_thresh = float(t_cfg.get("threshold", t_cfg.get("da_threshold", threshold)))
    udi_min = float(t_cfg.get("min_threshold", t_cfg.get("udi_min", min_threshold)))
    udi_max = float(t_cfg.get("max_threshold", t_cfg.get("udi_max", max_threshold)))
    sda_time = float(t_cfg.get("target_time", t_cfg.get("sda_target_time", target_time)))
    ase_dir_t = float(t_cfg.get("ase_threshold", ase_threshold))
    ase_hrs = int(t_cfg.get("ase_occ_hours", ase_occ_hours))
    uni_t = float(t_cfg.get("uniformity_threshold", uniformity_threshold))

    pp = _import_postprocess()
    occ_schedule = materialize_schedule_values(garden_root_path=root, schedule=schedule)
    states = _load_dynamic_schedule_arg(pp, garden_root=root, dynamic_schedule=dynamic_schedule)

    recipe_name = str(record.get("recipe") or "")
    use_irradiance = mode == "irradiance" or (mode == "auto" and "irradiance" in recipe_name)

    warnings: list[str] = []
    grids_out: dict[str, Any] = {}
    if use_irradiance:
        if any(results_folder.rglob("*.ill")):
            if states is not None:
                raise ValueError("Static irradiance matrices do not support dynamic_schedule.")
            series = _static_irradiance(root, record, results_folder, grid_filter, hoys, res_type)
        else:
            if res_type != "total":
                raise ValueError("AnnualIrradiance.annual_metrics supports only total irradiance in this layout.")
            irr = pp["AnnualIrradiance"](str(results_folder), schedule=occ_schedule)
            averages, peaks, cumulative, grids = irr.annual_metrics(
                hoys=hoys or [], states=states, grids_filter=grid_filter,
            )
            series = (
                (grid.get("full_id") or grid["name"], avg.tolist(), peak.tolist(), total.tolist())
                for avg, peak, total, grid in zip(averages, peaks, cumulative, grids, strict=True)
            )
        for gid, avg, peak, total in series:
            if not len(avg) == len(peak) == len(total):
                raise ValueError(f"Inconsistent sensor counts for grid {gid!r}.")
            grids_out[gid] = {
                "sensor_count": len(total),
                "cumulative": _numeric_stats(total, include_values=include_values),
                "peak": _numeric_stats(peak, include_values=include_values),
                "average": _numeric_stats(avg, include_values=include_values),
            }
    else:
        ad = pp["AnnualDaylight"](str(results_folder), schedule=occ_schedule)
        da_list, cda_list, udi_list, udi_lo_list, udi_hi_list, grids_info = ad.annual_metrics(
            threshold=da_thresh,
            min_t=udi_min,
            max_t=udi_max,
            states=states,
            grids_filter=grid_filter,
        )
        sda_vals, _ = ad.spatial_daylight_autonomy(
            threshold=da_thresh,
            target_time=sda_time,
            states=states,
            grids_filter=grid_filter,
        )
        try:
            ase_vals, ase_hours_list, _ = ad.annual_sunlight_exposure(
                direct_threshold=ase_dir_t, occ_hours=ase_hrs, states=states, grids_filter=grid_filter
            )
        except FileNotFoundError as exc:
            if "/direct/" not in str(exc).replace("\\", "/"):
                raise
            warnings.append("ASE unavailable because direct illuminance is missing. Use annual-daylight-enhanced for ASE.")
            ase_vals = ase_hours_list = None
        try:
            uni_pcts, _, _ = ad.annual_uniformity_ratio(
                threshold=uni_t,
                states=states,
                grids_filter=grid_filter,
            )
        except (ValueError, ArithmeticError) as exc:
            warnings.append(f"Uniformity ratio unavailable. {exc}")
            uni_pcts = [None] * len(grids_info)

        hoy_avg_list = hoy_peak_list = hoy_cum_list = hoy_peak_hoys = None
        if hoys:
            raw_suh = _raw_sun_up_hours(results_folder)
            norm_hoys = _normalize_hoys_for_sdk(hoys, raw_suh, list(ad.sun_up_hours)) or []
            hoy_avg_list, _ = ad.average_values(
                hoys=norm_hoys, states=states, grids_filter=grid_filter, res_type=res_type
            )
            hoy_peak_list, hoy_peak_hoys, _ = ad.peak_values(
                hoys=norm_hoys, states=states, grids_filter=grid_filter, res_type=res_type
            )
            hoy_cum_list, _ = ad.cumulative_values(
                hoys=norm_hoys, states=states, grids_filter=grid_filter, res_type=res_type
            )

        for idx, ginfo in enumerate(grids_info):
            gid = str(ginfo.get("full_id") or ginfo.get("name"))
            entry: dict[str, Any] = {
                "sensor_count": int(len(da_list[idx])),
                "sda": round(float(sda_vals[idx]), 4),
                "ase": round(float(ase_vals[idx]), 4) if ase_vals is not None else None,
                "uniformity_passing_percent": (
                    round(float(uni_pcts[idx]), 4) if uni_pcts[idx] is not None and isfinite(uni_pcts[idx]) else None
                ),
                "da": _numeric_stats([float(v) for v in da_list[idx].tolist()], include_values=include_values),
                "cda": _numeric_stats([float(v) for v in cda_list[idx].tolist()], include_values=include_values),
                "udi": _numeric_stats([float(v) for v in udi_list[idx].tolist()], include_values=include_values),
                "udi_lower": _numeric_stats([float(v) for v in udi_lo_list[idx].tolist()], include_values=include_values),
                "udi_upper": _numeric_stats([float(v) for v in udi_hi_list[idx].tolist()], include_values=include_values),
                "ase_hours": (
                    _numeric_stats(ase_hours_list[idx].tolist(), include_values=include_values)
                    if ase_hours_list is not None else None
                ),
            }
            if hoy_avg_list is not None and hoy_peak_list is not None and hoy_cum_list is not None:
                entry["hoy_filtered"] = {
                    "hoy_count": len(hoys or []),
                    "average": _numeric_stats([float(v) for v in hoy_avg_list[idx].tolist()], include_values=include_values),
                    "peak": _numeric_stats([float(v) for v in hoy_peak_list[idx].tolist()], include_values=include_values),
                    "peak_hoy": (
                        float(hoy_peak_hoys[idx])
                        if hoy_peak_hoys is not None and hoy_peak_hoys[idx] is not None
                        else None
                    ),
                    "cumulative": _numeric_stats([float(v) for v in hoy_cum_list[idx].tolist()], include_values=include_values),
                }
            grids_out[gid] = entry

    payload = {
        "target_type": "radiance_annual_postprocess_report",
        "run_target": record["target"],
        "warnings": warnings,
        "run_id": record.get("run_id"),
        "recipe": recipe_name,
        "mode": "irradiance" if use_irradiance else "daylight",
        "units": (
            {"average": "W/m2", "peak": "W/m2", "cumulative": "kWh/m2"} if use_irradiance
            else {"da": "%", "cda": "%", "sda": "%", "ase": "%", "ase_hours": "hr", "udi": "%"}
        ),
        "parameters": {
            "threshold": da_thresh,
            "min_threshold": udi_min,
            "max_threshold": udi_max,
            "target_time": sda_time,
            "ase_threshold": ase_dir_t,
            "ase_occ_hours": ase_hrs,
            "uniformity_threshold": uni_t,
            "hoys_count": len(hoys) if hoys else None,
            "grid_filter": grid_filter,
            "res_type": res_type,
        },
        "grids": grids_out,
    }
    result: dict[str, Any] = {
        "summary_view": {
            "garden_target": manifest.target(),
            "run_id": record.get("run_id"),
            "recipe": recipe_name,
            "mode": payload["mode"],
            "units": payload["units"],
            "grid_count": len(grids_out),
            "parameters": payload["parameters"],
            "grids": grids_out,
            "body_returned": False,
        },
        "report": make_report(
            status="ok" if grids_out else "blocked",
            warnings=warnings,
            message=f"Computed annual metrics for {len(grids_out)} grid(s)." if grids_out else "No matching sensor grids.",
        ),
        "run_target": record["target"],
    }
    if save_report and grids_out:
        target, receipt = _save_report(
            garden_root=root,
            identifier=result_identifier(
                record["run_id"], "annual_postprocess", payload["mode"], payload["parameters"],
                hoys, occ_schedule, dynamic_schedule, include_values,
            ),
            payload=payload,
            target_type="radiance_annual_postprocess_report",
        )
        result["target"] = target
        result["persistence_receipt"] = receipt
        result["summary_view"]["target"] = target
    return result


def export_daylight_control_schedules(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    run_id: str | None = None,
    grid_filter: str = "*",
    schedule: Any = None,
    dynamic_schedule: Any = None,
    ill_setpoint: float = 300.0,
    min_power_in: float = 0.3,
    min_light_out: float = 0.2,
    off_at_min: bool = False,
    identifier_prefix: str | None = None,
    persist_to_garden: bool = True,
) -> dict[str, Any]:
    """Generate 8760 electric-lighting dimming schedules from annual daylight results and persist for EnergyPlus."""
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    record = _run_record(root, run_target=run_target, run_id=run_id)
    _validate_run_target_garden(record, manifest)
    _require_completed(record)
    results_folder = _resolve_results_folder_for_annual(root, record)

    pp = _import_postprocess()
    base_sch = materialize_schedule_values(garden_root_path=root, schedule=schedule)
    states = _load_dynamic_schedule_arg(pp, garden_root=root, dynamic_schedule=dynamic_schedule)
    ad = pp["AnnualDaylight"](str(results_folder), schedule=base_sch)
    schedules_arrays, grids_info = ad.daylight_control_schedules(
        states=states,
        grids_filter=grid_filter,
        base_schedule=base_sch,
        ill_setpoint=float(ill_setpoint),
        min_power_in=float(min_power_in),
        min_light_out=float(min_light_out),
        off_at_min=bool(off_at_min),
    )

    from honeybee_energy.lib.scheduletypelimits import fractional
    from honeybee_energy.schedule.fixedinterval import ScheduleFixedInterval

    prefix = slugify_name(identifier_prefix or f"{record.get('run_id')}_dimming")
    schedule_entries: list[dict[str, Any]] = []
    schedule_targets: list[dict[str, Any]] = []
    sch_dir = root / "artifacts" / "radiance" / "schedules"
    sch_dir.mkdir(parents=True, exist_ok=True)

    for arr, ginfo in zip(schedules_arrays, grids_info):
        grid_name = str(ginfo.get("name") or ginfo.get("full_id") or "grid")
        values = [round(float(v), 6) for v in arr.tolist()]
        sch_id = slugify_name(f"{prefix}_{grid_name}")
        csv_path = sch_dir / f"{sch_id}.csv"
        csv_path.write_text("\n".join(str(v) for v in values) + "\n", encoding="utf-8")
        csv_rel = to_posix_relative(csv_path, root)

        entry: dict[str, Any] = {
            "grid_identifier": grid_name,
            "schedule_identifier": sch_id,
            "value_count": len(values),
            "min": min(values) if values else None,
            "max": max(values) if values else None,
            "mean": round(mean(values), 6) if values else None,
            "csv_path": csv_rel,
        }
        if persist_to_garden:
            sch_obj = ScheduleFixedInterval(
                sch_id,
                values,
                schedule_type_limit=fractional,
                timestep=1,
            )
            saved = save_garden_properties_library_object(
                garden_root=str(root),
                domain="honeybee_energy",
                object_family="schedule",
                object_dict=sch_obj.to_dict(),
            )
            entry["target"] = saved["target"]
            entry["persistence_receipt"] = saved["persistence_receipt"]
            schedule_targets.append(saved["target"])
        schedule_entries.append(entry)

    return {
        "target": schedule_targets[0] if schedule_targets else None,
        "schedule_targets": schedule_targets,
        "schedules": schedule_entries,
        "summary_view": {
            "garden_target": manifest.target(),
            "run_id": record.get("run_id"),
            "ill_setpoint": float(ill_setpoint),
            "min_power_in": float(min_power_in),
            "min_light_out": float(min_light_out),
            "off_at_min": bool(off_at_min),
            "schedule_count": len(schedule_entries),
            "schedule_identifiers": [e["schedule_identifier"] for e in schedule_entries],
            "ready_for": "EnergyPlus ScheduleFixedInterval / EP_Create_Program_Type",
        },
        "report": make_report(
            status="ok",
            message=f"Generated {len(schedule_entries)} 8760 daylight control dimming schedule(s).",
        ),
    }


def generate_radiance_dynamic_schedule(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    run_id: str | None = None,
    mode: str = "sensor_maximum",
    grid_filter: str = "*",
    sensor_index: dict[str, list[int]] | None = None,
    maximum: float = 3000.0,
    shade_transmittance: float | dict[str, float] = 0.05,
    use_states: bool = False,
    res_type: str = "total",
) -> dict[str, Any]:
    """Generate dynamic aperture group blind state schedules (sensor_maximum, ies_lm_83, or leed)."""
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    record = _run_record(root, run_target=run_target, run_id=run_id)
    _validate_run_target_garden(record, manifest)
    _require_completed(record)
    results_folder = _resolve_results_folder_for_annual(root, record)

    normalized_mode = mode.strip().lower().replace("-", "_")
    pp = _import_postprocess()
    ad = pp["AnnualDaylight"](str(results_folder))

    if normalized_mode == "sensor_maximum":
        eff_index = sensor_index
        if eff_index is None:
            eff_index = {
                str(ginfo["full_id"]): [0]
                for ginfo in ad._filter_grids(grids_filter=grid_filter)
            }
        dyn_sch = ad.dynamic_schedule_from_sensor_maximum(
            eff_index,
            grids_filter=grid_filter,
            maximum=float(maximum),
            res_type=res_type,
        )
        extra_meta: dict[str, Any] = {}
    elif normalized_mode in {"ies_lm_83", "lm_83", "lm", "leed"}:
        fn_key = "leed_states_schedule" if normalized_mode == "leed" else "lm_states_schedule"
        raw_sched, fail_to_comply, shd_trans_dict = pp[fn_key](
            ad,
            grids_filter=grid_filter,
            shade_transmittance=shade_transmittance,
            use_states=use_states,
        )
        if isinstance(raw_sched, pp["DynamicSchedule"]):
            dyn_sch = raw_sched
            dyn_payload = dyn_sch.to_dict()
        elif (
            isinstance(raw_sched, dict)
            and raw_sched
            and all(isinstance(v, dict) and "schedule" in v for v in raw_sched.values())
        ):
            dyn_sch = pp["DynamicSchedule"].from_dict(raw_sched)
            dyn_payload = dyn_sch.to_dict()
        else:
            dyn_payload = {
                "type": "TransmittanceScheduleMap",
                "transmittance_schedules": {
                    str(k): [float(v) for v in vals] for k, vals in (raw_sched or {}).items()
                },
            }
        safe_fail: dict[str, Any] = {}
        if isinstance(fail_to_comply, dict):
            for k, v in fail_to_comply.items():
                if hasattr(v, "tolist"):
                    safe_fail[str(k)] = v.tolist()
                elif isinstance(v, (list, tuple)):
                    safe_fail[str(k)] = [int(x) if isinstance(x, (bool, int)) or type(x).__name__.startswith("int") else float(x) for x in v]
                elif isinstance(v, bool):
                    safe_fail[str(k)] = bool(v)
                else:
                    try:
                        safe_fail[str(k)] = int(v)
                    except Exception:
                        safe_fail[str(k)] = str(v)
        safe_shd = {str(k): float(v) for k, v in (shd_trans_dict or {}).items()}
        extra_meta = {
            "fail_to_comply": safe_fail,
            "shade_transmittance": safe_shd,
            "use_states": bool(use_states),
        }
    else:
        raise ValueError("mode must be sensor_maximum, ies_lm_83, or leed.")

    if normalized_mode == "sensor_maximum":
        dyn_payload = dyn_sch.to_dict()

    out_dir = root / "artifacts" / "radiance" / "dynamic_schedules"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_id = slugify_name(f"{record.get('run_id')}_{normalized_mode}")
    out_path = out_dir / f"{safe_id}.json"
    out_path.write_text(json.dumps(dyn_payload, indent=2) + "\n", encoding="utf-8")
    rel_path = to_posix_relative(out_path, root)
    target = {
        "target_type": "radiance_dynamic_schedule",
        "domain": "honeybee_radiance",
        "garden_id": manifest.garden_id,
        "identifier": safe_id,
        "path": rel_path,
    }
    if dyn_payload.get("type") == "TransmittanceScheduleMap" or isinstance(
        dyn_payload.get("transmittance_schedules"), dict
    ):
        group_ids = [str(k) for k in (dyn_payload.get("transmittance_schedules") or {}).keys()]
    elif isinstance(dyn_payload.get("aperture_group_schedules"), list):
        group_ids = [
            str(item.get("group_identifier") or item.get("identifier"))
            for item in dyn_payload["aperture_group_schedules"]
            if isinstance(item, dict)
        ]
    else:
        group_ids = [
            str(k)
            for k, v in dyn_payload.items()
            if isinstance(v, dict) and "schedule" in v
        ]
    return {
        "target": target,
        "dynamic_schedule_target": target,
        "persistence_receipt": make_artifact_receipt(
            status="persisted",
            garden_id=manifest.garden_id,
            artifact_type="radiance_dynamic_schedule",
            artifact_path=rel_path,
            absolute_path=str(out_path),
            source={"run_id": record.get("run_id"), "mode": normalized_mode},
        ),
        "summary_view": {
            "garden_target": manifest.target(),
            "target": target,
            "run_id": record.get("run_id"),
            "mode": normalized_mode,
            "group_count": len(group_ids),
            "group_identifiers": group_ids,
            **extra_meta,
        },
        "report": make_report(
            status="ok",
            message=f"Generated Radiance dynamic schedule ({normalized_mode}) with {len(group_ids)} group(s).",
        ),
    }


def summarize_comfort_map_metrics(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    run_id: str | None = None,
    save_report: bool = True,
    include_values: bool = False,
) -> dict[str, Any]:
    """Summarize TCP, HSP, CSP, and thermal condition outputs from completed comfort-map runs."""
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    record = _run_record(root, run_target=run_target, run_id=run_id)
    _validate_run_target_garden(record, manifest)
    _require_completed(record)

    metrics_found: dict[str, Any] = {}
    for metric_name in (
        "tcp",
        "hsp",
        "csp",
        "temperature",
        "condition",
        "category",
        "pmv",
        "utci",
        "degrees-from-neutral",
    ):
        folder = _existing_output_root(root, record, metric_name)
        if folder is None or not folder.is_dir():
            continue
        files = sorted(
            item
            for item in folder.rglob("*")
            if item.is_file() and item.suffix.lower() in {".csv", ".res", ".txt"}
            and item.name not in {"grids_info.json", "vis_metadata.json"}
        )
        if not files:
            continue
        per_grid: dict[str, Any] = {}
        combined: list[float] = []
        for file_path in files:
            vals = _read_numbers(file_path)
            if not vals:
                continue
            combined.extend(vals)
            per_grid[file_path.stem] = _numeric_stats(vals, include_values=include_values)
        if per_grid:
            metrics_found[metric_name.replace("-", "_")] = {
                "overall": _numeric_stats(combined, include_values=False),
                "grids": per_grid,
            }

    payload = {
        "target_type": "radiance_comfort_report",
        "run_id": record.get("run_id"),
        "recipe": record.get("recipe"),
        "metrics": metrics_found,
    }
    result: dict[str, Any] = {
        "summary_view": {
            "garden_target": manifest.target(),
            "run_id": record.get("run_id"),
            "recipe": record.get("recipe"),
            "metrics": metrics_found,
            "body_returned": False,
        },
        "report": make_report(
            status="ok" if metrics_found else "blocked",
            message=(
                f"Summarized comfort-map outputs ({', '.join(metrics_found)})."
                if metrics_found
                else "No comfort-map output CSV/result files were found."
            ),
        ),
    }
    if save_report and metrics_found:
        target, receipt = _save_report(
            garden_root=root,
            identifier=f"{record.get('run_id')}_comfort_map",
            payload=payload,
            target_type="radiance_comfort_report",
        )
        result["target"] = target
        result["persistence_receipt"] = receipt
        result["summary_view"]["target"] = target
    return result


def list_radiance_run_all_outputs(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """List raw outputs, grid result folders, and HDR images for a completed Radiance run."""
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    record = _run_record(root, run_target=run_target, run_id=run_id)
    _validate_run_target_garden(record, manifest)
    _require_completed(record)

    grid_results = list_radiance_grid_results(
        garden_root=garden_root,
        run_target=run_target,
        run_id=run_id,
    )
    hdr_images: list[dict[str, Any]] = []
    if record.get("recipe") == "point-in-time-view":
        hdr_res = list_radiance_hdr_images(
            garden_root=garden_root,
            run_target=run_target,
            run_id=run_id,
        )
        hdr_images = hdr_res.get("hdr_images") or []
    outputs = list(record.get("outputs") or [])
    return {
        "outputs": outputs,
        "grid_results": grid_results.get("grids") or [],
        "hdr_images": hdr_images,
        "summary_view": {
            "garden_target": manifest.target(),
            "run_id": record.get("run_id"),
            "recipe": record.get("recipe"),
            "output_count": len(outputs),
            "grid_folder_count": len(grid_results.get("grids") or []),
            "hdr_image_count": len(hdr_images),
        },
        "report": make_report(
            status="ok",
            message=(
                f"Listed {len(outputs)} output(s), {len(grid_results.get('grids') or [])} "
                f"grid folder(s), and {len(hdr_images)} HDR image(s)."
            ),
        ),
    }


def _raw_sun_up_hours(results_folder: Path) -> list[float]:
    """Read exact floating-point sun-up HOYs from sun-up-hours.txt without integer truncation."""
    suh_path = resolve_contained_path(results_folder, "sun-up-hours.txt", label="Sun-up hours")
    if not suh_path.is_file():
        return []
    return _read_numbers(suh_path)


def _time_basis_metadata(
    *,
    timestep: int,
    raw_sun_up_hours: list[float],
    sdk_sun_up_hours: list[float | int],
) -> dict[str, Any]:
    raw_first = float(raw_sun_up_hours[0]) if raw_sun_up_hours else None
    sdk_first = float(sdk_sun_up_hours[0]) if sdk_sun_up_hours else None
    raw_last = float(raw_sun_up_hours[-1]) if raw_sun_up_hours else None
    sdk_last = float(sdk_sun_up_hours[-1]) if sdk_sun_up_hours else None
    has_half_hour_offset = bool(
        raw_first is not None and sdk_first is not None and abs(raw_first - sdk_first) > 1e-6
    )
    return {
        "timestep": int(timestep),
        "raw_sun_up_hour_count": len(raw_sun_up_hours),
        "sdk_sun_up_hour_count": len(sdk_sun_up_hours),
        "raw_first_hoy": raw_first,
        "sdk_first_hoy": sdk_first,
        "raw_last_hoy": raw_last,
        "sdk_last_hoy": sdk_last,
        "has_half_hour_offset": has_half_hour_offset,
    }


def _resolve_sun_up_hour_index(
    *,
    raw_sun_up_hours: list[float],
    sdk_sun_up_hours: list[float | int],
    hoy: float,
    tolerance: float = 1e-6,
) -> tuple[int | None, dict[str, Any]]:
    """Map a requested HOY to its 0-based sun-up-hour column index.

    Explicitly avoids the upstream honeybee-radiance-postprocess ``if idx:`` bug
    (where column 0 was treated as falsy and replaced with zeros) and reconciles
    raw half-hour HOYs (e.g. 7.5 in sun-up-hours.txt) with SDK integer-hour HOYs
    (e.g. 7.0 when timestep == 1).
    """
    target = float(hoy)
    if not isfinite(target):
        raise ValueError(f"hoy must be a finite number; received {hoy!r}.")
    for idx, raw_val in enumerate(raw_sun_up_hours):
        if abs(float(raw_val) - target) <= tolerance:
            sdk_val = float(sdk_sun_up_hours[idx]) if idx < len(sdk_sun_up_hours) else float(raw_val)
            return idx, {
                "requested_hoy": target,
                "resolved_raw_hoy": float(raw_val),
                "resolved_sdk_hoy": sdk_val,
                "column_index": idx,
                "is_sun_up": True,
                "matched_time_basis": "raw_sun_up_hours",
            }
    for idx, sdk_val in enumerate(sdk_sun_up_hours):
        if abs(float(sdk_val) - target) <= tolerance:
            raw_val = float(raw_sun_up_hours[idx]) if idx < len(raw_sun_up_hours) else float(sdk_val)
            return idx, {
                "requested_hoy": target,
                "resolved_raw_hoy": raw_val,
                "resolved_sdk_hoy": float(sdk_val),
                "column_index": idx,
                "is_sun_up": True,
                "matched_time_basis": "sdk_hourly",
            }
    return None, {
        "requested_hoy": target,
        "resolved_raw_hoy": None,
        "resolved_sdk_hoy": None,
        "column_index": None,
        "is_sun_up": False,
        "matched_time_basis": "sun_down",
    }


def _normalize_hoys_for_sdk(
    hoys: list[float] | None,
    raw_sun_up_hours: list[float],
    sdk_sun_up_hours: list[float | int],
    *,
    tolerance: float = 1e-6,
) -> list[float] | None:
    """Translate raw sun-up-hours.txt timestamps (e.g. 7.5) to SDK HOYs (e.g. 7) when needed."""
    if not hoys:
        return None
    normalized: list[float] = []
    for h in hoys:
        val = float(h)
        matched = val
        for idx, raw_val in enumerate(raw_sun_up_hours):
            if abs(float(raw_val) - val) <= tolerance and idx < len(sdk_sun_up_hours):
                matched = float(sdk_sun_up_hours[idx])
                break
        normalized.append(matched)
    return normalized


def _resolve_sensor_index_selection(
    grids_info: list[dict[str, Any]],
    sensor_index: dict[str, list[int]] | list[int] | None,
) -> dict[str, list[int]]:
    """Normalize and bounds-check sensor_index across matched grids."""
    selection: dict[str, list[int]] = {}
    if isinstance(sensor_index, dict):
        matched_keys: set[str] = set()
        for ginfo in grids_info:
            full_id = str(ginfo.get("full_id") or ginfo.get("name"))
            short_name = str(ginfo.get("name") or full_id)
            count = int(ginfo["count"])
            raw_indices = None
            if full_id in sensor_index:
                raw_indices = sensor_index[full_id]
                matched_keys.add(full_id)
            elif short_name in sensor_index:
                raw_indices = sensor_index[short_name]
                matched_keys.add(short_name)
            if raw_indices is None:
                continue
            indices = [int(i) for i in raw_indices]
            for idx in indices:
                if idx < 0 or idx >= count:
                    raise ValueError(
                        f"Sensor index {idx} out of range for grid {full_id!r} (sensor_count={count})."
                    )
            selection[full_id] = indices
        unknown_grids = sorted(set(sensor_index.keys()) - matched_keys)
        if unknown_grids and not selection:
            available = [str(g.get("full_id") or g.get("name")) for g in grids_info]
            raise ValueError(
                f"sensor_index referenced unknown grid(s): {', '.join(unknown_grids)}. "
                f"Matched grids: {', '.join(available)}."
            )
        return selection

    for ginfo in grids_info:
        full_id = str(ginfo.get("full_id") or ginfo.get("name"))
        count = int(ginfo["count"])
        if sensor_index is None:
            selection[full_id] = list(range(count))
        else:
            indices = [int(i) for i in sensor_index]
            for idx in indices:
                if idx < 0 or idx >= count:
                    raise ValueError(
                        f"Sensor index {idx} out of range for grid {full_id!r} (sensor_count={count})."
                    )
            selection[full_id] = indices
    return selection


def _collection_series_summary(
    collection: Any,
    *,
    include_values: bool,
    sun_up_mask: list[int] | None = None,
) -> dict[str, Any]:
    vals = [float(v) for v in collection.values]
    nonzero = [v for v in vals if v != 0.0]
    sun_up_vals = (
        [vals[i] for i in sun_up_mask if 0 <= i < len(vals)]
        if sun_up_mask is not None
        else nonzero
    )
    entry: dict[str, Any] = {
        "value_count": len(vals),
        "nonzero_count": len(nonzero),
        "min": min(vals) if vals else None,
        "max": max(vals) if vals else None,
        "mean": float(mean(vals)) if vals else None,
        "median": float(median(vals)) if vals else None,
        "sun_up_mean": float(mean(sun_up_vals)) if sun_up_vals else None,
        "unit": str(collection.header.unit),
        "datatype": str(collection.header.data_type.name),
        "timestep": int(collection.header.analysis_period.timestep),
    }
    if include_values:
        entry["values"] = vals
    return entry


def _load_static_irradiance_grids(
    root: Path,
    record: dict[str, Any],
    folder: Path,
    grid_filter: str,
    res_type: str,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[float], list[int], int]:
    """Load static .ill annual irradiance matrices alongside grid and time metadata."""
    from honeybee_radiance_postprocess.reader import ascii_to_array

    target_folder = folder
    if res_type == "direct":
        direct = _existing_output_root(root, record, "results-direct")
        if direct is None:
            raise ValueError("This irradiance run does not contain direct results.")
        target_folder = direct
    timestep_path = resolve_contained_path(target_folder, "timestep.txt")
    timestep = int(timestep_path.read_text(encoding="utf-8")) if timestep_path.is_file() else 1
    study = resolve_contained_path(target_folder, "study_info.json")
    if study.is_file():
        metadata = json.loads(study.read_text(encoding="utf-8"))
        timestep = int(metadata.get("timestep", timestep))
    raw_suh = _raw_sun_up_hours(target_folder)
    if not raw_suh or timestep <= 0:
        raise ValueError("Annual irradiance requires sun-up hours and a positive timestep.")
    sdk_suh = [int(h) for h in raw_suh] if timestep == 1 else list(raw_suh)
    grids_info: list[dict[str, Any]] = []
    arrays: dict[str, Any] = {}
    for gid, path, count in grid_files(target_folder, grid_filter, suffixes={".ill"}):
        with path.open("rb") as stream:
            header = stream.read(10).startswith(b"#?RADIANCE")
        arr = ascii_to_array(str(path)) if header else ascii_to_array(str(path), count, len(raw_suh), 1)
        if arr.shape != (count, len(raw_suh)):
            raise ValueError(f"Grid {gid!r} does not match the recorded sensors and sun-up hours.")
        grids_info.append({"full_id": gid, "name": gid, "count": count})
        arrays[gid] = arr
    return grids_info, arrays, raw_suh, sdk_suh, timestep


def extract_annual_sensor_timeseries(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    run_id: str | None = None,
    grid_filter: str = "*",
    sensor_index: dict[str, list[int]] | list[int] | None = None,
    dynamic_schedule: Any = None,
    res_type: str = "total",
    mode: str = "auto",
    save_data_collections: bool = False,
    save_report: bool = True,
    include_values: bool = False,
) -> dict[str, Any]:
    """Extract 8760 (or timestep-scaled) hourly lux/irradiance time series for specified sensors."""
    if res_type not in {"total", "direct"}:
        raise ValueError("res_type must be 'total' or 'direct'.")
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    record = _run_record(root, run_target=run_target, run_id=run_id)
    _validate_run_target_garden(record, manifest)
    _require_completed(record)
    results_folder = _resolve_results_folder_for_annual(root, record)

    pp = _import_postprocess()
    states = _load_dynamic_schedule_arg(pp, garden_root=root, dynamic_schedule=dynamic_schedule)
    recipe_name = str(record.get("recipe") or "")
    use_irradiance = mode == "irradiance" or (mode == "auto" and "irradiance" in recipe_name)
    is_static_ill = use_irradiance and any(results_folder.rglob("*.ill"))

    saved_dc_targets: list[dict[str, Any]] = []
    grids_out: dict[str, Any] = {}
    if save_data_collections:
        from garden.data_collection import save_data_collection

    if is_static_ill:
        if states is not None:
            raise ValueError("Static irradiance matrices do not support dynamic_schedule.")
        from ladybug.analysisperiod import AnalysisPeriod
        from ladybug.datacollection import HourlyContinuousCollection
        from ladybug.datatype.energyflux import Irradiance
        from ladybug.header import Header

        grids_info, arrays, raw_suh, sdk_suh, timestep = _load_static_irradiance_grids(
            root, record, results_folder, grid_filter, res_type
        )
        selection = _resolve_sensor_index_selection(grids_info, sensor_index)
        time_basis = _time_basis_metadata(
            timestep=timestep, raw_sun_up_hours=raw_suh, sdk_sun_up_hours=sdk_suh
        )
        ap = AnalysisPeriod(timestep=timestep)
        sun_up_positions = [int(h) for h in sdk_suh] if timestep == 1 else None
        unit = "W/m2"
        for ginfo in grids_info:
            gid = str(ginfo["full_id"])
            indices = selection.get(gid)
            if not indices:
                continue
            arr = arrays[gid]
            sensors_out: list[dict[str, Any]] = []
            for idx in indices:
                annual_arr = pp["Results"].values_to_annual(sdk_suh, arr[idx, :], timestep)
                header = Header(Irradiance(), unit, ap)
                header.metadata["sensor grid"] = gid
                header.metadata["sensor index"] = idx
                dc = HourlyContinuousCollection(header, annual_arr.tolist())
                entry = {
                    "sensor_index": idx,
                    **_collection_series_summary(
                        dc, include_values=include_values, sun_up_mask=sun_up_positions
                    ),
                }
                if save_data_collections:
                    dc_id = result_identifier(
                        str(record["run_id"]), f"sensor_{gid}_{idx}_{res_type}"
                    )
                    saved = save_data_collection(
                        garden_root=root,
                        data_collection=dc,
                        identifier=dc_id,
                        source={
                            "run_id": record["run_id"],
                            "grid_id": gid,
                            "sensor_index": idx,
                            "res_type": res_type,
                        },
                    )
                    entry["data_collection_target"] = saved["target"]
                    saved_dc_targets.append(saved["target"])
                sensors_out.append(entry)
            grids_out[gid] = {
                "sensor_count": int(ginfo["count"]),
                "extracted_sensor_count": len(sensors_out),
                "sensors": sensors_out,
            }
    else:
        results_cls = pp["AnnualIrradiance"] if use_irradiance else pp["AnnualDaylight"]
        results_obj = results_cls(str(results_folder))
        raw_suh = _raw_sun_up_hours(results_folder)
        sdk_suh = list(results_obj.sun_up_hours)
        time_basis = _time_basis_metadata(
            timestep=int(results_obj.timestep),
            raw_sun_up_hours=raw_suh,
            sdk_sun_up_hours=sdk_suh,
        )
        matched_grids = results_obj._filter_grids(grids_filter=grid_filter)
        selection = _resolve_sensor_index_selection(matched_grids, sensor_index)
        active_grid_ids = set(selection.keys())
        unit = str(results_obj.unit)
        sun_up_positions = list(results_obj.sun_up_hours_mask)

        if active_grid_ids:
            # Filter to grids that have requested sensor indices so Results.annual_data does not KeyError.
            sub_selection = {gid: idxs for gid, idxs in selection.items() if idxs}
            for ginfo in matched_grids:
                gid = str(ginfo["full_id"])
                indices = sub_selection.get(gid)
                if not indices:
                    continue
                collections_nested, _, _ = results_obj.annual_data(
                    states=states,
                    grids_filter=gid,
                    sensor_index={gid: indices},
                    res_type=res_type,
                )
                grid_collections = collections_nested[0] if collections_nested else []
                sensors_out = []
                for idx, dc in zip(indices, grid_collections, strict=True):
                    entry = {
                        "sensor_index": idx,
                        **_collection_series_summary(
                            dc, include_values=include_values, sun_up_mask=sun_up_positions
                        ),
                    }
                    if save_data_collections:
                        dc_id = result_identifier(
                            str(record["run_id"]), f"sensor_{gid}_{idx}_{res_type}"
                        )
                        saved = save_data_collection(
                            garden_root=root,
                            data_collection=dc,
                            identifier=dc_id,
                            source={
                                "run_id": record["run_id"],
                                "grid_id": gid,
                                "sensor_index": idx,
                                "res_type": res_type,
                            },
                        )
                        entry["data_collection_target"] = saved["target"]
                        saved_dc_targets.append(saved["target"])
                    sensors_out.append(entry)
                grids_out[gid] = {
                    "sensor_count": int(ginfo["count"]),
                    "extracted_sensor_count": len(sensors_out),
                    "sensors": sensors_out,
                }

    mode_label = "irradiance" if use_irradiance else "daylight"
    total_extracted = sum(g["extracted_sensor_count"] for g in grids_out.values())
    payload: dict[str, Any] = {
        "target_type": "radiance_annual_sensor_timeseries_report",
        "run_target": record["target"],
        "run_id": record.get("run_id"),
        "recipe": recipe_name,
        "mode": mode_label,
        "res_type": res_type,
        "unit": unit,
        "time_basis": time_basis,
        "grid_count": len(grids_out),
        "extracted_sensor_count": total_extracted,
        "grids": grids_out,
    }
    result: dict[str, Any] = {
        "run_target": record["target"],
        "summary_view": {
            **payload,
            "garden_target": manifest.target(),
            "body_returned": include_values,
        },
        "report": make_report(
            status="ok" if grids_out else "blocked",
            message=(
                f"Extracted annual time series for {total_extracted} sensor(s) across {len(grids_out)} grid(s)."
                if grids_out
                else "No matching sensor grids or sensor indices were selected."
            ),
        ),
    }
    if saved_dc_targets:
        result["data_collection_targets"] = saved_dc_targets
        result["summary_view"]["data_collection_targets"] = saved_dc_targets
    if save_report and grids_out:
        target, receipt = _save_report(
            garden_root=root,
            identifier=result_identifier(
                str(record["run_id"]),
                "annual_sensor_timeseries",
                mode_label,
                grid_filter,
                res_type,
                sensor_index,
                include_values,
            ),
            payload=payload,
            target_type=payload["target_type"],
        )
        result["target"] = target
        result["persistence_receipt"] = receipt
        result["summary_view"]["target"] = target
    return result


def compute_annual_radiance_statistics(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    run_id: str | None = None,
    axis: int = 1,
    grid_filter: str = "*",
    hoys: list[float] | None = None,
    hoy: float | None = None,
    dynamic_schedule: Any = None,
    res_type: str = "total",
    mode: str = "auto",
    save_data_collections: bool = False,
    save_report: bool = True,
    include_values: bool = False,
) -> dict[str, Any]:
    """Compute per-sensor (axis=1) or per-timestep (axis=0) annual statistics, or guarded point-in-time values.

    When ``hoy`` is provided, extracts sensor values for that specific hour of year
    while guarding against the upstream honeybee-radiance-postprocess index-0
    (first sun-up hour) and half-hour (e.g. 7.5 vs 7.0) mismatch bugs.
    """
    if res_type not in {"total", "direct"}:
        raise ValueError("res_type must be 'total' or 'direct'.")
    if hoy is None and axis not in {0, 1}:
        raise ValueError("axis must be 0 (per-timestep across sensors) or 1 (per-sensor over time).")

    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    record = _run_record(root, run_target=run_target, run_id=run_id)
    _validate_run_target_garden(record, manifest)
    _require_completed(record)
    results_folder = _resolve_results_folder_for_annual(root, record)

    pp = _import_postprocess()
    states = _load_dynamic_schedule_arg(pp, garden_root=root, dynamic_schedule=dynamic_schedule)
    recipe_name = str(record.get("recipe") or "")
    use_irradiance = mode == "irradiance" or (mode == "auto" and "irradiance" in recipe_name)
    is_static_ill = use_irradiance and any(results_folder.rglob("*.ill"))
    mode_label = "irradiance" if use_irradiance else "daylight"

    saved_dc_targets: list[dict[str, Any]] = []
    if save_data_collections:
        from garden.data_collection import save_data_collection

    import numpy as np

    # --- Guarded point-in-time mode (hoy is specified) ---
    if hoy is not None:
        grids_out: dict[str, Any] = {}
        if is_static_ill:
            if states is not None:
                raise ValueError("Static irradiance matrices do not support dynamic_schedule.")
            grids_info, arrays, raw_suh, sdk_suh, timestep = _load_static_irradiance_grids(
                root, record, results_folder, grid_filter, res_type
            )
            unit = "W/m2"
            time_basis = _time_basis_metadata(
                timestep=timestep, raw_sun_up_hours=raw_suh, sdk_sun_up_hours=sdk_suh
            )
            col_idx, pit_meta = _resolve_sun_up_hour_index(
                raw_sun_up_hours=raw_suh, sdk_sun_up_hours=sdk_suh, hoy=hoy
            )
            for ginfo in grids_info:
                gid = str(ginfo["full_id"])
                count = int(ginfo["count"])
                if col_idx is not None:
                    vals = [float(v) for v in arrays[gid][:, col_idx].tolist()]
                else:
                    vals = [0.0] * count
                grids_out[gid] = {
                    "sensor_count": count,
                    **_numeric_stats(vals, include_values=include_values),
                }
        else:
            results_cls = pp["AnnualIrradiance"] if use_irradiance else pp["AnnualDaylight"]
            results_obj = results_cls(str(results_folder))
            raw_suh = _raw_sun_up_hours(results_folder)
            sdk_suh = list(results_obj.sun_up_hours)
            unit = str(results_obj.unit)
            time_basis = _time_basis_metadata(
                timestep=int(results_obj.timestep),
                raw_sun_up_hours=raw_suh,
                sdk_sun_up_hours=sdk_suh,
            )
            col_idx, pit_meta = _resolve_sun_up_hour_index(
                raw_sun_up_hours=raw_suh, sdk_sun_up_hours=sdk_suh, hoy=hoy
            )
            for ginfo in results_obj._filter_grids(grids_filter=grid_filter):
                gid = str(ginfo["full_id"])
                count = int(ginfo["count"])
                # Explicit `is not None` check: never treat column 0 as falsy!
                if col_idx is not None:
                    arr = results_obj._array_from_states(ginfo, states=states, res_type=res_type)
                    vals = (
                        [float(v) for v in arr[:, col_idx].tolist()]
                        if np.any(arr)
                        else [0.0] * count
                    )
                else:
                    vals = [0.0] * count
                grids_out[gid] = {
                    "sensor_count": count,
                    **_numeric_stats(vals, include_values=include_values),
                }

        payload: dict[str, Any] = {
            "target_type": "radiance_point_in_time_report",
            "run_target": record["target"],
            "run_id": record.get("run_id"),
            "recipe": recipe_name,
            "mode": mode_label,
            "res_type": res_type,
            "unit": unit,
            "point_in_time": pit_meta,
            "time_basis": time_basis,
            "grid_count": len(grids_out),
            "grids": grids_out,
        }
        result: dict[str, Any] = {
            "run_target": record["target"],
            "summary_view": {
                **payload,
                "garden_target": manifest.target(),
                "body_returned": include_values,
            },
            "report": make_report(
                status="ok" if grids_out else "blocked",
                message=(
                    f"Extracted point-in-time values for HOY {pit_meta['requested_hoy']} "
                    f"({pit_meta['matched_time_basis']}, column_index={pit_meta['column_index']}) "
                    f"across {len(grids_out)} grid(s)."
                    if grids_out
                    else "No matching sensor grids."
                ),
            ),
        }
        if save_report and grids_out:
            target, receipt = _save_report(
                garden_root=root,
                identifier=result_identifier(
                    str(record["run_id"]),
                    "point_in_time",
                    mode_label,
                    grid_filter,
                    res_type,
                    hoy,
                    include_values,
                ),
                payload=payload,
                target_type=payload["target_type"],
            )
            result["target"] = target
            result["persistence_receipt"] = receipt
            result["summary_view"]["target"] = target
        return result

    # --- Annual statistics mode (axis == 0 or axis == 1) ---
    grids_out = {}
    if is_static_ill:
        if states is not None:
            raise ValueError("Static irradiance matrices do not support dynamic_schedule.")
        from honeybee_radiance_postprocess.metrics import (
            average_values_array2d,
            cumulative_values_array2d,
        )
        from honeybee_radiance_postprocess.util import hoys_mask
        from ladybug.analysisperiod import AnalysisPeriod
        from ladybug.datacollection import HourlyContinuousCollection
        from ladybug.datatype.energyflux import Irradiance
        from ladybug.header import Header

        grids_info, arrays, raw_suh, sdk_suh, timestep = _load_static_irradiance_grids(
            root, record, results_folder, grid_filter, res_type
        )
        time_basis = _time_basis_metadata(
            timestep=timestep, raw_sun_up_hours=raw_suh, sdk_sun_up_hours=sdk_suh
        )
        norm_hoys = _normalize_hoys_for_sdk(hoys, raw_suh, sdk_suh)
        mask = hoys_mask(sdk_suh, norm_hoys or [])
        ap = AnalysisPeriod(timestep=timestep)
        study_hours = list(ap.hoys)
        sun_down_hours = np.setdiff1d(study_hours, sdk_suh).tolist()
        unit = "W/m2"
        cum_unit = "kWh/m2"
        for ginfo in grids_info:
            gid = str(ginfo["full_id"])
            count = int(ginfo["count"])
            arr = arrays[gid]
            sliced = arr[:, mask] if mask is not None else arr
            full_length = (
                (len(study_hours) if not norm_hoys else len(norm_hoys))
                if axis == 1
                else count
            )
            avg_arr = average_values_array2d(sliced, full_length=full_length, axis=axis)
            if axis == 1:
                median_src = pp["Results"].pad_array_for_median(
                    sliced, norm_hoys or [], sun_down_hours, count
                )
            else:
                median_src = sliced
            med_arr = np.median(median_src, axis=axis)
            min_arr = np.amin(sliced, axis=axis)
            max_arr = np.amax(sliced, axis=axis)
            cum_arr = cumulative_values_array2d(sliced, timestep, 1000, axis=axis)
            if axis == 1:
                grids_out[gid] = {
                    "sensor_count": int(ginfo["count"]),
                    "average": _numeric_stats([float(v) for v in avg_arr.tolist()], include_values=include_values),
                    "median": _numeric_stats([float(v) for v in med_arr.tolist()], include_values=include_values),
                    "minimum": _numeric_stats([float(v) for v in min_arr.tolist()], include_values=include_values),
                    "maximum": _numeric_stats([float(v) for v in max_arr.tolist()], include_values=include_values),
                    "cumulative": _numeric_stats([float(v) for v in cum_arr.tolist()], include_values=include_values),
                }
            else:
                active_suh = np.array(sdk_suh)[mask].ravel() if mask is not None else np.array(sdk_suh)
                stat_entries: dict[str, Any] = {"sensor_count": int(ginfo["count"])}
                for stat_name, stat_arr in (
                    ("average", avg_arr),
                    ("median", med_arr),
                    ("minimum", min_arr),
                    ("maximum", max_arr),
                    ("cumulative", cum_arr),
                ):
                    annual_vals = pp["Results"].values_to_annual(active_suh, stat_arr, timestep)
                    hdr = Header(Irradiance(), unit, ap)
                    hdr.metadata["Sensor Grid"] = gid
                    hdr.metadata["Metric"] = stat_name.capitalize()
                    dc = HourlyContinuousCollection(hdr, annual_vals.tolist())
                    stat_entry = _collection_series_summary(
                        dc,
                        include_values=include_values,
                        sun_up_mask=[int(h) for h in active_suh] if timestep == 1 else None,
                    )
                    if save_data_collections:
                        dc_id = result_identifier(
                            str(record["run_id"]), f"stats_axis0_{gid}_{stat_name}_{res_type}"
                        )
                        saved = save_data_collection(
                            garden_root=root,
                            data_collection=dc,
                            identifier=dc_id,
                            source={
                                "run_id": record["run_id"],
                                "grid_id": gid,
                                "stat": stat_name,
                                "axis": 0,
                                "res_type": res_type,
                            },
                        )
                        stat_entry["data_collection_target"] = saved["target"]
                        saved_dc_targets.append(saved["target"])
                    stat_entries[stat_name] = stat_entry
                grids_out[gid] = stat_entries
    else:
        results_cls = pp["AnnualIrradiance"] if use_irradiance else pp["AnnualDaylight"]
        results_obj = results_cls(str(results_folder))
        raw_suh = _raw_sun_up_hours(results_folder)
        sdk_suh = list(results_obj.sun_up_hours)
        time_basis = _time_basis_metadata(
            timestep=int(results_obj.timestep),
            raw_sun_up_hours=raw_suh,
            sdk_sun_up_hours=sdk_suh,
        )
        norm_hoys = _normalize_hoys_for_sdk(hoys, raw_suh, sdk_suh)
        unit = str(results_obj.unit)
        cum_unit = "kWh/m2" if use_irradiance else f"{unit}-hr"
        avg_list, med_list, min_list, max_list, cum_list, grids_info = results_obj.annual_statistics(
            hoys=norm_hoys,
            states=states,
            grids_filter=grid_filter,
            res_type=res_type,
            axis=axis,
        )
        sun_up_positions = list(results_obj.sun_up_hours_mask)
        for idx, ginfo in enumerate(grids_info):
            gid = str(ginfo.get("full_id") or ginfo.get("name"))
            if axis == 1:
                grids_out[gid] = {
                    "sensor_count": int(ginfo["count"]),
                    "average": _numeric_stats([float(v) for v in avg_list[idx].tolist()], include_values=include_values),
                    "median": _numeric_stats([float(v) for v in med_list[idx].tolist()], include_values=include_values),
                    "minimum": _numeric_stats([float(v) for v in min_list[idx].tolist()], include_values=include_values),
                    "maximum": _numeric_stats([float(v) for v in max_list[idx].tolist()], include_values=include_values),
                    "cumulative": _numeric_stats([float(v) for v in cum_list[idx].tolist()], include_values=include_values),
                }
            else:
                stat_entries = {"sensor_count": int(ginfo["count"])}
                for stat_name, dc in (
                    ("average", avg_list[idx]),
                    ("median", med_list[idx]),
                    ("minimum", min_list[idx]),
                    ("maximum", max_list[idx]),
                    ("cumulative", cum_list[idx]),
                ):
                    stat_entry = _collection_series_summary(
                        dc,
                        include_values=include_values,
                        sun_up_mask=sun_up_positions,
                    )
                    if save_data_collections:
                        dc_id = result_identifier(
                            str(record["run_id"]), f"stats_axis0_{gid}_{stat_name}_{res_type}"
                        )
                        saved = save_data_collection(
                            garden_root=root,
                            data_collection=dc,
                            identifier=dc_id,
                            source={
                                "run_id": record["run_id"],
                                "grid_id": gid,
                                "stat": stat_name,
                                "axis": 0,
                                "res_type": res_type,
                            },
                        )
                        stat_entry["data_collection_target"] = saved["target"]
                        saved_dc_targets.append(saved["target"])
                    stat_entries[stat_name] = stat_entry
                grids_out[gid] = stat_entries

    units_map = {
        "average": unit,
        "median": unit,
        "minimum": unit,
        "maximum": unit,
        "cumulative": cum_unit,
    }
    payload = {
        "target_type": "radiance_annual_statistics_report",
        "run_target": record["target"],
        "run_id": record.get("run_id"),
        "recipe": recipe_name,
        "mode": mode_label,
        "res_type": res_type,
        "axis": axis,
        "axis_description": (
            "per_sensor_over_time" if axis == 1 else "per_timestep_across_sensors"
        ),
        "units": units_map,
        "hoys_count": len(hoys) if hoys else None,
        "time_basis": time_basis,
        "grid_count": len(grids_out),
        "grids": grids_out,
    }
    result = {
        "run_target": record["target"],
        "summary_view": {
            **payload,
            "garden_target": manifest.target(),
            "body_returned": include_values,
        },
        "report": make_report(
            status="ok" if grids_out else "blocked",
            message=(
                f"Computed annual statistics (axis={axis}) for {len(grids_out)} grid(s)."
                if grids_out
                else "No matching sensor grids."
            ),
        ),
    }
    if saved_dc_targets:
        result["data_collection_targets"] = saved_dc_targets
        result["summary_view"]["data_collection_targets"] = saved_dc_targets
    if save_report and grids_out:
        target, receipt = _save_report(
            garden_root=root,
            identifier=result_identifier(
                str(record["run_id"]),
                f"annual_statistics_axis{axis}",
                mode_label,
                grid_filter,
                res_type,
                hoys,
                include_values,
            ),
            payload=payload,
            target_type=payload["target_type"],
        )
        result["target"] = target
        result["persistence_receipt"] = receipt
        result["summary_view"]["target"] = target
    return result
