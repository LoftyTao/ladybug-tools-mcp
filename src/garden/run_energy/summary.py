"""Intent-driven compact summaries for EnergyPlus run results."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from honeybee_energy.result.emissions import (
    emissions_from_sql,
    emissions_region,
    future_electricity_emissions,
)
from honeybee_energy.result.generation import (
    generation_data_from_sql,
    generation_summary_from_sql,
)
from honeybee_energy.result.loadbalance import LoadBalance
from ladybug.sql import SQLiteResult

from garden.manifest import GardenManifest
from garden.paths import to_posix_relative
from garden.run_energy.annual import (
    _absolute_output_path,
    _energy_run_result_evidence,
    _outputs_map,
    _ENERGY_RUNS,
)
from garden.run_energy.results import (
    _available_output_infos,
    _data_collections,
    _garden_root,
    _resolve_honeybee_model_for_run,
    _resolve_run_output_file,
    _sql_result,
)
from garden.run_energy.units import (
    eui_source_units,
    infer_unit_system_from_units,
    load_balance_area_unit,
    normalize_unit_system_preference,
    plan_conversion,
    resolve_eui_unit_system,
)
from garden.contracts import make_report

SUMMARY_KINDS = {
    "energy_use",
    "loads",
    "peaks",
    "sizing",
    "load_balance",
    "unmet_hours",
    "tabular",
    "emissions",
    "generation",
    "zsz",
    "rdd",
    "osw",
}
_PERIODS = {
    "annual": "annual",
    "year": "annual",
    "yearly": "annual",
    "monthly": "monthly",
    "month": "monthly",
}
_LOAD_CATEGORIES = ("heating", "cooling", "lighting", "equipment", "dhw")
# Prioritized non-overlapping output variable allowlists per end-use sub-source
# so Ideal Loads supply vs zone, sensible vs total, and lights/equipment electricity
# vs thermal gains are never double-counted.
_LOAD_ALLOWLISTS: dict[str, tuple[tuple[str, ...], ...]] = {
    "heating": (
        (
            "Zone Ideal Loads Supply Air Total Heating Energy",
            "Zone Ideal Loads Zone Total Heating Energy",
            "Zone Ideal Loads Supply Air Sensible Heating Energy",
            "Baseboard Total Heating Energy",
            "Heating Coil Heating Energy",
            "Heating Coil Electricity Energy",
            "Heating Coil NaturalGas Energy",
            "Boiler NaturalGas Energy",
            "Boiler Electricity Energy",
            "District Heating Water Energy",
        ),
    ),
    "cooling": (
        (
            "Zone Ideal Loads Supply Air Total Cooling Energy",
            "Zone Ideal Loads Zone Total Cooling Energy",
            "Zone Ideal Loads Supply Air Sensible Cooling Energy",
            "Cooling Coil Total Cooling Energy",
            "Cooling Coil Electricity Energy",
            "Chiller Electricity Energy",
            "District Cooling Water Energy",
        ),
    ),
    "lighting": (
        (
            "Zone Lights Electricity Energy",
            "Zone Lights Electric Energy",
            "Zone Lights Total Heating Energy",
        ),
    ),
    "equipment": (
        (
            "Zone Electric Equipment Electricity Energy",
            "Zone Electric Equipment Electric Energy",
            "Zone Electric Equipment Total Heating Energy",
        ),
        (
            "Zone Gas Equipment NaturalGas Energy",
            "Zone Gas Equipment Total Heating Energy",
        ),
        (
            "Zone Other Equipment Total Heating Energy",
        ),
    ),
    "dhw": (
        (
            "Water Use Equipment Heating Energy",
            "Water Use Equipment Zone Sensible Heat Gain Energy",
            "Water Heater Electricity Energy",
            "Water Heater NaturalGas Energy",
        ),
    ),
}
_LOAD_OUTPUTS = (
    "Zone Ideal Loads Supply Air Total Heating Energy",
    "Zone Ideal Loads Supply Air Total Cooling Energy",
    "Zone Lights Electricity Energy",
    "Zone Electric Equipment Electricity Energy",
    "Water Use Equipment Heating Energy",
)
_PEAK_RATE_CANDIDATES = {
    "heating": (
        "Zone Ideal Loads Supply Air Total Heating Rate",
        "Zone Ideal Loads Zone Total Heating Rate",
        "Zone Air System Sensible Heating Rate",
    ),
    "cooling": (
        "Zone Ideal Loads Supply Air Total Cooling Rate",
        "Zone Ideal Loads Zone Total Cooling Rate",
        "Zone Air System Sensible Cooling Rate",
    ),
}
_PEAK_ENERGY_CANDIDATES = {
    "heating": (
        "Zone Ideal Loads Supply Air Total Heating Energy",
        "Zone Ideal Loads Zone Total Heating Energy",
    ),
    "cooling": (
        "Zone Ideal Loads Supply Air Total Cooling Energy",
        "Zone Ideal Loads Zone Total Cooling Energy",
    ),
}
def _kind(value: str) -> str:
    result = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if result not in SUMMARY_KINDS:
        allowed = ", ".join(sorted(SUMMARY_KINDS))
        raise ValueError(f"summary_kind must be one of: {allowed}.")
    return result


def _period(value: str) -> str:
    result = str(value or "annual").strip().lower().replace("-", "_")
    if result not in _PERIODS:
        raise ValueError("period must be annual or monthly.")
    return _PERIODS[result]


def _scope_query(scope: str | dict[str, Any] | None) -> str | None:
    if scope is None:
        return None
    if isinstance(scope, str):
        return scope.strip() or None
    if isinstance(scope, dict):
        for key in ("zone", "identifier", "query", "name"):
            if scope.get(key):
                return str(scope[key]).strip()
    raise ValueError("scope must be a string, object with zone/identifier/query/name, or null.")


def _source(root: Path, record: dict[str, Any], file_name: str, output_name: str | None = None) -> dict[str, Any]:
    output = _outputs_map(record).get(file_name) or {}
    path = output.get("path")
    exists = bool(output.get("exists") and path)
    if path:
        candidate = (root / str(path)).resolve()
        try:
            candidate.relative_to(root)
            exists = exists and candidate.is_file()
        except ValueError:
            exists = False
    return {
        "name": output_name or file_name,
        "file_name": file_name,
        "output_name": output_name,
        "path": path,
        "exists": exists,
    }


def _dedupe_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    result = []
    for source in sources:
        key = (source.get("file_name"), source.get("output_name"), source.get("path"))
        if key not in seen:
            seen.add(key)
            result.append(source)
    return result


def _append_warning(warnings: list[str], warning: str | None) -> None:
    if warning and warning not in warnings:
        warnings.append(warning)


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _finite_numeric(collection: Any) -> tuple[list[float], int]:
    if isinstance(collection, (int, float)) and not isinstance(collection, bool):
        val = float(collection)
        return ([val], 0) if math.isfinite(val) else ([], 1)
    raw_values = list(getattr(collection, "values", []) or [])
    nums: list[float] = []
    missing = 0
    for value in raw_values:
        if _is_finite_number(value):
            nums.append(float(value))
        else:
            missing += 1
    return nums, missing


def _month_int(item: Any) -> int | None:
    if isinstance(item, int) and not isinstance(item, bool) and 1 <= item <= 12:
        return item
    month = getattr(item, "month", None)
    if isinstance(month, int) and not isinstance(month, bool) and 1 <= month <= 12:
        return month
    return None


def _monthly_by_month(collection: Any) -> tuple[dict[int, float], int]:
    if isinstance(collection, (int, float)) or isinstance(collection, bool):
        return {}, 0
    raw_values = list(getattr(collection, "values", []) or [])
    if not raw_values:
        return {}, 0

    if "monthly" in type(collection).__name__.lower():
        datetimes = list(getattr(collection, "datetimes", []) or [])
        months = [_month_int(dt) for dt in datetimes]
        if len(months) != len(raw_values) or any(m is None for m in months):
            header = getattr(collection, "header", None)
            ap = getattr(header, "analysis_period", None) if header is not None else None
            ap_months = [int(m) for m in (getattr(ap, "months_int", None) or ())]
            if len(ap_months) == len(raw_values):
                months = ap_months
            else:
                months = [index + 1 for index in range(len(raw_values))]
        totals: dict[int, float] = {}
        missing = 0
        for month, value in zip(months, raw_values):
            if month is None:
                continue
            if _is_finite_number(value):
                totals[month] = totals.get(month, 0.0) + float(value)
            else:
                missing += 1
        return totals, missing

    _, raw_missing = _finite_numeric(collection)
    if raw_missing == 0:
        method = getattr(collection, "total_monthly", None)
        if callable(method):
            monthly_coll = method()
            return _monthly_by_month(monthly_coll)

    datetimes = list(getattr(collection, "datetimes", []) or [])
    if len(datetimes) == len(raw_values):
        totals = {}
        missing = 0
        for dt, value in zip(datetimes, raw_values):
            month = _month_int(dt)
            if month is None:
                continue
            if _is_finite_number(value):
                totals[month] = totals.get(month, 0.0) + float(value)
            else:
                missing += 1
        return totals, missing

    return {}, raw_missing


def _collection_unit(collection: Any, fallback: str | None = None) -> str:
    header = getattr(collection, "header", None)
    unit = getattr(header, "unit", None) if header is not None else None
    if unit is not None and str(unit).strip():
        return str(unit).strip()
    if fallback is not None and str(fallback).strip():
        return str(fallback).strip()
    return "unknown"


def _collection_scope(collection: Any) -> str | None:
    metadata = dict(getattr(getattr(collection, "header", None), "metadata", {}) or {})
    for key in ("Zone", "zone", "Room", "room", "System", "system"):
        if metadata.get(key) is not None:
            return str(metadata[key])
    return None


def _in_scope(collection: Any, query: str | None) -> bool:
    if not query:
        return True
    metadata = dict(getattr(getattr(collection, "header", None), "metadata", {}) or {})
    if not metadata:
        return False
    return query.lower() in " ".join(map(str, metadata.values())).lower()


def _analysis_period_info(ap: Any) -> dict[str, Any] | None:
    st_month = getattr(ap, "st_month", None)
    st_day = getattr(ap, "st_day", None)
    end_month = getattr(ap, "end_month", None)
    end_day = getattr(ap, "end_day", None)
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (st_month, st_day, end_month, end_day)):
        return None
    months = [
        int(m)
        for m in (getattr(ap, "months_int", None) or ())
        if isinstance(m, int) and not isinstance(m, bool) and 1 <= m <= 12
    ]
    if not months and st_month <= end_month:
        months = list(range(st_month, end_month + 1))
    return {
        "label": str(ap),
        "start_month": st_month,
        "start_day": st_day,
        "end_month": end_month,
        "end_day": end_day,
        "start_date": f"{st_month:02d}-{st_day:02d}",
        "end_date": f"{end_month:02d}-{end_day:02d}",
        "is_annual": bool(getattr(ap, "is_annual", False)),
        "timestep": getattr(ap, "timestep", None),
        "months": months,
    }


def _is_design_day_period(ap_info: dict[str, Any], name: str | None) -> bool:
    single_day = (
        ap_info["start_month"] == ap_info["end_month"]
        and ap_info["start_day"] == ap_info["end_day"]
    )
    if not single_day:
        return False
    upper = str(name or "").upper()
    return any(token in upper for token in ("ANN CLG", "ANN HTG", "CONDNS", "DESIGN"))


def _build_time_range(
    period: str,
    *,
    sql: Any | None = None,
    collections: list[Any] | None = None,
    observed_months: list[int] | None = None,
    run_period_names: list[str] | None = None,
    prefer_non_design_periods: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "period": period,
        "requested_period": period,
    }
    names = list(run_period_names or ())
    if not names and sql is not None:
        names = [str(name) for name in (getattr(sql, "run_period_names", ()) or ()) if name]
    reporting_frequency = getattr(sql, "reporting_frequency", None) if sql is not None else None

    ap_infos: list[dict[str, Any]] = []
    seen_aps: set[tuple[Any, ...]] = set()
    for coll in collections or ():
        header = getattr(coll, "header", None)
        ap = getattr(header, "analysis_period", None) if header is not None else None
        if ap is None:
            continue
        info = _analysis_period_info(ap)
        if info is None:
            continue
        key = (
            info["start_month"],
            info["start_day"],
            info["end_month"],
            info["end_day"],
            info["is_annual"],
            info["timestep"],
        )
        if key not in seen_aps:
            seen_aps.add(key)
            ap_infos.append(info)

    if not ap_infos and sql is not None:
        raw_periods = list(getattr(sql, "run_periods", ()) or ())
        paired: list[tuple[dict[str, Any], str | None]] = []
        for idx, ap in enumerate(raw_periods):
            info = _analysis_period_info(ap)
            if info is None:
                continue
            rp_name = names[idx] if idx < len(names) else None
            paired.append((info, rp_name))
        if prefer_non_design_periods and paired:
            non_design = [
                info for info, rp_name in paired if not _is_design_day_period(info, rp_name)
            ]
            selected = non_design or [info for info, _ in paired]
        else:
            selected = [info for info, _ in paired]
        for info in selected:
            key = (
                info["start_month"],
                info["start_day"],
                info["end_month"],
                info["end_day"],
                info["is_annual"],
                info["timestep"],
            )
            if key not in seen_aps:
                seen_aps.add(key)
                ap_infos.append(info)

    cleaned_months = sorted(
        {
            int(m)
            for m in (observed_months or ())
            if isinstance(m, int) and not isinstance(m, bool) and 1 <= m <= 12
        }
    )

    if ap_infos:
        is_annual = any(info["is_annual"] for info in ap_infos)
        start_info = min(ap_infos, key=lambda info: (info["start_month"], info["start_day"]))
        end_info = max(ap_infos, key=lambda info: (info["end_month"], info["end_day"]))
        ap_months = sorted({month for info in ap_infos for month in info["months"]})
        actual_months = cleaned_months or ap_months
        result.update(
            {
                "actual_period": "annual" if is_annual else "partial",
                "coverage": "annual" if is_annual else "partial",
                "is_annual": is_annual,
                "is_partial": not is_annual,
                "start_date": start_info["start_date"],
                "end_date": end_info["end_date"],
                "start_month": start_info["start_month"],
                "start_day": start_info["start_day"],
                "end_month": end_info["end_month"],
                "end_day": end_info["end_day"],
                "months": actual_months,
                "analysis_periods": [info["label"] for info in ap_infos],
            }
        )
    elif cleaned_months:
        is_annual = cleaned_months == list(range(1, 13))
        result.update(
            {
                "actual_period": "annual" if is_annual else "partial",
                "coverage": "annual" if is_annual else "partial",
                "is_annual": is_annual,
                "is_partial": not is_annual,
                "months": cleaned_months,
            }
        )
    else:
        result.update(
            {
                "actual_period": "unknown",
                "coverage": "unavailable",
                "is_annual": None,
                "is_partial": None,
            }
        )
        if period == "monthly":
            result["months"] = []

    if names:
        result["run_period_names"] = names
    if reporting_frequency is not None:
        result["reporting_frequency"] = str(reporting_frequency)
    return result


def _time_range(period: str, names: list[str] | None = None) -> dict[str, Any]:
    return _build_time_range(period, run_period_names=names)


def _add_partial_period_warning(
    warnings: list[str],
    *,
    period: str,
    time_range: dict[str, Any],
    kind_label: str,
) -> None:
    if time_range.get("is_annual") is not False:
        return
    start_date = time_range.get("start_date")
    end_date = time_range.get("end_date")
    span = f"{start_date} to {end_date}" if start_date and end_date else "a partial period"
    if period == "annual":
        _append_warning(
            warnings,
            f"Requested annual {kind_label} summary, but recorded SQL data covers only {span} "
            "(non-annual run period); values reflect the observed period only.",
        )
    elif period == "monthly":
        months = time_range.get("months") or []
        _append_warning(
            warnings,
            f"Requested monthly {kind_label} summary, but recorded SQL data covers only {span} "
            f"(months {months}); only observed months are reported.",
        )


def _build_metric(
    *,
    name: str,
    raw_value: float | list[float],
    source_unit: str | None,
    unit_preference: str | None,
    period: str,
    aggregation: str,
    warnings: list[str],
    source_file: str | None = None,
    time_range: dict[str, Any] | None = None,
    missing_count: int = 0,
    ignore_mismatched_domain: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    plan = plan_conversion(
        source_unit,
        unit_preference,
        ignore_mismatched_domain=ignore_mismatched_domain,
    )
    _append_warning(warnings, plan.warning)
    if isinstance(raw_value, list):
        raw_clean: Any = [float(val) for val in raw_value]
        converted: Any = plan.convert_sequence(raw_clean)
    else:
        raw_clean = float(raw_value)
        converted = plan.convert_scalar(raw_clean)
    metric: dict[str, Any] = {
        "name": name,
        "value": converted,
        "unit": plan.target_unit,
        "raw_value": raw_clean,
        "source_unit": plan.source_unit,
        "period": period,
        "aggregation": aggregation,
        "conversion": plan.metadata(),
        "has_missing_values": missing_count > 0,
        "missing_count": missing_count,
    }
    if source_file is not None:
        metric["source_file"] = source_file
    if time_range is not None:
        metric["time_range"] = dict(time_range)
    if extra:
        metric.update(extra)
    return metric


def _context(root: Path, record: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = json.loads(_absolute_output_path(root, record, "eui").read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        payload = {}
    unit_system, unit_system_source, _ = resolve_eui_unit_system(record, payload if isinstance(payload, dict) else None)
    area_unit = eui_source_units(unit_system)["floor_area"]
    raw_area = payload.get("total_floor_area") if isinstance(payload, dict) else None
    floor_area_value = float(raw_area) if _is_finite_number(raw_area) else None
    floor_area_m2: float | None = None
    if floor_area_value is not None:
        if unit_system == "si":
            floor_area_m2 = floor_area_value
        elif unit_system == "ip":
            area_plan = plan_conversion("ft²", "m²")
            floor_area_m2 = area_plan.convert_scalar(floor_area_value)
    return {
        "cop": {"value": None, "applied": False, "reason": "COP was not inferred from result files."},
        "floor_area": floor_area_value,
        "floor_area_unit": area_unit if floor_area_value is not None else None,
        "floor_area_m2": floor_area_m2,
        "floor_area_source": "eui.json" if floor_area_value is not None else None,
        "unit_system": unit_system,
        "unit_system_source": unit_system_source,
        "multiplier": {"value": None, "applied": False, "reason": "No additional multiplier was applied to EnergyPlus results."},
    }


def _suggestion(kind: str, period: str) -> dict[str, Any]:
    if kind in {"peaks", "sizing", "zsz"}:
        arguments = {
            "mode": "output_request",
            "identifier": "energy_summary_peaks",
            "summary_reports": ["AllSummary"],
            "reporting_frequency": "Annual",
            "include_sqlite": True,
        }
        required = ["epluszsz.csv", "eplusout.sql"]
    elif kind in {"load_balance"}:
        arguments = {
            "mode": "output_request",
            "identifier": "energy_summary_load_balance",
            "presets": ["energy_balance", "gains_and_losses", "zone_energy_use", "surface_energy_flow"],
            "reporting_frequency": "Monthly" if period == "monthly" else "Hourly",
            "include_sqlite": True,
        }
        required = ["eplusout.sql", "Zone Ideal Loads Supply Air Total Heating Energy"]
    elif kind in {"unmet_hours"}:
        arguments = {
            "mode": "output_request",
            "identifier": "energy_summary_unmet_hours",
            "presets": ["unmet_hours"],
            "summary_reports": ["AllSummary"],
            "reporting_frequency": "Hourly",
            "include_sqlite": True,
        }
        required = ["eplusout.sql", "Zone Heating Setpoint Not Met Time", "Zone Cooling Setpoint Not Met Time"]
    elif kind in {"emissions", "generation", "tabular"}:
        arguments = {
            "mode": "output_request",
            "identifier": f"energy_summary_{kind}",
            "summary_reports": ["AllSummary"],
            "reporting_frequency": "Hourly",
            "include_sqlite": True,
        }
        required = ["eplusout.sql"]
    else:
        arguments = {
            "mode": "output_request",
            "identifier": f"energy_summary_{kind}",
            "presets": ["zone_energy_use"],
            "reporting_frequency": "Monthly" if period == "monthly" else "Annual",
            "include_sqlite": True,
        }
        required = list(_LOAD_OUTPUTS)
    return {
        "tool": "EP_Create_Simulation_Parameter",
        "arguments": arguments,
        "required_outputs": required,
        "next_run_argument": "output_request_target",
    }


def _result(
    *,
    manifest_target: dict[str, Any],
    run_target: dict[str, Any] | None,
    run_id: str,
    kind: str,
    period: str,
    scope: str | dict[str, Any] | None,
    metrics: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    aggregation: dict[str, Any],
    warnings: list[str],
    status: str = "ok",
    message: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    time_range = aggregation.pop("time_range", _time_range(period))
    units = sorted({str(metric["unit"]) for metric in metrics if metric.get("unit")})
    filters = {"scope": scope, "period": period}
    summary = {
        "garden_target": manifest_target,
        "run_id": run_id,
        "summary_kind": kind,
        "status": status,
        "period": period,
        "time_range": time_range,
        "filters": filters,
        "units": units,
        "metrics": metrics,
        "source_outputs": sources,
        "aggregation": aggregation,
        "warnings": warnings,
    }
    result: dict[str, Any] = {
        "run_target": run_target,
        "energy_run_target": run_target,
        "summary_kind": kind,
        "status": status,
        "run_id": run_id,
        "period": period,
        "time_range": time_range,
        "filters": filters,
        "units": units,
        "metrics": metrics,
        "source_outputs": sources,
        "aggregation": aggregation,
        "warnings": warnings,
        "summary_view": summary,
        "report": make_report(status=status, message=message or f"Energy {kind} summary returned for run {run_id}.", warnings=warnings),
    }
    if extra:
        result.update(extra)
        summary.update(extra)
    return result


def _blocked(
    *,
    root: Path,
    manifest_target: dict[str, Any],
    record: dict[str, Any],
    run_target: dict[str, Any] | None,
    run_id: str,
    kind: str,
    period: str,
    scope: str | dict[str, Any] | None,
    reason: str,
    required: list[str],
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    suggestion = _suggestion(kind, period)
    warning_list = [*(warnings or []), reason]
    available = [str(item["name"]) for item in record.get("outputs", []) if item.get("name") and item.get("exists")]
    blocker = {
        "status": "missing_result_support",
        "reason": reason,
        "run_status": record.get("status"),
        "required_outputs": required,
        "available_output_names": available,
        "output_request_suggestion": suggestion,
        "recommended_next_tools": ["EP_Create_Simulation_Parameter", "EP_Start_Simulation"],
        "no_implicit_rerun": True,
    }
    return _result(
        manifest_target=manifest_target,
        run_target=record.get("target") or run_target,
        run_id=run_id,
        kind=kind,
        period=period,
        scope=scope,
        metrics=[],
        sources=[_source(root, record, name) for name in ("eui", "sql", "zsz")],
        aggregation={"method": "not_available", "conversion": "not_available"},
        warnings=warning_list,
        status="blocked",
        message=reason,
        extra={"energy_blocker": blocker, "output_request_suggestion": suggestion},
    )


def _energy_use(
    *,
    root: Path,
    manifest_target: dict[str, Any],
    record: dict[str, Any],
    run_target: dict[str, Any] | None,
    run_id: str,
    period: str,
    scope: str | dict[str, Any] | None,
    unit_preference: str | None,
) -> dict[str, Any]:
    if period != "annual":
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="energy_use",
            period=period,
            scope=scope,
            reason="The energy_use summary is available only for annual EUI output.",
            required=["eui.json"],
        )
    try:
        payload = json.loads(_absolute_output_path(root, record, "eui").read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="energy_use",
            period=period,
            scope=scope,
            reason=f"Annual EUI output is unavailable: {exc}",
            required=["eui.json"],
        )
    if not isinstance(payload, dict) or not _is_finite_number(payload.get("eui")):
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="energy_use",
            period=period,
            scope=scope,
            reason="The annual EUI output has no numeric eui value.",
            required=["eui.json"],
        )

    warnings: list[str] = []
    if scope is not None:
        _append_warning(warnings, "The annual EUI output is whole-building; scope was recorded but not applied.")

    eui_source = _source(root, record, "eui")
    sql_source = _source(root, record, "sql")
    eui_file_rel = str(eui_source.get("path") or "eui.json")

    sql_obj: Any = None
    if sql_source["exists"] and sql_source.get("path"):
        try:
            sql_obj = SQLiteResult(str((root / str(sql_source["path"])).resolve()))
        except Exception as exc:
            _append_warning(warnings, f"Backing eplusout.sql could not be parsed for run-period verification: {exc}")

    time_range = _build_time_range(period, sql=sql_obj, prefer_non_design_periods=True)
    _add_partial_period_warning(warnings, period=period, time_range=time_range, kind_label="energy_use")

    unit_system, unit_system_source, unit_system_warning = resolve_eui_unit_system(record, payload)
    _append_warning(warnings, unit_system_warning)
    is_annual_eui = time_range.get("is_annual") is not False
    source_units = eui_source_units(unit_system, is_annual=is_annual_eui)

    metrics: list[dict[str, Any]] = []

    def add(
        name: str,
        value: Any,
        source_unit: str,
        metric_type: str,
        *,
        ignore_mismatched_domain: bool = False,
        **fields: Any,
    ) -> None:
        if not _is_finite_number(value):
            return
        metrics.append(
            _build_metric(
                name=name,
                raw_value=float(value),
                source_unit=source_unit,
                unit_preference=unit_preference,
                period=period,
                aggregation="read from eui.json",
                warnings=warnings,
                source_file=eui_file_rel,
                time_range=time_range,
                ignore_mismatched_domain=ignore_mismatched_domain,
                extra={
                    "source_output": "eui",
                    "metric_type": metric_type,
                    **fields,
                },
            )
        )

    add("eui", payload["eui"], source_units["eui"], "energy_use_intensity")
    add("total_energy", payload.get("total_energy"), source_units["total_energy"], "total_energy")
    add(
        "total_floor_area",
        payload.get("total_floor_area"),
        source_units["floor_area"],
        "floor_area",
        ignore_mismatched_domain=True,
    )
    end_uses = payload.get("end_uses") if isinstance(payload.get("end_uses"), dict) else {}
    for name, value in end_uses.items():
        add(
            str(name).lower().replace(" ", "_"),
            value,
            source_units["eui"],
            "end_use_energy_intensity",
            end_use=str(name),
        )

    summary_end_uses = {item["end_use"]: item["value"] for item in metrics if item.get("end_use")}
    total_energy_metric = next((item for item in metrics if item["name"] == "total_energy"), None)
    floor_area_metric = next((item for item in metrics if item["name"] == "total_floor_area"), None)

    evidence = dict(_energy_run_result_evidence(garden_root=root, run_id=run_id, record=record))
    sql_traceable = bool(sql_source["exists"])
    evidence["eui_readable"] = True
    evidence["sql_traceable"] = sql_traceable
    evidence["eui_exists"] = bool(eui_source["exists"])
    evidence["sql_exists"] = sql_traceable
    if not sql_traceable:
        evidence["final_answer_ready"] = False
        _append_warning(
            warnings,
            "eui.json is readable, but the backing eplusout.sql file is missing on disk; "
            "SQL traceability and simulated time range could not be verified.",
        )

    effective_unit_system = infer_unit_system_from_units([str(item["unit"]) for item in metrics])
    sources = _dedupe_sources([eui_source, sql_source])
    return _result(
        manifest_target=manifest_target,
        run_target=record.get("target") or run_target,
        run_id=run_id,
        kind="energy_use",
        period=period,
        scope=scope,
        metrics=metrics,
        sources=sources,
        aggregation={
            "method": "read",
            "conversion": (
                f"Resolved eui.json source unit system as {unit_system!r} ({unit_system_source}); "
                "applied unit_preference via upstream Ladybug unit definitions when compatible."
            ),
            "time_range": time_range,
        },
        warnings=warnings,
        extra={
            "eui": metrics[0]["value"],
            "eui_unit": metrics[0]["unit"],
            "end_uses": summary_end_uses,
            "total_energy": total_energy_metric["value"] if total_energy_metric is not None else None,
            "total_floor_area": floor_area_metric["value"] if floor_area_metric is not None else None,
            "total_floor_area_unit": floor_area_metric["unit"] if floor_area_metric is not None else None,
            "unit_system": effective_unit_system,
            "source_unit_system": unit_system,
            "unit_system_source": unit_system_source,
            "eui_readable": True,
            "sql_traceable": sql_traceable,
            "result_evidence": evidence,
            "final_answer_ready": evidence["final_answer_ready"],
            "interpretation": {
                **_context(root, record),
                "aggregation": "EUI and end-use values are read from eui.json with run-record unit resolution.",
            },
        },
    )


def _loads(
    *,
    root: Path,
    manifest_target: dict[str, Any],
    record: dict[str, Any],
    run_target: dict[str, Any] | None,
    run_id: str,
    period: str,
    scope: str | dict[str, Any] | None,
    unit_preference: str | None,
) -> dict[str, Any]:
    try:
        _, sql_path, sql, _ = _sql_result(garden_root=root, run_target=run_target, run_id=run_id)
    except (OSError, ValueError) as exc:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="loads",
            period=period,
            scope=scope,
            reason=f"Energy SQL is unavailable for load summarization: {exc}",
            required=list(_LOAD_OUTPUTS),
        )
    infos = _available_output_infos(
        available_outputs=list(getattr(sql, "available_outputs", []) or []),
        available_outputs_info=list(getattr(sql, "available_outputs_info", []) or []),
    )
    available_set = {str(name) for name in (getattr(sql, "available_outputs", ()) or ())}
    info_units = {
        str(item["output_name"]): str(item.get("unit"))
        for item in infos
        if item.get("output_name") and item.get("unit")
    }
    matched: dict[str, list[str]] = {category: [] for category in _LOAD_CATEGORIES}
    for category in _LOAD_CATEGORIES:
        for candidate_group in _LOAD_ALLOWLISTS[category]:
            selected_output = next((name for name in candidate_group if name in available_set), None)
            if selected_output is not None:
                matched[category].append(selected_output)

    query = _scope_query(scope)
    sql_file_rel = to_posix_relative(sql_path, root)
    metrics: list[dict[str, Any]] = []
    warnings: list[str] = []
    missing: list[str] = []
    sources = [_source(root, record, "sql") | {"path": sql_file_rel, "exists": True}]
    all_collections: list[Any] = []
    all_observed_months: set[int] = set()

    for category in _LOAD_CATEGORIES:
        series: list[tuple[str, Any, str | None, str]] = []
        for output_name in matched[category]:
            fallback_unit = info_units.get(output_name)
            for collection in _data_collections(sql, output_name, None):
                if _in_scope(collection, query):
                    series.append(
                        (
                            output_name,
                            collection,
                            _collection_scope(collection),
                            _collection_unit(collection, fallback_unit),
                        )
                    )
        if not series:
            missing.append(category)
            _append_warning(warnings, f"No existing SQL output supports the {category} load summary.")
            continue

        source_unit = next((unit for _, _, _, unit in series if unit and unit != "unknown"), "unknown")
        used_series: list[tuple[str, Any, str | None, str]] = []
        category_missing_count = 0

        if period == "annual":
            raw_total = 0.0
            valid_points = 0
            for output_name, collection, scope_label, coll_unit in series:
                nums, miss = _finite_numeric(collection)
                category_missing_count += miss
                if not nums:
                    continue
                if coll_unit != source_unit and source_unit != "unknown":
                    align_plan = plan_conversion(coll_unit, source_unit)
                    if align_plan.warning:
                        _append_warning(
                            warnings,
                            f"Skipped {output_name!r} for {category} load sum because unit {coll_unit!r} "
                            f"cannot align with {source_unit!r}.",
                        )
                        continue
                    nums = align_plan.convert_sequence(nums)
                raw_total += sum(nums)
                valid_points += len(nums)
                used_series.append((output_name, collection, scope_label, coll_unit))
            if valid_points == 0:
                missing.append(category)
                _append_warning(warnings, f"SQL outputs for {category} contain no finite numeric values.")
                continue
            raw_value: float | list[float] = raw_total
            ordered_months: list[int] = []
        else:
            totals_by_month: dict[int, float] = {}
            for output_name, collection, scope_label, coll_unit in series:
                month_map, miss = _monthly_by_month(collection)
                category_missing_count += miss
                if not month_map:
                    continue
                align_plan = (
                    plan_conversion(coll_unit, source_unit)
                    if coll_unit != source_unit and source_unit != "unknown"
                    else None
                )
                if align_plan is not None and align_plan.warning:
                    _append_warning(
                        warnings,
                        f"Skipped {output_name!r} for {category} monthly load sum because unit {coll_unit!r} "
                        f"cannot align with {source_unit!r}.",
                    )
                    continue
                for month_num, month_val in month_map.items():
                    aligned_val = align_plan.convert_scalar(month_val) if align_plan is not None else month_val
                    totals_by_month[month_num] = totals_by_month.get(month_num, 0.0) + aligned_val
                used_series.append((output_name, collection, scope_label, coll_unit))
            if not totals_by_month:
                missing.append(category)
                _append_warning(warnings, f"SQL outputs for {category} have no monthly values.")
                continue
            ordered_months = sorted(totals_by_month)
            raw_value = [totals_by_month[month] for month in ordered_months]
            all_observed_months.update(ordered_months)

        output_names = sorted({item[0] for item in used_series})
        cat_collections = [item[1] for item in used_series]
        all_collections.extend(cat_collections)
        sources.extend(
            _source(root, record, "sql", output_name=output_name)
            | {"path": sql_file_rel, "exists": True}
            for output_name in output_names
        )
        metric_time_range = _build_time_range(
            period,
            sql=sql,
            collections=cat_collections,
            observed_months=ordered_months or None,
        )
        metric_extra: dict[str, Any] = {
            "source_outputs": output_names,
            "scope": scope,
            "series_count": len(used_series),
            "series_scopes": sorted({label for _, _, label, _ in used_series if label}),
        }
        if period == "monthly":
            metric_extra["months"] = ordered_months
        metrics.append(
            _build_metric(
                name=category,
                raw_value=raw_value,
                source_unit=source_unit,
                unit_preference=unit_preference,
                period=period,
                aggregation=(
                    "sum across matching SQL DataCollection series"
                    if period == "annual"
                    else "sum by calendar month"
                ),
                warnings=warnings,
                source_file=sql_file_rel,
                time_range=metric_time_range,
                missing_count=category_missing_count,
                extra=metric_extra,
            )
        )

    if not metrics:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="loads",
            period=period,
            scope=scope,
            reason="No requested load category has a readable SQL DataCollection.",
            required=list(_LOAD_OUTPUTS),
            warnings=warnings,
        )

    overall_time_range = _build_time_range(
        period,
        sql=sql,
        collections=all_collections,
        observed_months=sorted(all_observed_months) if all_observed_months else None,
    )
    _add_partial_period_warning(warnings, period=period, time_range=overall_time_range, kind_label="loads")
    load_values = {metric["name"]: metric for metric in metrics}
    return _result(
        manifest_target=manifest_target,
        run_target=record.get("target") or run_target,
        run_id=run_id,
        kind="loads",
        period=period,
        scope=scope,
        metrics=metrics,
        sources=_dedupe_sources(sources),
        aggregation={
            "method": "sum",
            "conversion": "SQL source units are retained unless unit_preference is convertible.",
            "time_range": overall_time_range,
        },
        warnings=warnings,
        extra={
            "loads": load_values,
            "missing_categories": missing,
            "output_request_suggestion": _suggestion("loads", period) if missing else None,
            "interpretation": {**_context(root, record), "aggregation": "Load values are summed across matching SQL DataCollection series."},
        },
    )


def _coincident_from_collections(
    collections: list[Any],
    *,
    query: str | None,
    scale: float = 1.0,
) -> tuple[float | None, int | None, int]:
    matched = [coll for coll in collections if _in_scope(coll, query)]
    if not matched:
        return None, None, 0
    step_counts = [len(getattr(coll, "values", []) or []) for coll in matched]
    step_count = min(step_counts) if step_counts else 0
    if step_count <= 0:
        return None, None, len(matched)
    totals = [
        sum(
            float(coll.values[idx]) * scale
            for coll in matched
            if isinstance(coll.values[idx], (int, float)) and not isinstance(coll.values[idx], bool)
        )
        for idx in range(step_count)
    ]
    peak_val = max(totals)
    return peak_val, totals.index(peak_val), len(matched)


def _compute_coincident_peak(
    *,
    root: Path,
    record: dict[str, Any],
    sql: Any,
    category: str,
    query: str | None,
) -> tuple[float | None, int | None, str | None, str | None, int]:
    from honeybee_energy.result.zsz import ZSZ

    try:
        zsz_path = _resolve_run_output_file(
            root,
            record,
            "zsz",
            ("openstudio/run/epluszsz.csv", "epluszsz.csv"),
        )
        zsz = ZSZ(str(zsz_path))
        colls = list(zsz.heating_load_data if category == "heating" else zsz.cooling_load_data)
        peak_w, step_idx, count = _coincident_from_collections(colls, query=query, scale=1.0)
        if peak_w is not None:
            return peak_w, step_idx, "zsz", "epluszsz.csv", count
    except (OSError, ValueError, AssertionError, IndexError):
        pass

    available = set(getattr(sql, "available_outputs", ()) or ())
    for rate_name in _PEAK_RATE_CANDIDATES[category]:
        if rate_name in available:
            colls = _data_collections(sql, rate_name, None)
            if not colls or isinstance(colls[0], (int, float)):
                continue
            rate_unit = _collection_unit(colls[0], "W")
            rate_plan = plan_conversion(rate_unit, "W")
            if rate_plan.warning:
                continue
            peak_w, step_idx, count = _coincident_from_collections(colls, query=query, scale=rate_plan.factor)
            if peak_w is not None:
                return peak_w, step_idx, "sql_hourly_rate", rate_name, count

    for energy_name in _PEAK_ENERGY_CANDIDATES[category]:
        if energy_name in available:
            colls = _data_collections(sql, energy_name, None)
            if not colls or isinstance(colls[0], (int, float)):
                continue
            header = getattr(colls[0], "header", None)
            ap = getattr(header, "analysis_period", None) if header else None
            timestep = getattr(ap, "timestep", 1) or 1
            if "hourly" in type(colls[0]).__name__.lower():
                energy_unit = _collection_unit(colls[0], "kWh")
                energy_plan = plan_conversion(energy_unit, "Wh")
                if energy_plan.warning:
                    continue
                scale = energy_plan.factor * float(timestep)
                peak_w, step_idx, count = _coincident_from_collections(colls, query=query, scale=scale)
                if peak_w is not None:
                    return peak_w, step_idx, "sql_hourly_energy", energy_name, count

    return None, None, None, None, 0


def _peaks(
    *,
    root: Path,
    manifest_target: dict[str, Any],
    record: dict[str, Any],
    run_target: dict[str, Any] | None,
    run_id: str,
    period: str,
    scope: str | dict[str, Any] | None,
    unit_preference: str | None,
) -> dict[str, Any]:
    if period != "annual":
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="peaks",
            period=period,
            scope=scope,
            reason="The peaks summary is an annual design-day result; monthly peak data is unavailable from ZSZ sizing output.",
            required=["epluszsz.csv", "eplusout.sql"],
        )
    sql = None
    sql_path: Path | None = None
    sql_error: str | None = None
    try:
        _, sql_path, sql, _ = _sql_result(garden_root=root, run_target=run_target, run_id=run_id)
    except (OSError, ValueError) as exc:
        sql_error = str(exc)

    query = _scope_query(scope)
    metrics: list[dict[str, Any]] = []
    details: dict[str, list[dict[str, Any]]] = {}
    missing: list[str] = []
    warnings: list[str] = []
    if sql_error is not None:
        _append_warning(warnings, f"Energy sizing SQL is unavailable ({sql_error}); attempting ZSZ fallback.")

    peaks_time_range = _build_time_range(period, sql=sql)
    power_plan = plan_conversion("W", unit_preference)
    sql_file_rel = to_posix_relative(sql_path, root) if sql_path is not None else None
    zsz_source = _source(root, record, "zsz")
    zsz_file_rel = str(zsz_source.get("path")) if zsz_source.get("path") else None

    size_groups = {
        "heating": getattr(sql, "zone_heating_sizes", ()) if sql is not None else (),
        "cooling": getattr(sql, "zone_cooling_sizes", ()) if sql is not None else (),
    }
    for category, items in size_groups.items():
        selected = [
            item.to_dict()
            for item in (items or ())
            if not query or query.lower() in str(getattr(item, "zone_name", "")).lower()
        ]
        values = [
            float(item.get("final_design_load", item.get("calculated_design_load")))
            for item in selected
            if _is_finite_number(item.get("final_design_load", item.get("calculated_design_load")))
        ]
        coincident_w, peak_step_idx, coincident_src, coincident_output, coincident_zones = (
            _compute_coincident_peak(
                root=root,
                record=record,
                sql=sql,
                category=category,
                query=query,
            )
        )
        if not values and coincident_w is None:
            missing.append(category)
            _append_warning(
                warnings,
                f"No sizing or hourly peak result supports the {category} peak summary for the requested scope.",
            )
            continue

        _append_warning(warnings, power_plan.warning)
        converted_values = power_plan.convert_sequence(values)
        unit = power_plan.target_unit
        coincident_converted = power_plan.convert_scalar(coincident_w) if coincident_w is not None else None

        max_zone_peak = max(converted_values) if converted_values else None
        non_coincident_sum = sum(converted_values) if converted_values else None
        raw_primary = max(values) if values else float(coincident_w)
        primary_source_file = sql_file_rel or zsz_file_rel
        metric = _build_metric(
            name=f"{category}_peak",
            raw_value=raw_primary,
            source_unit="W",
            unit_preference=unit_preference,
            period="annual",
            aggregation=(
                "maximum final_design_load across matching sizing zones "
                "with coincident building peak"
            ),
            warnings=warnings,
            source_file=primary_source_file,
            time_range=peaks_time_range,
            extra={
                "max_zone_peak": max_zone_peak,
                "coincident_peak": coincident_converted,
                "non_coincident_sum": non_coincident_sum,
                "coincident_source": coincident_src,
                "coincident_output": coincident_output,
                "coincident_zone_count": coincident_zones,
                "peak_step_index": peak_step_idx,
                "source_outputs": ["epluszsz.csv", "eplusout.sql"],
                "scope": scope,
                "range": (
                    {"minimum": min(converted_values), "maximum": max(converted_values), "unit": unit}
                    if converted_values
                    else {"minimum": coincident_converted, "maximum": coincident_converted, "unit": unit}
                ),
                "count": len(selected) if selected else coincident_zones,
            },
        )
        metrics.append(metric)
        if coincident_w is not None:
            coincident_source_file = zsz_file_rel if coincident_src == "zsz" else sql_file_rel
            metrics.append(
                _build_metric(
                    name=f"{category}_coincident_peak",
                    raw_value=coincident_w,
                    source_unit="W",
                    unit_preference=unit_preference,
                    period="annual",
                    aggregation=f"coincident sum across matching zones from {coincident_src}",
                    warnings=warnings,
                    source_file=coincident_source_file,
                    time_range=peaks_time_range,
                    extra={
                        "source_outputs": [coincident_output or "epluszsz.csv"],
                        "scope": scope,
                        "peak_step_index": peak_step_idx,
                        "zone_count": coincident_zones,
                    },
                )
            )
        details[category] = [
            {
                "zone_name": item.get("zone_name"),
                "load_type": item.get("load_type"),
                "value": converted_values[index],
                "raw_value": values[index],
                "unit": unit,
                "source_unit": "W",
                "design_day_name": item.get("design_day_name"),
                "peak_date_time": item.get("peak_date_time"),
            }
            for index, item in enumerate(selected)
            if index < len(converted_values)
        ]
    if not metrics:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="peaks",
            period=period,
            scope=scope,
            reason=sql_error or "No zone sizing or ZSZ result is available for the requested peak summary.",
            required=["epluszsz.csv", "eplusout.sql"],
            warnings=warnings,
        )
    peak_values = {
        metric["name"].removesuffix("_peak"): metric
        for metric in metrics
        if metric["name"].endswith("_peak") and not metric["name"].endswith("_coincident_peak")
    }
    return _result(
        manifest_target=manifest_target,
        run_target=record.get("target") or run_target,
        run_id=run_id,
        kind="peaks",
        period=period,
        scope=scope,
        metrics=metrics,
        sources=[zsz_source, _source(root, record, "sql")],
        aggregation={
            "method": "maximum_and_coincident_sum",
            "conversion": "Max zone peak uses final_design_load; coincident peak sums zone profiles per timestep from ZSZ or hourly SQL.",
            "time_range": peaks_time_range,
        },
        warnings=warnings,
        extra={
            "peaks": peak_values,
            "peak_details": details,
            "missing_categories": missing,
            "output_request_suggestion": _suggestion("peaks", period) if missing else None,
            "interpretation": {
                **_context(root, record),
                "aggregation": "Reports both max zone final_design_load and coincident building peak across matching zones.",
            },
        },
    )


def _load_balance(
    *,
    root: Path,
    manifest_target: dict[str, Any],
    record: dict[str, Any],
    run_target: dict[str, Any] | None,
    run_id: str,
    period: str,
    scope: str | dict[str, Any] | None,
    unit_preference: str | None,
) -> dict[str, Any]:
    try:
        _, sql_path, sql, _ = _sql_result(garden_root=root, run_target=run_target, run_id=run_id)
    except (OSError, ValueError) as exc:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="load_balance",
            period=period,
            scope=scope,
            reason=f"Energy SQL is unavailable for load_balance: {exc}",
            required=["eplusout.sql"],
        )
    try:
        model = _resolve_honeybee_model_for_run(root, record)
    except (OSError, ValueError) as exc:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="load_balance",
            period=period,
            scope=scope,
            reason=f"LoadBalance requires a Honeybee Model matching the simulation run: {exc}",
            required=["eplusout.sql"],
        )

    query = _scope_query(scope)
    rooms = (
        [
            room
            for room in model.rooms
            if query.lower() in room.identifier.lower() or query.lower() in str(room.zone).lower()
        ]
        if query
        else list(model.rooms)
    )
    if not rooms:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="load_balance",
            period=period,
            scope=scope,
            reason="No Honeybee Model rooms matched the requested scope for load_balance.",
            required=["eplusout.sql"],
        )
    try:
        if query:
            lb = LoadBalance.from_sql_file_rooms(rooms, str(sql_path), units=model.units)
        else:
            lb = LoadBalance.from_sql_file(model, str(sql_path))
    except Exception as exc:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="load_balance",
            period=period,
            scope=scope,
            reason=f"Could not construct LoadBalance from SQL: {exc}",
            required=["eplusout.sql"],
        )

    term_defs = (
        ("heating", lb.heating),
        ("cooling", lb.cooling),
        ("lighting", lb.lighting),
        ("electric_equip", lb.electric_equip),
        ("gas_equip", lb.gas_equip),
        ("process", lb.process),
        ("service_hot_water", lb.service_hot_water),
        ("people", lb.people),
        ("solar", lb.solar),
        ("infiltration", lb.infiltration),
        ("mech_ventilation", lb.mech_ventilation),
        ("nat_ventilation", lb.nat_ventilation),
        ("opaque_conduction", lb.opaque_conduction),
        ("window_conduction", lb.window_conduction),
        ("wall_conduction", lb.wall_conduction),
        ("roof_conduction", lb.roof_conduction),
        ("floor_conduction", lb.floor_conduction),
        ("storage", lb.storage),
    )
    sql_file_rel = to_posix_relative(sql_path, root)
    metrics: list[dict[str, Any]] = []
    terms_map: dict[str, Any] = {}
    warnings: list[str] = []
    used_collections: list[Any] = []
    observed_months: set[int] = set()
    floor_area = lb.floor_area or None
    area_unit = load_balance_area_unit(getattr(lb, "units", None))
    pref_system = normalize_unit_system_preference(unit_preference)
    if floor_area and area_unit != "unknown" and pref_system is not None:
        area_plan = plan_conversion(area_unit, pref_system)
        norm_floor_area: float | None = area_plan.convert_scalar(float(floor_area))
        norm_area_unit = area_plan.target_unit
    else:
        norm_floor_area = float(floor_area) if floor_area else None
        norm_area_unit = area_unit

    for term_name, coll in term_defs:
        if coll is None:
            continue
        source_unit = _collection_unit(coll, "kWh")
        if period == "annual":
            nums, missing_count = _finite_numeric(coll)
            if not nums:
                continue
            raw_val: float | list[float] = sum(nums)
            ordered_months: list[int] = []
        else:
            month_map, missing_count = _monthly_by_month(coll)
            if not month_map:
                continue
            ordered_months = sorted(month_map)
            raw_val = [month_map[month] for month in ordered_months]
            observed_months.update(ordered_months)

        used_collections.append(coll)
        term_time_range = _build_time_range(
            period,
            sql=sql,
            collections=[coll],
            observed_months=ordered_months or None,
        )
        term_extra: dict[str, Any] = {"source_output": "eplusout.sql"}
        if period == "monthly":
            term_extra["months"] = ordered_months
        metric = _build_metric(
            name=term_name,
            raw_value=raw_val,
            source_unit=source_unit,
            unit_preference=unit_preference,
            period=period,
            aggregation="LoadBalance thermal balance term",
            warnings=warnings,
            source_file=sql_file_rel,
            time_range=term_time_range,
            missing_count=missing_count,
            extra=term_extra,
        )
        if (
            norm_floor_area
            and norm_area_unit != "unknown"
            and period == "annual"
            and isinstance(metric["value"], (int, float))
        ):
            metric["normalized_value"] = metric["value"] / norm_floor_area
            metric["normalized_unit"] = f"{metric['unit']}/{norm_area_unit}"
        metrics.append(metric)
        terms_map[term_name] = metric

    if not metrics:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="load_balance",
            period=period,
            scope=scope,
            reason="SQL file contains no matching LoadBalance energy balance outputs.",
            required=["eplusout.sql"],
        )

    lb_time_range = _build_time_range(
        period,
        sql=sql,
        collections=used_collections,
        observed_months=sorted(observed_months) if observed_months else None,
    )
    _add_partial_period_warning(warnings, period=period, time_range=lb_time_range, kind_label="load_balance")
    return _result(
        manifest_target=manifest_target,
        run_target=record.get("target") or run_target,
        run_id=run_id,
        kind="load_balance",
        period=period,
        scope=scope,
        metrics=metrics,
        sources=[_source(root, record, "sql") | {"path": sql_file_rel, "exists": True}],
        aggregation={
            "method": "honeybee_energy.result.loadbalance.LoadBalance",
            "conversion": "Thermal balance gains are positive and cooling/heat losses are negative.",
            "time_range": lb_time_range,
        },
        warnings=warnings,
        extra={
            "load_balance": terms_map,
            "matched_room_count": len(lb.rooms),
            "floor_area": floor_area,
            "floor_area_unit": area_unit,
            "units_system": lb.units,
        },
    )


def _unmet_hours(
    *,
    root: Path,
    manifest_target: dict[str, Any],
    record: dict[str, Any],
    run_target: dict[str, Any] | None,
    run_id: str,
    period: str,
    scope: str | dict[str, Any] | None,
    zone: str | None,
) -> dict[str, Any]:
    try:
        _, _sql_path, sql, _ = _sql_result(garden_root=root, run_target=run_target, run_id=run_id)
    except (OSError, ValueError) as exc:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="unmet_hours",
            period=period,
            scope=scope,
            reason=f"Energy SQL is unavailable for unmet_hours: {exc}",
            required=["eplusout.sql"],
        )

    query = zone if zone is not None else _scope_query(scope)
    warnings: list[str] = []
    facility_summary: dict[str, Any] = {}
    zone_tabular: dict[str, dict[str, Any]] = {}
    tolerance: dict[str, Any] = {}

    if period == "annual":
        try:
            summary_tbl = sql.tabular_data_by_name(
                "Comfort and Setpoint Not Met Summary",
                j_to_kwh=False,
                report_name="AnnualBuildingUtilityPerformanceSummary",
            )
            for row_name, vals in summary_tbl.items():
                if vals:
                    facility_summary[str(row_name)] = vals[0]
        except Exception:
            pass
        try:
            tol_tbl = sql.tabular_data_by_name(
                "Setpoint Not Met Criteria",
                j_to_kwh=False,
                report_name="AnnualBuildingUtilityPerformanceSummary",
            )
            for row_name, vals in tol_tbl.items():
                if vals:
                    tolerance[str(row_name)] = vals[0]
        except Exception:
            pass
        try:
            zone_tbl = sql.tabular_data_by_name(
                "Time Setpoint Not Met",
                j_to_kwh=False,
                report_name="SystemSummary",
            )
            cols = list(
                sql.tabular_column_names(
                    "Time Setpoint Not Met", report_name="SystemSummary"
                )
            )
            for row_name, vals in zone_tbl.items():
                r_name = str(row_name)
                if r_name == "Facility":
                    for idx, col in enumerate(cols):
                        if idx < len(vals):
                            facility_summary.setdefault(f"Facility {col}", vals[idx])
                    continue
                if query and query.lower() not in r_name.lower():
                    continue
                zone_tabular[r_name] = {
                    cols[idx]: vals[idx]
                    for idx in range(min(len(cols), len(vals)))
                }
        except Exception:
            pass

    hourly_var_names = (
        ("heating", "Zone Heating Setpoint Not Met Time"),
        ("cooling", "Zone Cooling Setpoint Not Met Time"),
        ("occupied_heating", "Zone Heating Setpoint Not Met While Occupied Time"),
        ("occupied_cooling", "Zone Cooling Setpoint Not Met While Occupied Time"),
    )
    available = set(getattr(sql, "available_outputs", ()) or ())
    sql_file_rel = to_posix_relative(_sql_path, root)
    hourly_zones: dict[str, dict[str, Any]] = {}
    hourly_totals: dict[str, Any] = {}
    hourly_months: dict[str, list[int]] = {}
    hourly_missing: dict[str, int] = {}
    used_collections: list[Any] = []
    observed_months: set[int] = set()
    for key, var_name in hourly_var_names:
        if var_name not in available:
            continue
        colls = [
            coll
            for coll in _data_collections(sql, var_name, None)
            if _in_scope(coll, query)
        ]
        if not colls:
            continue
        used_collections.extend(colls)
        cat_missing = 0
        if period == "annual":
            total_val = 0.0
            valid_count = 0
            for coll in colls:
                nums, miss = _finite_numeric(coll)
                cat_missing += miss
                if not nums:
                    continue
                z_name = _collection_scope(coll) or "Facility"
                z_entry = hourly_zones.setdefault(z_name, {})
                coll_sum = sum(nums)
                z_entry[key] = coll_sum
                total_val += coll_sum
                valid_count += len(nums)
            if valid_count > 0:
                hourly_totals[key] = total_val
                hourly_missing[key] = cat_missing
        else:
            totals_by_month: dict[int, float] = {}
            for coll in colls:
                month_map, miss = _monthly_by_month(coll)
                cat_missing += miss
                if not month_map:
                    continue
                z_name = _collection_scope(coll) or "Facility"
                z_entry = hourly_zones.setdefault(z_name, {})
                z_months = sorted(month_map)
                z_entry[key] = [month_map[month] for month in z_months]
                for month_num, month_val in month_map.items():
                    totals_by_month[month_num] = totals_by_month.get(month_num, 0.0) + month_val
            if totals_by_month:
                ordered = sorted(totals_by_month)
                hourly_months[key] = ordered
                hourly_totals[key] = [totals_by_month[month] for month in ordered]
                hourly_missing[key] = cat_missing
                observed_months.update(ordered)

    if not facility_summary and not zone_tabular and not hourly_totals:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="unmet_hours",
            period=period,
            scope=scope,
            reason=(
                "SQL contains neither 'Time Setpoint Not Met' tabular reports "
                "nor hourly setpoint-not-met output variables."
            ),
            required=["eplusout.sql"],
        )

    unmet_time_range = _build_time_range(
        period,
        sql=sql,
        collections=used_collections or None,
        observed_months=sorted(observed_months) if observed_months else None,
        prefer_non_design_periods=(period == "annual" and not used_collections),
    )
    _add_partial_period_warning(warnings, period=period, time_range=unmet_time_range, kind_label="unmet_hours")

    metrics: list[dict[str, Any]] = []
    if period == "annual":
        heating_val = facility_summary.get(
            "Facility During Heating",
            hourly_totals.get("heating"),
        )
        cooling_val = facility_summary.get(
            "Facility During Cooling",
            hourly_totals.get("cooling"),
        )
        occ_heating_val = facility_summary.get(
            "Time Setpoint Not Met During Occupied Heating",
            facility_summary.get(
                "Facility During Occupied Heating",
                hourly_totals.get("occupied_heating"),
            ),
        )
        occ_cooling_val = facility_summary.get(
            "Time Setpoint Not Met During Occupied Cooling",
            facility_summary.get(
                "Facility During Occupied Cooling",
                hourly_totals.get("occupied_cooling"),
            ),
        )
        for name, key, val in (
            ("heating_unmet_hours", "heating", heating_val),
            ("cooling_unmet_hours", "cooling", cooling_val),
            ("occupied_heating_unmet_hours", "occupied_heating", occ_heating_val),
            ("occupied_cooling_unmet_hours", "occupied_cooling", occ_cooling_val),
        ):
            if _is_finite_number(val):
                metrics.append(
                    _build_metric(
                        name=name,
                        raw_value=float(val),
                        source_unit="hr",
                        unit_preference=None,
                        period="annual",
                        aggregation="SQL tabular and/or hourly unmet hours",
                        warnings=warnings,
                        source_file=sql_file_rel,
                        time_range=unmet_time_range,
                        missing_count=hourly_missing.get(key, 0),
                        extra={"source_output": "sql"},
                    )
                )
    else:
        for key, vals in hourly_totals.items():
            ordered = hourly_months.get(key) or list(range(1, len(vals) + 1))
            metrics.append(
                _build_metric(
                    name=f"{key}_unmet_hours",
                    raw_value=vals,
                    source_unit="hr",
                    unit_preference=None,
                    period="monthly",
                    aggregation="monthly sum across matching zones",
                    warnings=warnings,
                    source_file=sql_file_rel,
                    time_range=_build_time_range(
                        period,
                        sql=sql,
                        collections=used_collections or None,
                        observed_months=ordered,
                    ),
                    missing_count=hourly_missing.get(key, 0),
                    extra={"source_output": "sql", "months": ordered},
                )
            )

    return _result(
        manifest_target=manifest_target,
        run_target=record.get("target") or run_target,
        run_id=run_id,
        kind="unmet_hours",
        period=period,
        scope=scope,
        metrics=metrics,
        sources=[_source(root, record, "sql") | {"path": sql_file_rel, "exists": True}],
        aggregation={
            "method": "tabular_and_hourly_sql",
            "conversion": "Values are reported in hours (hr).",
            "time_range": unmet_time_range,
        },
        warnings=warnings,
        extra={
            "unmet_hours": {
                "facility": facility_summary,
                "zones": zone_tabular,
                "hourly_totals": hourly_totals,
                "hourly_zones": hourly_zones,
                "tolerance": tolerance,
            },
        },
    )


def _resolve_emissions_location(
    root: Path,
    record: dict[str, Any],
    loc: Any,
) -> Any:
    """Resolve a US-state-bearing Location for eGrid emissions lookup."""
    import re
    from ladybug.epw import EPW
    from ladybug.location import Location

    if loc is not None and emissions_region(loc) is not None:
        return loc
    if loc is not None:
        city_text = str(getattr(loc, "city", "") or "")
        state_match = re.search(
            r"(?:^|[\s,])([A-Z]{2})(?:\s+(?:USA|US))?\s*$",
            city_text.strip(),
        )
        if state_match:
            try:
                candidate = Location.from_dict(
                    {
                        **loc.to_dict(),
                        "state": state_match.group(1),
                        "country": "USA",
                    }
                )
            except Exception:
                candidate = None
            if candidate is not None and emissions_region(candidate) is not None:
                return candidate
    epw_rel = record.get("epw_path")
    if isinstance(epw_rel, str) and epw_rel.strip():
        epw_candidate = Path(epw_rel)
        if not epw_candidate.is_absolute():
            epw_candidate = root / epw_candidate
        if epw_candidate.is_file():
            try:
                epw_loc = EPW(str(epw_candidate)).location
            except Exception:
                epw_loc = None
            if epw_loc is not None and emissions_region(epw_loc) is not None:
                return epw_loc
    return loc


def _emissions(
    *,
    root: Path,
    manifest_target: dict[str, Any],
    record: dict[str, Any],
    run_target: dict[str, Any] | None,
    run_id: str,
    period: str,
    scope: str | dict[str, Any] | None,
    electricity_emissions: float | None,
    emissions_year: int,
) -> dict[str, Any]:
    if period != "annual":
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="emissions",
            period=period,
            scope=scope,
            reason="The emissions summary is annual only.",
            required=["eplusout.sql"],
        )
    try:
        _, sql_path, sql, _ = _sql_result(garden_root=root, run_target=run_target, run_id=run_id)
    except (OSError, ValueError) as exc:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="emissions",
            period=period,
            scope=scope,
            reason=f"Energy SQL is unavailable for emissions: {exc}",
            required=["eplusout.sql"],
        )

    loc = _resolve_emissions_location(root, record, getattr(sql, "location", None))
    region = emissions_region(loc) if loc is not None else None
    grid_factor = electricity_emissions
    if grid_factor is None:
        if loc is None or region is None:
            return _blocked(
                root=root,
                manifest_target=manifest_target,
                record=record,
                run_target=run_target,
                run_id=run_id,
                kind="emissions",
                period=period,
                scope=scope,
                reason=(
                    "Could not infer US eGrid electricity emissions factor from SQL location; "
                    "pass electricity_emissions (kg CO2/MWh) explicitly."
                ),
                required=["eplusout.sql"],
            )
        try:
            grid_factor = float(future_electricity_emissions(loc, year=int(emissions_year)))
        except (ValueError, TypeError) as exc:
            return _blocked(
                root=root,
                manifest_target=manifest_target,
                record=record,
                run_target=run_target,
                run_id=run_id,
                kind="emissions",
                period=period,
                scope=scope,
                reason=(
                    f"emissions_year {emissions_year!r} is unsupported for auto lookup ({exc}); "
                    "use an even year from 2020 to 2050 or pass electricity_emissions explicitly."
                ),
                required=["eplusout.sql"],
            )

    try:
        payload = emissions_from_sql(str(sql_path), float(grid_factor))
    except Exception as exc:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="emissions",
            period=period,
            scope=scope,
            reason=f"Failed to compute emissions from SQL: {exc}",
            required=["eplusout.sql"],
        )

    sql_file_rel = to_posix_relative(sql_path, root)
    warnings: list[str] = []
    em_time_range = _build_time_range(period, sql=sql, prefer_non_design_periods=True)
    _add_partial_period_warning(warnings, period=period, time_range=em_time_range, kind_label="emissions")
    ci_unit = "kgCO2/m²·yr" if em_time_range.get("is_annual") is not False else "kgCO2/m²"
    metrics = [
        _build_metric(
            name="carbon_intensity",
            raw_value=float(payload["carbon_intensity"]),
            source_unit=ci_unit,
            unit_preference=None,
            period="annual",
            aggregation="emissions_from_sql",
            warnings=warnings,
            source_file=sql_file_rel,
            time_range=em_time_range,
            extra={"source_output": "sql"},
        ),
        _build_metric(
            name="total_carbon",
            raw_value=float(payload["total_carbon"]),
            source_unit="kgCO2",
            unit_preference=None,
            period="annual",
            aggregation="emissions_from_sql",
            warnings=warnings,
            source_file=sql_file_rel,
            time_range=em_time_range,
            extra={"source_output": "sql"},
        ),
    ]
    return _result(
        manifest_target=manifest_target,
        run_target=record.get("target") or run_target,
        run_id=run_id,
        kind="emissions",
        period=period,
        scope=scope,
        metrics=metrics,
        sources=[_source(root, record, "sql") | {"path": sql_file_rel, "exists": True}],
        aggregation={
            "method": "honeybee_energy.result.emissions.emissions_from_sql",
            "conversion": f"electricity_emissions={grid_factor} kgCO2/MWh",
            "time_range": em_time_range,
        },
        warnings=warnings,
        extra={
            "emissions": {
                **payload,
                "end_uses": dict(payload.get("end_uses") or {}),
                "sources": dict(payload.get("sources") or {}),
                "electricity_emissions_kg_per_mwh": float(grid_factor),
                "emissions_year": emissions_year if electricity_emissions is None else None,
                "emissions_region": region,
            },
            "carbon_intensity": payload["carbon_intensity"],
            "total_carbon": payload["total_carbon"],
        },
    )


def _generation(
    *,
    root: Path,
    manifest_target: dict[str, Any],
    record: dict[str, Any],
    run_target: dict[str, Any] | None,
    run_id: str,
    period: str,
    scope: str | dict[str, Any] | None,
    unit_preference: str | None,
) -> dict[str, Any]:
    try:
        _, sql_path, sql, _ = _sql_result(garden_root=root, run_target=run_target, run_id=run_id)
    except (OSError, ValueError) as exc:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="generation",
            period=period,
            scope=scope,
            reason=f"Energy SQL is unavailable for generation: {exc}",
            required=["eplusout.sql"],
        )

    warnings: list[str] = []
    try:
        gen_tbl = sql.tabular_data_by_name("Electric Loads Satisfied")
    except Exception:
        gen_tbl = {}
    summary_dict = generation_summary_from_sql(str(sql_path))
    prod_coll, cons_coll = generation_data_from_sql(str(sql_path))

    if not gen_tbl and prod_coll is None and cons_coll is None:
        return _blocked(
            root=root,
            manifest_target=manifest_target,
            record=record,
            run_target=run_target,
            run_id=run_id,
            kind="generation",
            period=period,
            scope=scope,
            reason=(
                "SQL contains neither 'Electric Loads Satisfied' tabular data "
                "nor electricity generation timeseries outputs."
            ),
            required=["eplusout.sql"],
        )

    sql_file_rel = to_posix_relative(sql_path, root)
    metrics: list[dict[str, Any]] = []
    used_collections: list[Any] = []
    observed_months: set[int] = set()
    if period == "annual":
        gen_time_range = _build_time_range(period, sql=sql, prefer_non_design_periods=True)
        for key in (
            "total_production",
            "total_consumption",
            "production_used_on_site",
            "production_surplus_sold",
            "consumption_purchased",
        ):
            raw_val = summary_dict.get(key)
            if not _is_finite_number(raw_val):
                continue
            metrics.append(
                _build_metric(
                    name=key,
                    raw_value=float(raw_val),
                    source_unit="kWh",
                    unit_preference=unit_preference,
                    period="annual",
                    aggregation="generation_summary_from_sql",
                    warnings=warnings,
                    source_file=sql_file_rel,
                    time_range=gen_time_range,
                    extra={"source_output": "sql"},
                )
            )
    else:
        for key, coll in (("production", prod_coll), ("consumption", cons_coll)):
            if coll is None or isinstance(coll, (int, float)):
                continue
            month_map, missing_count = _monthly_by_month(coll)
            if not month_map:
                continue
            ordered_months = sorted(month_map)
            observed_months.update(ordered_months)
            used_collections.append(coll)
            coll_unit = _collection_unit(coll, "kWh")
            coll_time_range = _build_time_range(
                period,
                sql=sql,
                collections=[coll],
                observed_months=ordered_months,
            )
            metrics.append(
                _build_metric(
                    name=key,
                    raw_value=[month_map[month] for month in ordered_months],
                    source_unit=coll_unit,
                    unit_preference=unit_preference,
                    period="monthly",
                    aggregation="monthly sum from generation_data_from_sql",
                    warnings=warnings,
                    source_file=sql_file_rel,
                    time_range=coll_time_range,
                    missing_count=missing_count,
                    extra={"source_output": "sql", "months": ordered_months},
                )
            )
        if not metrics:
            return _blocked(
                root=root,
                manifest_target=manifest_target,
                record=record,
                run_target=run_target,
                run_id=run_id,
                kind="generation",
                period=period,
                scope=scope,
                reason="Monthly generation timeseries outputs were not found in SQL.",
                required=["Facility Total Produced Electricity Energy", "Facility Net Purchased Electricity Energy"],
            )
        gen_time_range = _build_time_range(
            period,
            sql=sql,
            collections=used_collections,
            observed_months=sorted(observed_months),
        )

    _add_partial_period_warning(warnings, period=period, time_range=gen_time_range, kind_label="generation")
    return _result(
        manifest_target=manifest_target,
        run_target=record.get("target") or run_target,
        run_id=run_id,
        kind="generation",
        period=period,
        scope=scope,
        metrics=metrics,
        sources=[_source(root, record, "sql") | {"path": sql_file_rel, "exists": True}],
        aggregation={
            "method": "honeybee_energy.result.generation",
            "conversion": "Negative values represent electricity consumption or grid purchases.",
            "time_range": gen_time_range,
        },
        warnings=warnings,
        extra={"generation": summary_dict},
    )


def summarize_energy_results(
    *,
    garden_root: str,
    run_target: dict[str, Any] | None = None,
    energy_run_target: dict[str, Any] | None = None,
    summary_kind: str = "energy_use",
    scope: str | dict[str, Any] | None = None,
    period: str = "annual",
    unit_preference: str | None = None,
    run_id: str | None = None,
    zone: str | None = None,
    component: str | None = None,
    sizing_category: str | None = None,
    max_results: int = 50,
    table_name: str | None = None,
    report_name: str | None = None,
    j_to_kwh: bool = True,
    electricity_emissions: float | None = None,
    emissions_year: int = 2030,
    include_values: bool = False,
    max_values: int = 24,
) -> dict[str, Any]:
    """Return one compact intent-driven summary for an Energy run."""
    if (
        run_target is not None
        and energy_run_target is not None
        and run_target != energy_run_target
    ):
        raise ValueError("Provide run_target or energy_run_target, or ensure they match.")
    resolved_target = run_target if run_target is not None else energy_run_target
    kind = _kind(summary_kind)
    if kind == "sizing":
        from garden.run_energy.results import read_energy_sizing

        sizing_zone = zone if zone is not None else _scope_query(scope)
        sizing = read_energy_sizing(
            garden_root=garden_root,
            run_target=resolved_target,
            run_id=run_id,
            zone=sizing_zone,
            component=component,
            sizing_category=sizing_category,
            max_results=max_results,
        )
        sizing["summary_kind"] = "sizing"
        sizing["energy_run_target"] = sizing.get("run_target")
        sizing.setdefault("summary_view", {})["summary_kind"] = "sizing"
        return sizing

    normalized_period = _period(period)
    root = _garden_root(garden_root)
    manifest = GardenManifest.read(root)
    resolved_run_id, record = _ENERGY_RUNS.resolve_record(
        root, resolved_target, run_id, garden_id=manifest.garden_id
    )

    if kind == "tabular":
        from garden.run_energy.results import read_energy_tabular_data

        try:
            payload = read_energy_tabular_data(
                garden_root=garden_root,
                run_target=resolved_target,
                run_id=run_id,
                table_name=table_name,
                report_name=report_name,
                table_query=_scope_query(scope) if table_name is None else None,
                j_to_kwh=j_to_kwh,
                max_results=max_results,
            )
        except (OSError, ValueError) as exc:
            return _blocked(
                root=root,
                manifest_target=manifest.target(),
                record=record,
                run_target=resolved_target,
                run_id=resolved_run_id,
                kind="tabular",
                period=normalized_period,
                scope=scope,
                reason=str(exc),
                required=["eplusout.sql"],
            )
        payload["summary_kind"] = "tabular"
        payload["energy_run_target"] = payload.get("run_target")
        payload.setdefault("summary_view", {})["summary_kind"] = "tabular"
        return payload

    if kind == "zsz":
        from garden.run_energy.results import read_energy_zsz

        try:
            payload = read_energy_zsz(
                garden_root=garden_root,
                run_target=resolved_target,
                run_id=run_id,
                zone=zone if zone is not None else _scope_query(scope),
                include_values=include_values,
                max_values=max_values,
                max_results=max_results,
            )
        except (OSError, ValueError) as exc:
            return _blocked(
                root=root,
                manifest_target=manifest.target(),
                record=record,
                run_target=resolved_target,
                run_id=resolved_run_id,
                kind="zsz",
                period=normalized_period,
                scope=scope,
                reason=str(exc),
                required=["epluszsz.csv"],
            )
        payload["summary_kind"] = "zsz"
        payload["energy_run_target"] = payload.get("run_target")
        payload.setdefault("summary_view", {})["summary_kind"] = "zsz"
        return payload

    if kind == "rdd":
        from garden.run_energy.results import read_energy_rdd

        try:
            payload = read_energy_rdd(
                garden_root=garden_root,
                run_target=resolved_target,
                run_id=run_id,
                query=zone if zone is not None else _scope_query(scope),
                max_results=max_results,
            )
        except (OSError, ValueError) as exc:
            return _blocked(
                root=root,
                manifest_target=manifest.target(),
                record=record,
                run_target=resolved_target,
                run_id=resolved_run_id,
                kind="rdd",
                period=normalized_period,
                scope=scope,
                reason=str(exc),
                required=["eplusout.rdd"],
            )
        payload["summary_kind"] = "rdd"
        payload["energy_run_target"] = payload.get("run_target")
        payload.setdefault("summary_view", {})["summary_kind"] = "rdd"
        return payload

    if kind == "osw":
        from garden.run_energy.results import read_energy_osw

        try:
            payload = read_energy_osw(
                garden_root=garden_root,
                run_target=resolved_target,
                run_id=run_id,
            )
        except (OSError, ValueError) as exc:
            return _blocked(
                root=root,
                manifest_target=manifest.target(),
                record=record,
                run_target=resolved_target,
                run_id=resolved_run_id,
                kind="osw",
                period=normalized_period,
                scope=scope,
                reason=str(exc),
                required=["out.osw"],
            )
        payload["summary_kind"] = "osw"
        payload["energy_run_target"] = payload.get("run_target")
        payload.setdefault("summary_view", {})["summary_kind"] = "osw"
        return payload

    arguments = {
        "root": root,
        "manifest_target": manifest.target(),
        "record": record,
        "run_target": resolved_target,
        "run_id": resolved_run_id,
        "period": normalized_period,
        "scope": scope,
        "unit_preference": unit_preference,
    }
    if kind == "energy_use":
        return _energy_use(**arguments)
    if kind == "loads":
        return _loads(**arguments)
    if kind == "peaks":
        return _peaks(**arguments)
    if kind == "load_balance":
        return _load_balance(**arguments)
    if kind == "unmet_hours":
        return _unmet_hours(
            root=root,
            manifest_target=manifest.target(),
            record=record,
            run_target=resolved_target,
            run_id=resolved_run_id,
            period=normalized_period,
            scope=scope,
            zone=zone,
        )
    if kind == "emissions":
        return _emissions(
            root=root,
            manifest_target=manifest.target(),
            record=record,
            run_target=resolved_target,
            run_id=resolved_run_id,
            period=normalized_period,
            scope=scope,
            electricity_emissions=electricity_emissions,
            emissions_year=emissions_year,
        )
    return _generation(**arguments)
