"""Shared internal helpers for Honeybee Energy library authoring services."""

from __future__ import annotations

from typing import Any

from honeybee_energy.lib.schedules import schedule_by_identifier
from honeybee_energy.schedule.dictutil import dict_to_schedule
from honeybee_energy.schedule.fixedinterval import ScheduleFixedInterval
from honeybee_energy.schedule.ruleset import ScheduleRuleset

from garden.contracts import make_report
from garden.libraries.properties import (
    get_garden_properties_library_object,
    save_garden_properties_library_object,
)

EnergySchedule = ScheduleRuleset | ScheduleFixedInterval


def _library_object_dict_from_target(
    *,
    garden_root: str | None,
    data: Any,
    field_name: str,
    domain: str,
    object_family: str,
    require_path: bool = False,
) -> Any:
    if not isinstance(data, dict) or data.get("target_type") != "garden_properties_library_object":
        return data
    if garden_root is None:
        raise ValueError(f"{field_name} target requires garden_root.")
    if data.get("domain") != domain or data.get("object_family") != object_family:
        raise ValueError(f"{field_name} target must reference {domain}:{object_family}.")
    if require_path and (not isinstance(data.get("path"), str) or not data.get("path")):
        raise ValueError(f"{field_name} target requires a Garden-relative path.")
    return get_garden_properties_library_object(
        garden_root=garden_root,
        target=data,
    )["object_dict"]


def _schedule_from_input(
    data: dict[str, Any] | str | None,
    *,
    field_name: str,
    garden_root: str | None = None,
) -> EnergySchedule | None:
    data = _library_object_dict_from_target(
        garden_root=garden_root,
        data=data,
        field_name=field_name,
        domain="honeybee_energy",
        object_family="schedule",
        require_path=True,
    )
    if data is None:
        return None
    if isinstance(data, dict) and "type" not in data and isinstance(data.get("identifier"), str):
        data = data["identifier"]
    try:
        if isinstance(data, str):
            try:
                return schedule_by_identifier(data)
            except Exception:
                if garden_root is not None:
                    return dict_to_schedule(
                        get_garden_properties_library_object(
                            garden_root=garden_root,
                            domain="honeybee_energy",
                            object_family="schedule",
                            identifier=data,
                        )["object_dict"]
                    )
                raise
        if isinstance(data, dict):
            return dict_to_schedule(data)
    except Exception as exc:  # pragma: no cover - SDK-raised diagnostics
        raise ValueError(f"{field_name} must be a valid Honeybee Energy schedule. {exc}") from exc
    raise ValueError(f"{field_name} must be a schedule dict or library identifier.")


def _result(
    obj_or_dict: Any,
    summary_view: dict[str, Any],
    message: str,
) -> dict[str, Any]:
    object_dict = (
        obj_or_dict if isinstance(obj_or_dict, dict) else obj_or_dict.to_dict()
    )
    return {
        "object_dict": object_dict,
        "summary_view": summary_view,
        "report": make_report(status="ok", message=message),
    }


def _save_library_result(
    result: dict[str, Any],
    *,
    garden_root: str | None,
    object_family: str,
    ready_for: str | None = None,
    return_object_dict: bool = True,
    identifier: str | None = None,
) -> dict[str, Any]:
    if not garden_root:
        return result
    save_kwargs: dict[str, Any] = {
        "garden_root": garden_root,
        "domain": "honeybee_energy",
        "object_family": object_family,
        "object_dict": result["object_dict"],
    }
    if identifier is not None:
        save_kwargs["identifier"] = identifier
    saved = save_garden_properties_library_object(**save_kwargs)
    result["target"] = saved["target"]
    result["persistence_receipt"] = saved["persistence_receipt"]
    result["summary_view"]["target"] = saved["target"]
    if ready_for is not None:
        result["summary_view"]["ready_for"] = ready_for
    if not return_object_dict:
        result.pop("object_dict", None)
    return result
