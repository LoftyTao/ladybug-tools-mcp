"""Shared unit normalization, upstream-backed conversion, and EUI unit resolution for Energy summaries."""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any

from ladybug.datatype.area import Area
from ladybug.datatype.energy import Energy
from ladybug.datatype.energyintensity import EnergyIntensity
from ladybug.datatype.power import Power

from garden.run_energy._schemas import normalize_simulation_units

_ENERGY = Energy()
_ENERGY_INTENSITY = EnergyIntensity()
_POWER = Power()
_AREA = Area()

_FIXED_SI_RECIPES = frozenset({"openstudio_osm", "energyplus_idf"})
_ANNUAL_SUFFIX_RE = re.compile(r"(?:[·*./]\s*(?:yr|year)|\(\s*(?:yr|year)\s*\))$", re.IGNORECASE)
_PAREN_ANNUAL_DENOM_RE = re.compile(
    r"/\s*\(\s*([^()]+?)\s*[·*./]\s*(?:yr|year)\s*\)$",
    re.IGNORECASE,
)

# Explicit unit extensions not present in ladybug-core 0.45.8 DataType._units,
# defined strictly relative to each DataType's base unit.
_EXTRA_UNIT_FACTORS: dict[str, dict[str, tuple[str, float]]] = {
    "energy": {"MWh": ("kWh", 1000.0)},
    "energy_intensity": {
        "MWh/m2": ("kWh/m2", 1000.0),
        "MWh/ft2": ("kWh/ft2", 1000.0),
    },
    "power": {"MW": ("kW", 1000.0)},
    "area": {},
}

_DISPLAY_LABELS: dict[str, str] = {
    "m2": "m²",
    "ft2": "ft²",
    "mm2": "mm²",
    "cm2": "cm²",
    "in2": "in²",
    "km2": "km²",
    "mi2": "mi²",
    "kWh/m2": "kWh/m²",
    "Wh/m2": "Wh/m²",
    "MWh/m2": "MWh/m²",
    "kBtu/ft2": "kBtu/ft²",
    "Btu/ft2": "Btu/ft²",
    "kWh/ft2": "kWh/ft²",
    "MWh/ft2": "MWh/ft²",
    "kBtu/m2": "kBtu/m²",
}

_SYSTEM_ALIASES: dict[str, str] = {
    "si": "si",
    "metric": "si",
    "ip": "ip",
    "imperial": "ip",
}


def _unit_key(text: str) -> str:
    cleaned = text.strip().replace("²", "2").replace(" ", "")
    cleaned = cleaned.replace("/hr", "/h").replace("per_h", "/h")
    return cleaned.lower()


def _build_domain_lookup(
    data_type: Any,
    extras: dict[str, tuple[str, float]],
) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for canonical in (*data_type.units, *extras.keys()):
        lookup[_unit_key(canonical)] = canonical
    return lookup


_DOMAIN_DATATYPES: dict[str, Any] = {
    "energy": _ENERGY,
    "energy_intensity": _ENERGY_INTENSITY,
    "power": _POWER,
    "area": _AREA,
}

_DOMAIN_LOOKUPS: dict[str, dict[str, str]] = {
    domain: _build_domain_lookup(dtype, _EXTRA_UNIT_FACTORS[domain])
    for domain, dtype in _DOMAIN_DATATYPES.items()
}


@dataclass(frozen=True)
class UnitConversionPlan:
    """Reusable linear conversion plan resolved once per metric or series."""

    source_unit: str
    target_unit: str
    factor: float
    applied: bool
    warning: str | None = None
    domain: str | None = None
    source_canonical: str | None = None
    target_canonical: str | None = None

    def convert_scalar(self, value: float) -> float:
        if not self.applied or not math.isfinite(value):
            return float(value)
        assert self.domain is not None
        assert self.source_canonical is not None
        assert self.target_canonical is not None
        return _convert_canonical_scalar(
            float(value),
            domain=self.domain,
            source_unit=self.source_canonical,
            target_unit=self.target_canonical,
        )

    def convert_sequence(self, values: list[float]) -> list[float]:
        if not self.applied:
            return [float(val) for val in values]
        return [self.convert_scalar(val) for val in values]

    def metadata(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "source_unit": self.source_unit,
            "target_unit": self.target_unit,
            "factor": self.factor,
            "applied": self.applied,
        }
        if self.warning:
            info["note"] = self.warning
        return info


def is_unit_system_preference(preference: str | None) -> bool:
    """Return True when preference requests a unit system ('si'/'metric' or 'ip'/'imperial')."""
    if not preference or not isinstance(preference, str):
        return False
    return preference.strip().lower() in _SYSTEM_ALIASES


def normalize_unit_system_preference(preference: str | None) -> str | None:
    """Return 'si' or 'ip' when preference is a unit-system alias, else None."""
    if not preference or not isinstance(preference, str):
        return None
    return _SYSTEM_ALIASES.get(preference.strip().lower())


def _split_annual_suffix(unit_text: str) -> tuple[str, bool]:
    stripped = unit_text.strip()
    if _PAREN_ANNUAL_DENOM_RE.search(stripped):
        return _PAREN_ANNUAL_DENOM_RE.sub(r"/\1", stripped).strip(), True
    if _ANNUAL_SUFFIX_RE.search(stripped):
        return _ANNUAL_SUFFIX_RE.sub("", stripped).strip(), True
    return stripped, False


def _format_unit(canonical: str, *, annual_suffix: bool = False) -> str:
    label = _DISPLAY_LABELS.get(canonical, canonical)
    return f"{label}·yr" if annual_suffix else label


def parse_unit(unit_text: str | None) -> tuple[str | None, str | None, bool]:
    """Resolve a unit string to (domain, canonical_unit, has_annual_suffix)."""
    if not unit_text or not isinstance(unit_text, str):
        return None, None, False
    cleaned = unit_text.strip()
    if not cleaned or cleaned.lower() == "unknown":
        return None, None, False
    base, annual_suffix = _split_annual_suffix(cleaned)
    key = _unit_key(base)
    for domain in ("energy_intensity", "energy", "power", "area"):
        canonical = _DOMAIN_LOOKUPS[domain].get(key)
        if canonical is not None:
            return domain, canonical, annual_suffix
    return None, None, annual_suffix


def _convert_canonical_scalar(
    value: float,
    *,
    domain: str,
    source_unit: str,
    target_unit: str,
) -> float:
    if source_unit == target_unit:
        return float(value)
    dtype = _DOMAIN_DATATYPES[domain]
    extras = _EXTRA_UNIT_FACTORS[domain]

    current_val = float(value)
    current_unit = source_unit
    if current_unit in extras:
        base_unit, multiplier = extras[current_unit]
        current_val *= multiplier
        current_unit = base_unit

    if target_unit in extras:
        target_base, target_multiplier = extras[target_unit]
        if current_unit != target_base:
            current_val = float(dtype.to_unit([current_val], target_base, current_unit)[0])
        return current_val / target_multiplier

    if current_unit == target_unit:
        return current_val
    return float(dtype.to_unit([current_val], target_unit, current_unit)[0])


def _system_target_canonical(domain: str, source_canonical: str, system: str) -> str:
    dtype = _DOMAIN_DATATYPES[domain]
    extras = _EXTRA_UNIT_FACTORS[domain]
    effective_source = extras[source_canonical][0] if source_canonical in extras else source_canonical
    if system == "si":
        _, target = dtype.to_si([1.0], effective_source)
        return str(target)
    _, target = dtype.to_ip([1.0], effective_source)
    return str(target)


def _resolve_target_canonical(
    *,
    source_domain: str,
    source_canonical: str,
    preference: str,
) -> str | None:
    system = normalize_unit_system_preference(preference)
    if system is not None:
        return _system_target_canonical(source_domain, source_canonical, system)

    pref_domain, pref_canonical, _ = parse_unit(preference)
    if pref_domain == source_domain and pref_canonical is not None:
        return pref_canonical

    # Allow an energy unit preference (e.g. 'MWh', 'Wh', 'kWh', 'Btu', 'kBtu') to scale
    # EUI when it stays within the same area system (SI area '/m2' or IP area '/ft2').
    if source_domain == "energy_intensity" and pref_domain == "energy" and pref_canonical is not None:
        source_area = source_canonical.split("/", 1)[1]
        is_si_energy = pref_canonical in set(_ENERGY.si_units) | {"MWh"}
        is_ip_energy = pref_canonical in set(_ENERGY.ip_units)
        if (source_area == "m2" and is_si_energy) or (source_area == "ft2" and is_ip_energy):
            candidate = f"{pref_canonical}/{source_area}"
            if candidate in _DOMAIN_LOOKUPS["energy_intensity"].values():
                return candidate
    return None


def plan_conversion(
    source_unit: str | None,
    preference: str | None,
    *,
    ignore_mismatched_domain: bool = False,
) -> UnitConversionPlan:
    """Create a conversion plan from source_unit to unit_preference using upstream Ladybug definitions."""
    raw_source = str(source_unit or "").strip() or "unknown"
    if not preference or not str(preference).strip():
        return UnitConversionPlan(
            source_unit=raw_source,
            target_unit=raw_source,
            factor=1.0,
            applied=False,
        )

    source_domain, source_canonical, annual_suffix = parse_unit(raw_source)
    if source_domain is None or source_canonical is None:
        if raw_source.lower() == "unknown":
            return UnitConversionPlan(
                source_unit=raw_source,
                target_unit=raw_source,
                factor=1.0,
                applied=False,
                warning=(
                    f"Unit preference {preference!r} was not applied because source unit is unknown; "
                    "original value retained."
                ),
            )
        return UnitConversionPlan(
            source_unit=raw_source,
            target_unit=raw_source,
            factor=1.0,
            applied=False,
            warning=(
                f"Unit preference {preference!r} cannot convert source unit {raw_source!r}; "
                "source unit retained."
            ),
        )

    pref_text = str(preference).strip()
    if ignore_mismatched_domain and not is_unit_system_preference(pref_text):
        pref_domain, _, _ = parse_unit(pref_text)
        if pref_domain is not None and pref_domain != source_domain:
            return UnitConversionPlan(
                source_unit=raw_source,
                target_unit=raw_source,
                factor=1.0,
                applied=False,
                domain=source_domain,
                source_canonical=source_canonical,
                target_canonical=source_canonical,
            )

    target_canonical = _resolve_target_canonical(
        source_domain=source_domain,
        source_canonical=source_canonical,
        preference=pref_text,
    )
    if target_canonical is None:
        return UnitConversionPlan(
            source_unit=raw_source,
            target_unit=raw_source,
            factor=1.0,
            applied=False,
            domain=source_domain,
            source_canonical=source_canonical,
            target_canonical=source_canonical,
            warning=(
                f"Unit preference {preference!r} cannot convert source unit {raw_source!r}; "
                "source unit retained."
            ),
        )

    factor = _convert_canonical_scalar(
        1.0,
        domain=source_domain,
        source_unit=source_canonical,
        target_unit=target_canonical,
    )
    target_label = _format_unit(target_canonical, annual_suffix=annual_suffix)
    applied = target_canonical != source_canonical
    return UnitConversionPlan(
        source_unit=raw_source,
        target_unit=target_label if applied else raw_source,
        factor=factor if applied else 1.0,
        applied=applied,
        domain=source_domain,
        source_canonical=source_canonical,
        target_canonical=target_canonical,
    )


def convert_value(
    value: float,
    source_unit: str | None,
    preference: str | None,
    *,
    ignore_mismatched_domain: bool = False,
) -> tuple[float, str, dict[str, Any], str | None]:
    """Convert a single numeric value and return (converted, unit, conversion_metadata, warning)."""
    plan = plan_conversion(
        source_unit,
        preference,
        ignore_mismatched_domain=ignore_mismatched_domain,
    )
    return plan.convert_scalar(float(value)), plan.target_unit, plan.metadata(), plan.warning


def convert_values(
    values: list[float],
    source_unit: str | None,
    preference: str | None,
    *,
    ignore_mismatched_domain: bool = False,
) -> tuple[list[float], str, dict[str, Any], str | None]:
    """Convert a sequence of numeric values using a single conversion plan."""
    plan = plan_conversion(
        source_unit,
        preference,
        ignore_mismatched_domain=ignore_mismatched_domain,
    )
    return plan.convert_sequence(values), plan.target_unit, plan.metadata(), plan.warning


def resolve_eui_unit_system(
    record: dict[str, Any],
    payload: dict[str, Any] | None = None,
) -> tuple[str, str, str | None]:
    """Determine the unit system ('si', 'ip', or 'unknown') for an eui.json payload.

    Precedence:
    1. Explicit unit metadata stored inside eui.json ('units' or 'unit_system').
    2. Explicit 'units' recorded in the Garden energy run record.
    3. Fixed-SI file-run recipes ('openstudio_osm', 'energyplus_idf') that always call eui_from_sql.
    4. Otherwise 'unknown' with a warning instead of assuming SI.
    """
    if isinstance(payload, dict):
        for key in ("units", "unit_system"):
            raw = payload.get(key)
            if raw is not None and str(raw).strip():
                try:
                    return normalize_simulation_units(str(raw)), "eui.json", None
                except ValueError:
                    return (
                        "unknown",
                        "eui.json",
                        f"eui.json declared unrecognized unit system {raw!r}; units reported as 'unknown'.",
                    )

    raw_record_units = record.get("units")
    if raw_record_units is not None and str(raw_record_units).strip():
        try:
            return normalize_simulation_units(str(raw_record_units)), "run_record", None
        except ValueError:
            return (
                "unknown",
                "run_record",
                f"Run record declared unrecognized units {raw_record_units!r}; units reported as 'unknown'.",
            )

    recipe = str(record.get("recipe") or "").strip().lower()
    if recipe in _FIXED_SI_RECIPES:
        return "si", "recipe_default_eui_from_sql", None

    return (
        "unknown",
        "missing",
        "Run record does not specify units ('si' or 'ip') for eui.json; reporting units as 'unknown' without assuming SI.",
    )


def eui_source_units(unit_system: str, *, is_annual: bool = True) -> dict[str, str]:
    """Return canonical display source units for eui.json fields given the resolved unit system."""
    if unit_system == "si":
        return {
            "eui": "kWh/m²·yr" if is_annual else "kWh/m²",
            "total_energy": "kWh",
            "floor_area": "m²",
        }
    if unit_system == "ip":
        return {
            "eui": "kBtu/ft²·yr" if is_annual else "kBtu/ft²",
            "total_energy": "kBtu",
            "floor_area": "ft²",
        }
    return {
        "eui": "unknown",
        "total_energy": "unknown",
        "floor_area": "unknown",
    }


def load_balance_area_unit(units_name: str | None) -> str:
    """Return the area unit ('m²' or 'ft²') matching LoadBalance.floor_area for model units."""
    text = str(units_name or "").strip().lower()
    if text in {"feet", "foot", "inches", "inch", "ip", "imperial"}:
        return "ft²"
    if text in {"meters", "meter", "millimeters", "millimeter", "centimeters", "centimeter", "si", "metric"}:
        return "m²"
    return "unknown"


def infer_unit_system_from_units(units: list[str]) -> str:
    """Infer 'si', 'ip', 'mixed', or 'unknown' from a list of displayed unit strings."""
    systems: set[str] = set()
    for unit_text in units:
        domain, canonical, _ = parse_unit(unit_text)
        if domain is None or canonical is None:
            continue
        dtype = _DOMAIN_DATATYPES[domain]
        extras = _EXTRA_UNIT_FACTORS[domain]
        base = extras[canonical][0] if canonical in extras else canonical
        if base in dtype.si_units:
            systems.add("si")
        elif base in dtype.ip_units:
            systems.add("ip")
    if not systems:
        return "unknown"
    if len(systems) == 1:
        return next(iter(systems))
    return "mixed"


__all__ = [
    "UnitConversionPlan",
    "convert_value",
    "convert_values",
    "eui_source_units",
    "infer_unit_system_from_units",
    "is_unit_system_preference",
    "load_balance_area_unit",
    "normalize_unit_system_preference",
    "parse_unit",
    "plan_conversion",
    "resolve_eui_unit_system",
]
