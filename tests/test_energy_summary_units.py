"""Regression tests for Energy summary units, conversions, time ranges, and edge cases."""

from __future__ import annotations

import json
import math
from pathlib import Path
import shutil
from types import SimpleNamespace
from typing import Any

from honeybee_energy.result.eui import eui_from_sql
from ladybug.analysisperiod import AnalysisPeriod
from ladybug.datacollection import HourlyContinuousCollection
from ladybug.datatype.area import Area
from ladybug.datatype.energy import Energy
from ladybug.datatype.energyintensity import EnergyIntensity
from ladybug.datatype.power import Power
from ladybug.header import Header
import pytest

from garden.manifest import GardenManifest
from garden.run_energy import annual, summary
from garden.run_energy.units import convert_value
from garden.run_ledger import make_run_target

_REPO_ROOT = Path(__file__).resolve().parents[1]
_RES_DIR = _REPO_ROOT / "resources" / "honeybee-energy" / "tests" / "result"
_ANNUAL_SQL = _RES_DIR / "single_family_home_eplusout.sql"
_SHORT_SQL = _RES_DIR / "eplusout_hourly.sql"
_DDAY_RUNPER_SQL = _RES_DIR / "eplusout_dday_runper.sql"
_CLEAN_ERR = _RES_DIR / "eplusout_normal.err"
_ZSZ_FILE = _RES_DIR / "epluszsz.csv"


def _seed_energy_run(
    tmp_path: Path,
    *,
    run_id: str,
    units: str | None = "si",
    recipe: str = "annual_energy_use",
    eui_payload: dict[str, Any] | None = None,
    sql_fixture: Path | None = None,
    include_err: bool = True,
    include_zsz: bool = False,
    record_overrides: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    garden_root = tmp_path / "garden"
    garden_root.mkdir(parents=True, exist_ok=True)
    if not (garden_root / "garden.json").is_file():
        manifest = GardenManifest.new("Energy Summary Units")
        manifest.write(garden_root)
    else:
        manifest = GardenManifest.read(garden_root)

    run_dir = garden_root / "runs" / "energy" / run_id
    os_dir = run_dir / "openstudio"
    sim_dir = os_dir / "run"
    sim_dir.mkdir(parents=True, exist_ok=True)

    if sql_fixture is not None:
        shutil.copy2(sql_fixture, sim_dir / "eplusout.sql")
    if include_err and _CLEAN_ERR.is_file():
        shutil.copy2(_CLEAN_ERR, sim_dir / "eplusout.err")
    if include_zsz and _ZSZ_FILE.is_file():
        shutil.copy2(_ZSZ_FILE, sim_dir / "epluszsz.csv")
    if eui_payload is not None:
        (os_dir / "eui.json").write_text(json.dumps(eui_payload, indent=2), encoding="utf-8")

    target = make_run_target(
        target_type="energy_run",
        garden_id=manifest.garden_id,
        domain="honeybee_energy",
        recipe=recipe,
        run_id=run_id,
    )
    record: dict[str, Any] = {
        "run_id": run_id,
        "target": target,
        "recipe": recipe,
        "status": "completed",
        "run_folder": f"runs/energy/{run_id}",
        "outputs": annual._recipe_outputs(garden_root_path=garden_root, run_dir=run_dir),
    }
    if units is not None:
        record["units"] = units
    if record_overrides:
        record.update(record_overrides)
    annual._upsert_record(garden_root, record)
    return garden_root, target


def _eui_si_to_ip_like_cli(si_payload: dict[str, Any]) -> dict[str, Any]:
    """Mirror honeybee-energy 1.128.17 `result energy-use-intensity --ip` conversion."""
    eui_typ, a_typ, e_typ = EnergyIntensity(), Area(), Energy()
    return {
        "eui": round(eui_typ.to_ip([si_payload["eui"]], "kWh/m2")[0][0], 3),
        "end_uses": {
            key: round(eui_typ.to_ip([val], "kWh/m2")[0][0], 3)
            for key, val in si_payload.get("end_uses", {}).items()
        },
        "total_floor_area": round(a_typ.to_ip([si_payload["total_floor_area"]], "m2")[0][0], 3),
        "conditioned_floor_area": round(
            a_typ.to_ip([si_payload.get("conditioned_floor_area", si_payload["total_floor_area"])], "m2")[0][0],
            3,
        ),
        "total_energy": round(e_typ.to_ip([si_payload["total_energy"]], "kWh")[0][0], 3),
    }


def _metrics_by_name(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {metric["name"]: metric for metric in result["metrics"]}


# ---------------------------------------------------------------------------
# 1. Upstream unit conversion definitions & round-trips
# ---------------------------------------------------------------------------


def test_upstream_unit_conversions_and_round_trips() -> None:
    e_typ, ei_typ, p_typ, a_typ = Energy(), EnergyIntensity(), Power(), Area()

    # Energy: kWh <-> MWh, kWh <-> kBtu, MWh <-> kBtu
    mwh, mwh_unit, mwh_meta, warn = convert_value(4668.7620917, "kWh", "MWh")
    assert warn is None
    assert mwh_unit == "MWh"
    assert mwh == pytest.approx(4.6687620917, rel=1e-12)
    assert mwh_meta["factor"] == pytest.approx(0.001, rel=1e-12)
    assert mwh_meta["applied"] is True
    back_kwh, back_unit, _, warn_back = convert_value(mwh, mwh_unit, "kWh")
    assert warn_back is None
    assert back_unit == "kWh"
    assert back_kwh == pytest.approx(4668.7620917, rel=1e-12)

    kbtu, kbtu_unit, _, _ = convert_value(10977.778, "kWh", "kBtu")
    assert kbtu_unit == "kBtu"
    assert kbtu == pytest.approx(e_typ.to_unit([10977.778], "kBtu", "kWh")[0], rel=1e-12)
    roundtrip_kwh, _, _, _ = convert_value(kbtu, kbtu_unit, "kWh")
    assert roundtrip_kwh == pytest.approx(10977.778, rel=1e-12)

    kbtu_from_mwh, _, _, _ = convert_value(1.0, "MWh", "kBtu")
    assert kbtu_from_mwh == pytest.approx(e_typ.to_unit([1000.0], "kBtu", "kWh")[0], rel=1e-12)
    mwh_from_kbtu, _, _, _ = convert_value(kbtu_from_mwh, "kBtu", "MWh")
    assert mwh_from_kbtu == pytest.approx(1.0, rel=1e-12)

    # EnergyIntensity: SI <-> IP and SI -> MWh/m²·yr
    ip_eui, ip_eui_unit, _, warn_ei = convert_value(228.704, "kWh/m²·yr", "ip")
    assert warn_ei is None
    assert ip_eui_unit == "kBtu/ft²·yr"
    assert ip_eui == pytest.approx(ei_typ.to_unit([228.704], "kBtu/ft2", "kWh/m2")[0], rel=1e-12)
    si_eui, si_eui_unit, _, _ = convert_value(ip_eui, ip_eui_unit, "si")
    assert si_eui_unit == "kWh/m²·yr"
    assert si_eui == pytest.approx(228.704, rel=1e-12)

    # Power & Area round-trips
    btuh, btuh_unit, _, _ = convert_value(2500.0, "W", "ip")
    assert btuh_unit == "Btu/h"
    assert btuh == pytest.approx(p_typ.to_unit([2500.0], "Btu/h", "W")[0], rel=1e-12)
    w_back, w_unit, _, _ = convert_value(btuh, btuh_unit, "si")
    assert w_unit == "W"
    assert w_back == pytest.approx(2500.0, rel=1e-12)

    ft2, ft2_unit, _, _ = convert_value(48.0, "m²", "ip")
    assert ft2_unit == "ft²"
    assert ft2 == pytest.approx(a_typ.to_unit([48.0], "ft2", "m2")[0], rel=1e-12)
    m2_back, m2_unit, _, _ = convert_value(ft2, ft2_unit, "si")
    assert m2_unit == "m²"
    assert m2_back == pytest.approx(48.0, rel=1e-12)

    # Zero value still retains the true conversion factor
    zero_val, zero_unit, zero_meta, zero_warn = convert_value(0.0, "kWh", "MWh")
    assert zero_warn is None
    assert zero_val == 0.0
    assert zero_unit == "MWh"
    assert zero_meta["factor"] == pytest.approx(0.001, rel=1e-12)
    assert zero_meta["applied"] is True

    # Unsupported and unknown conversions retain source unit and emit warnings
    kept, kept_unit, kept_meta, kept_warn = convert_value(12.5, "kWh", "not_a_unit")
    assert kept == 12.5
    assert kept_unit == "kWh"
    assert kept_meta["applied"] is False
    assert kept_meta["factor"] == 1.0
    assert kept_warn is not None

    unk_val, unk_unit, unk_meta, unk_warn = convert_value(12.5, "unknown", "MWh")
    assert unk_val == 12.5
    assert unk_unit == "unknown"
    assert unk_meta["applied"] is False
    assert unk_warn is not None


# ---------------------------------------------------------------------------
# 2. energy_use: SI / IP equivalence, IP labeling, legacy unknown, SQL traceability
# ---------------------------------------------------------------------------


def test_energy_use_si_ip_labeling_and_equivalence(tmp_path: Path) -> None:
    # Exact values from the audit 48 m2 Chicago office SI/IP runs plus real SQL-derived EUI
    si_payload = {
        "eui": 228.704,
        "total_energy": 10977.778,
        "total_floor_area": 48.0,
        "conditioned_floor_area": 48.0,
        "end_uses": {"Heating": 97.266, "Cooling": 42.118, "Interior Lighting": 39.42, "Interior Equipment": 49.9},
    }
    ip_payload = _eui_si_to_ip_like_cli(si_payload)
    assert ip_payload["total_floor_area"] == pytest.approx(516.667, abs=0.001)
    assert ip_payload["total_energy"] == pytest.approx(37457.715, abs=0.01)
    assert ip_payload["eui"] == pytest.approx(72.499, abs=0.001)

    garden_root, si_target = _seed_energy_run(
        tmp_path,
        run_id="si_annual",
        units="si",
        eui_payload=si_payload,
        sql_fixture=_ANNUAL_SQL,
    )
    _, ip_target = _seed_energy_run(
        tmp_path,
        run_id="ip_annual",
        units="ip",
        eui_payload=ip_payload,
        sql_fixture=_ANNUAL_SQL,
    )

    # Default SI summary preserves SI values and labels
    si_res = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=si_target,
        summary_kind="energy_use",
    )
    assert si_res["status"] == "ok"
    assert si_res["unit_system"] == "si"
    assert si_res["source_unit_system"] == "si"
    assert si_res["eui_readable"] is True
    assert si_res["sql_traceable"] is True
    assert si_res["final_answer_ready"] is True
    si_metrics = _metrics_by_name(si_res)
    assert si_metrics["eui"]["value"] == pytest.approx(228.704)
    assert si_metrics["eui"]["unit"] == "kWh/m²·yr"
    assert si_metrics["eui"]["raw_value"] == pytest.approx(228.704)
    assert si_metrics["eui"]["source_unit"] == "kWh/m²·yr"
    assert si_metrics["total_energy"]["unit"] == "kWh"
    assert si_metrics["total_floor_area"]["unit"] == "m²"
    assert si_res["interpretation"]["floor_area_m2"] == pytest.approx(48.0)

    # Default IP summary labels EUI, total_energy, and floor area in IP (never SI!)
    ip_res = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=ip_target,
        summary_kind="energy_use",
    )
    assert ip_res["status"] == "ok"
    assert ip_res["unit_system"] == "ip"
    assert ip_res["source_unit_system"] == "ip"
    assert ip_res["unit_system_source"] == "run_record"
    ip_metrics = _metrics_by_name(ip_res)
    assert ip_metrics["eui"]["value"] == pytest.approx(ip_payload["eui"])
    assert ip_metrics["eui"]["unit"] == "kBtu/ft²·yr"
    assert ip_metrics["total_energy"]["value"] == pytest.approx(ip_payload["total_energy"])
    assert ip_metrics["total_energy"]["unit"] == "kBtu"
    assert ip_metrics["total_floor_area"]["value"] == pytest.approx(ip_payload["total_floor_area"])
    assert ip_metrics["total_floor_area"]["unit"] == "ft²"
    assert ip_metrics["heating"]["unit"] == "kBtu/ft²·yr"
    assert ip_res["total_floor_area"] == pytest.approx(ip_payload["total_floor_area"])
    assert ip_res["total_floor_area_unit"] == "ft²"
    # Interpretation floor_area_m2 is properly converted to m2, not raw ft2
    assert ip_res["interpretation"]["floor_area_m2"] == pytest.approx(48.0, rel=1e-4)
    assert ip_res["interpretation"]["floor_area_unit"] == "ft²"

    # Physical equivalence: IP run converted to SI matches SI run; SI run converted to IP matches IP run
    ip_to_si = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=ip_target,
        summary_kind="energy_use",
        unit_preference="si",
    )
    ip_to_si_m = _metrics_by_name(ip_to_si)
    assert ip_to_si["unit_system"] == "si"
    assert ip_to_si_m["eui"]["unit"] == "kWh/m²·yr"
    assert ip_to_si_m["eui"]["value"] == pytest.approx(si_payload["eui"], rel=1e-3)
    assert ip_to_si_m["total_energy"]["unit"] == "kWh"
    assert ip_to_si_m["total_energy"]["value"] == pytest.approx(si_payload["total_energy"], rel=1e-3)
    assert ip_to_si_m["total_floor_area"]["unit"] == "m²"
    assert ip_to_si_m["total_floor_area"]["value"] == pytest.approx(si_payload["total_floor_area"], rel=1e-3)
    assert ip_to_si["total_floor_area"] == pytest.approx(48.0, rel=1e-3)

    si_to_ip = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=si_target,
        summary_kind="energy_use",
        unit_preference="ip",
    )
    si_to_ip_m = _metrics_by_name(si_to_ip)
    assert si_to_ip["unit_system"] == "ip"
    assert si_to_ip_m["eui"]["unit"] == "kBtu/ft²·yr"
    assert si_to_ip_m["eui"]["value"] == pytest.approx(ip_payload["eui"], rel=1e-3)
    assert si_to_ip_m["total_energy"]["unit"] == "kBtu"
    assert si_to_ip_m["total_energy"]["value"] == pytest.approx(ip_payload["total_energy"], rel=1e-3)
    assert si_to_ip_m["total_floor_area"]["unit"] == "ft²"
    assert si_to_ip_m["total_floor_area"]["value"] == pytest.approx(ip_payload["total_floor_area"], rel=1e-3)

    # SI energy_use with unit_preference="MWh": scales energy and EUI, keeps area in m² without warning
    si_mwh = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=si_target,
        summary_kind="energy_use",
        unit_preference="MWh",
    )
    si_mwh_m = _metrics_by_name(si_mwh)
    assert si_mwh_m["total_energy"]["unit"] == "MWh"
    assert si_mwh_m["total_energy"]["value"] == pytest.approx(si_payload["total_energy"] / 1000.0)
    assert si_mwh_m["eui"]["unit"] == "MWh/m²·yr"
    assert si_mwh_m["eui"]["value"] == pytest.approx(si_payload["eui"] / 1000.0)
    assert si_mwh_m["total_floor_area"]["unit"] == "m²"
    assert si_mwh_m["total_floor_area"]["value"] == pytest.approx(48.0)
    assert si_mwh["warnings"] == []


def test_energy_use_legacy_unknown_units_and_missing_sql_traceability(tmp_path: Path) -> None:
    si_payload = eui_from_sql(str(_ANNUAL_SQL))

    # Legacy annual_energy_use record without 'units' metadata must report 'unknown', not assume SI
    garden_root, legacy_target = _seed_energy_run(
        tmp_path,
        run_id="legacy_no_units",
        units=None,
        recipe="annual_energy_use",
        eui_payload=si_payload,
        sql_fixture=_ANNUAL_SQL,
    )
    legacy = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=legacy_target,
        summary_kind="energy_use",
        unit_preference="MWh",
    )
    assert legacy["status"] == "ok"
    assert legacy["source_unit_system"] == "unknown"
    assert legacy["unit_system"] == "unknown"
    legacy_m = _metrics_by_name(legacy)
    assert legacy_m["eui"]["unit"] == "unknown"
    assert legacy_m["eui"]["value"] == pytest.approx(si_payload["eui"])
    assert legacy_m["total_energy"]["unit"] == "unknown"
    assert legacy_m["total_floor_area"]["unit"] == "unknown"
    assert legacy["interpretation"]["floor_area_m2"] is None
    assert any("unknown" in w.lower() for w in legacy["warnings"])

    # Fixed-SI file recipe (openstudio_osm) without record['units'] resolves cleanly to SI
    _, osm_target = _seed_energy_run(
        tmp_path,
        run_id="osm_default_si",
        units=None,
        recipe="openstudio_osm",
        eui_payload=si_payload,
        sql_fixture=_ANNUAL_SQL,
    )
    osm = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=osm_target,
        summary_kind="energy_use",
    )
    assert osm["source_unit_system"] == "si"
    assert osm["unit_system_source"] == "recipe_default_eui_from_sql"
    assert _metrics_by_name(osm)["eui"]["unit"] == "kWh/m²·yr"

    # Removing SQL after recording outputs must separate eui_readable from sql_traceable
    _, no_sql_target = _seed_energy_run(
        tmp_path,
        run_id="eui_without_sql_on_disk",
        units="si",
        eui_payload=si_payload,
        sql_fixture=_ANNUAL_SQL,
    )
    (garden_root / "runs" / "energy" / "eui_without_sql_on_disk" / "openstudio" / "run" / "eplusout.sql").unlink()
    detached = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=no_sql_target,
        summary_kind="energy_use",
    )
    assert detached["status"] == "ok"
    assert detached["eui_readable"] is True
    assert detached["sql_traceable"] is False
    assert detached["result_evidence"]["eui_readable"] is True
    assert detached["result_evidence"]["sql_traceable"] is False
    assert detached["result_evidence"]["sql_exists"] is False
    assert detached["final_answer_ready"] is False
    assert detached["time_range"]["coverage"] == "unavailable"
    assert any("eplusout.sql" in w for w in detached["warnings"])


def test_energy_use_short_period_sql_disables_annual_suffix(tmp_path: Path) -> None:
    short_eui = eui_from_sql(str(_DDAY_RUNPER_SQL))
    garden_root, target = _seed_energy_run(
        tmp_path,
        run_id="jan_only_eui",
        units="si",
        eui_payload=short_eui,
        sql_fixture=_DDAY_RUNPER_SQL,
    )
    res = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="energy_use",
    )
    assert res["status"] == "ok"
    assert res["time_range"]["is_annual"] is False
    assert res["time_range"]["is_partial"] is True
    assert res["time_range"]["start_date"] == "01-01"
    assert res["time_range"]["end_date"] == "01-31"
    assert res["time_range"]["months"] == [1]
    assert _metrics_by_name(res)["eui"]["unit"] == "kWh/m²"
    assert any("non-annual" in w.lower() for w in res["warnings"])


# ---------------------------------------------------------------------------
# 3. loads: annual kWh -> MWh fix, IP conversion, monthly consistency, SQL units
# ---------------------------------------------------------------------------


def test_loads_annual_kwh_to_mwh_and_monthly_consistency(tmp_path: Path) -> None:
    garden_root, target = _seed_energy_run(
        tmp_path,
        run_id="annual_loads_run",
        units="ip",  # IP run record must NOT force SQL timeseries to be mislabeled as kBtu!
        sql_fixture=_ANNUAL_SQL,
    )

    annual_kwh = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="loads",
        period="annual",
    )
    assert annual_kwh["status"] == "ok"
    assert annual_kwh["time_range"]["is_annual"] is True
    assert annual_kwh["time_range"]["start_date"] == "01-01"
    assert annual_kwh["time_range"]["end_date"] == "12-31"
    assert annual_kwh["time_range"]["months"] == list(range(1, 13))
    kwh_by_cat = _metrics_by_name(annual_kwh)
    assert {"heating", "cooling", "lighting", "equipment"} <= set(kwh_by_cat)
    for cat in ("heating", "cooling", "lighting", "equipment"):
        m = kwh_by_cat[cat]
        assert m["unit"] == "kWh"
        assert m["source_unit"] == "kWh"
        assert m["value"] == pytest.approx(m["raw_value"])
        assert m["conversion"]["applied"] is False
        assert m["has_missing_values"] is False
        assert m["source_file"].endswith("eplusout.sql")
        assert m["time_range"]["is_annual"] is True

    # P0 regression: annual loads with unit_preference="MWh" MUST return converted MWh values!
    annual_mwh = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="loads",
        period="annual",
        unit_preference="MWh",
    )
    mwh_by_cat = _metrics_by_name(annual_mwh)
    for cat in ("heating", "cooling", "lighting", "equipment"):
        m = mwh_by_cat[cat]
        assert m["unit"] == "MWh"
        assert m["source_unit"] == "kWh"
        assert m["raw_value"] == pytest.approx(kwh_by_cat[cat]["value"])
        assert m["value"] == pytest.approx(kwh_by_cat[cat]["value"] / 1000.0, rel=1e-9)
        assert m["conversion"]["factor"] == pytest.approx(0.001, rel=1e-12)
        assert m["conversion"]["applied"] is True

    # Monthly loads in MWh: sum across all months equals annual converted value
    monthly_mwh = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="loads",
        period="monthly",
        unit_preference="MWh",
    )
    assert monthly_mwh["status"] == "ok"
    assert monthly_mwh["time_range"]["months"] == list(range(1, 13))
    monthly_by_cat = _metrics_by_name(monthly_mwh)
    for cat in ("heating", "cooling", "lighting", "equipment"):
        mm = monthly_by_cat[cat]
        assert mm["unit"] == "MWh"
        assert mm["months"] == list(range(1, 13))
        assert sum(mm["value"]) == pytest.approx(mwh_by_cat[cat]["value"], rel=1e-6)
        assert sum(mm["raw_value"]) == pytest.approx(kwh_by_cat[cat]["value"], rel=1e-6)

    # IP conversion on SQL loads converts kWh -> kBtu using upstream Energy factor
    annual_ip = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="loads",
        period="annual",
        unit_preference="ip",
    )
    ip_heat = _metrics_by_name(annual_ip)["heating"]
    assert ip_heat["unit"] == "kBtu"
    assert ip_heat["value"] == pytest.approx(
        Energy().to_unit([kwh_by_cat["heating"]["value"]], "kBtu", "kWh")[0],
        rel=1e-9,
    )

    # Unsupported preference retains source kWh and emits one deduplicated warning
    bad_pref = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="loads",
        period="annual",
        unit_preference="parsecs",
    )
    bad_heat = _metrics_by_name(bad_pref)["heating"]
    assert bad_heat["unit"] == "kWh"
    assert bad_heat["value"] == pytest.approx(kwh_by_cat["heating"]["value"])
    assert bad_heat["conversion"]["applied"] is False
    pref_warnings = [w for w in bad_pref["warnings"] if "parsecs" in w]
    assert len(pref_warnings) == 1


# ---------------------------------------------------------------------------
# 4. Short time periods (official Jan 6-12 SQL and non-January multi-month)
# ---------------------------------------------------------------------------


def test_short_period_official_hourly_sql_time_range_and_monthly_sum(tmp_path: Path) -> None:
    garden_root, target = _seed_energy_run(
        tmp_path,
        run_id="short_jan_6_12",
        units="si",
        sql_fixture=_SHORT_SQL,
    )

    annual_res = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="loads",
        period="annual",
        unit_preference="MWh",
    )
    assert annual_res["status"] == "ok"
    tr = annual_res["time_range"]
    assert tr["is_annual"] is False
    assert tr["is_partial"] is True
    assert tr["start_date"] == "01-06"
    assert tr["end_date"] == "01-12"
    assert tr["months"] == [1]
    assert any("01-06 to 01-12" in w for w in annual_res["warnings"])

    monthly_res = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="loads",
        period="monthly",
        unit_preference="MWh",
    )
    assert monthly_res["status"] == "ok"
    mtr = monthly_res["time_range"]
    assert mtr["is_annual"] is False
    assert mtr["months"] == [1]
    assert mtr["start_date"] == "01-06"
    assert mtr["end_date"] == "01-12"

    ann_by_cat = _metrics_by_name(annual_res)
    mon_by_cat = _metrics_by_name(monthly_res)
    assert {"heating", "cooling", "lighting", "equipment"} <= set(ann_by_cat)
    for cat in ("heating", "cooling", "lighting", "equipment"):
        assert mon_by_cat[cat]["months"] == [1]
        assert len(mon_by_cat[cat]["value"]) == 1
        assert mon_by_cat[cat]["unit"] == "MWh"
        assert sum(mon_by_cat[cat]["value"]) == pytest.approx(ann_by_cat[cat]["value"], rel=1e-9)


def test_short_period_non_january_months_preserve_calendar_month_indices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    garden_root, target = _seed_energy_run(
        tmp_path,
        run_id="jul_aug_short",
        units="si",
        sql_fixture=_SHORT_SQL,
    )
    ap = AnalysisPeriod(st_month=7, st_day=10, end_month=8, end_day=5)
    header = Header(Energy(), "kWh", ap, metadata={"Zone": "OFFICE_1"})
    hourly = HourlyContinuousCollection(header, [2.0] * len(ap.datetimes))
    fake_sql = SimpleNamespace(
        available_outputs=("Zone Ideal Loads Supply Air Total Cooling Energy",),
        available_outputs_info=({"output_name": "Zone Ideal Loads Supply Air Total Cooling Energy", "units": "kWh"},),
        run_periods=(ap,),
        run_period_names=("SUMMER_STUDY",),
        reporting_frequency="Hourly",
        data_collections_by_output_name=lambda name: [hourly] if "Cooling" in name else [],
    )
    sql_path = garden_root / "runs" / "energy" / "jul_aug_short" / "openstudio" / "run" / "eplusout.sql"
    record = annual._run_record_by_id(garden_root, "jul_aug_short")
    monkeypatch.setattr(summary, "_sql_result", lambda **kw: ("jul_aug_short", sql_path, fake_sql, record))

    annual_res = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="loads",
        period="annual",
        unit_preference="MWh",
    )
    monthly_res = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="loads",
        period="monthly",
        unit_preference="MWh",
    )

    cool_ann = _metrics_by_name(annual_res)["cooling"]
    cool_mon = _metrics_by_name(monthly_res)["cooling"]
    assert cool_mon["months"] == [7, 8]
    assert monthly_res["time_range"]["months"] == [7, 8]
    assert monthly_res["time_range"]["start_date"] == "07-10"
    assert monthly_res["time_range"]["end_date"] == "08-05"
    assert monthly_res["time_range"]["is_annual"] is False
    # 22 days in July (528 h * 2 kWh = 1.056 MWh), 5 days in August (120 h * 2 kWh = 0.240 MWh)
    assert cool_mon["value"] == pytest.approx([1.056, 0.240], rel=1e-9)
    assert sum(cool_mon["value"]) == pytest.approx(cool_ann["value"], rel=1e-9)


# ---------------------------------------------------------------------------
# 5. No-data and missing-value cases
# ---------------------------------------------------------------------------


def test_no_data_and_missing_value_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Missing eui.json and missing sql
    garden_root, empty_target = _seed_energy_run(
        tmp_path,
        run_id="empty_run",
        units="si",
        eui_payload=None,
        sql_fixture=None,
        include_err=False,
    )
    no_eui = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=empty_target,
        summary_kind="energy_use",
    )
    assert no_eui["status"] == "blocked"
    assert no_eui["metrics"] == []
    assert no_eui["time_range"]["coverage"] == "unavailable"

    no_sql_monthly = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=empty_target,
        summary_kind="loads",
        period="monthly",
    )
    assert no_sql_monthly["status"] == "blocked"
    assert no_sql_monthly["metrics"] == []
    assert no_sql_monthly["time_range"]["months"] == []
    assert no_sql_monthly["time_range"]["coverage"] == "unavailable"

    # Non-numeric eui payload -> blocked
    _, bad_eui_target = _seed_energy_run(
        tmp_path,
        run_id="bad_eui_run",
        units="si",
        eui_payload={"eui": None, "total_energy": 0},
        sql_fixture=None,
    )
    bad_eui = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=bad_eui_target,
        summary_kind="energy_use",
    )
    assert bad_eui["status"] == "blocked"
    assert bad_eui["metrics"] == []

    # SQL exists, but collections are all-NaN -> blocked; partial NaN -> reported with missing_count
    _, nan_target = _seed_energy_run(
        tmp_path,
        run_id="nan_run",
        units="si",
        sql_fixture=_SHORT_SQL,
    )
    sql_path = garden_root / "runs" / "energy" / "nan_run" / "openstudio" / "run" / "eplusout.sql"
    record = annual._run_record_by_id(garden_root, "nan_run")
    ap = AnalysisPeriod(st_month=1, st_day=1, end_month=1, end_day=1)
    all_nan_coll = SimpleNamespace(
        values=[math.nan, None],
        header=SimpleNamespace(unit="kWh", analysis_period=ap, metadata={"Zone": "Z1"}),
    )
    all_nan_sql = SimpleNamespace(
        available_outputs=("Zone Ideal Loads Supply Air Total Heating Energy",),
        available_outputs_info=({"output_name": "Zone Ideal Loads Supply Air Total Heating Energy", "units": "kWh"},),
        run_periods=(ap,),
        run_period_names=("DAY1",),
        reporting_frequency="Hourly",
        data_collections_by_output_name=lambda name: [all_nan_coll],
    )
    monkeypatch.setattr(summary, "_sql_result", lambda **kw: ("nan_run", sql_path, all_nan_sql, record))
    blocked_nan = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=nan_target,
        summary_kind="loads",
        period="annual",
    )
    assert blocked_nan["status"] == "blocked"
    assert blocked_nan["metrics"] == []

    partial_nan_coll = SimpleNamespace(
        values=[100.0, math.nan, None, 200.0],
        header=SimpleNamespace(unit="kWh", analysis_period=ap, metadata={"Zone": "Z1"}),
    )
    partial_nan_sql = SimpleNamespace(
        available_outputs=("Zone Ideal Loads Supply Air Total Heating Energy",),
        available_outputs_info=({"output_name": "Zone Ideal Loads Supply Air Total Heating Energy", "units": "kWh"},),
        run_periods=(ap,),
        run_period_names=("DAY1",),
        reporting_frequency="Hourly",
        data_collections_by_output_name=lambda name: [partial_nan_coll],
    )
    monkeypatch.setattr(summary, "_sql_result", lambda **kw: ("nan_run", sql_path, partial_nan_sql, record))
    partial_res = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=nan_target,
        summary_kind="loads",
        period="annual",
        unit_preference="MWh",
    )
    assert partial_res["status"] == "ok"
    heat = _metrics_by_name(partial_res)["heating"]
    assert heat["raw_value"] == pytest.approx(300.0)
    assert heat["value"] == pytest.approx(0.3)
    assert heat["unit"] == "MWh"
    assert heat["has_missing_values"] is True
    assert heat["missing_count"] == 2


# ---------------------------------------------------------------------------
# 6. peaks, load_balance (IP floor area normalization), and generation units
# ---------------------------------------------------------------------------


def test_peaks_and_generation_unit_conversions(tmp_path: Path) -> None:
    garden_root, target = _seed_energy_run(
        tmp_path,
        run_id="peaks_gen_run",
        units="si",
        sql_fixture=_ANNUAL_SQL,
        include_zsz=True,
    )

    peaks_w = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="peaks",
    )
    peaks_kw = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="peaks",
        unit_preference="kW",
    )
    peaks_ip = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="peaks",
        unit_preference="ip",
    )
    w_heat = _metrics_by_name(peaks_w)["heating_peak"]
    kw_heat = _metrics_by_name(peaks_kw)["heating_peak"]
    ip_heat = _metrics_by_name(peaks_ip)["heating_peak"]
    assert kw_heat["unit"] == "kW"
    assert kw_heat["value"] == pytest.approx(w_heat["value"] / 1000.0, rel=1e-9)
    assert kw_heat["coincident_peak"] == pytest.approx(w_heat["coincident_peak"] / 1000.0, rel=1e-9)
    assert ip_heat["unit"] == "Btu/h"
    assert ip_heat["value"] == pytest.approx(
        Power().to_unit([w_heat["value"]], "Btu/h", "W")[0],
        rel=1e-9,
    )

    gen_kwh = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="generation",
    )
    gen_mwh = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="generation",
        unit_preference="MWh",
    )
    for name in ("total_production", "total_consumption"):
        assert _metrics_by_name(gen_mwh)[name]["unit"] == "MWh"
        assert _metrics_by_name(gen_mwh)[name]["value"] == pytest.approx(
            _metrics_by_name(gen_kwh)[name]["value"] / 1000.0,
            rel=1e-9,
        )


def test_load_balance_respects_ip_floor_area_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    garden_root, target = _seed_energy_run(
        tmp_path,
        run_id="lb_ip_area",
        units="ip",
        sql_fixture=_SHORT_SQL,
    )
    ap = AnalysisPeriod(st_month=1, st_day=6, end_month=1, end_day=12)
    heat_coll = HourlyContinuousCollection(Header(Energy(), "kWh", ap), [10.0] * len(ap.datetimes))
    fake_lb = SimpleNamespace(
        heating=heat_coll,
        cooling=None,
        lighting=None,
        electric_equip=None,
        gas_equip=None,
        process=None,
        service_hot_water=None,
        people=None,
        solar=None,
        infiltration=None,
        mech_ventilation=None,
        nat_ventilation=None,
        opaque_conduction=None,
        window_conduction=None,
        wall_conduction=None,
        roof_conduction=None,
        floor_conduction=None,
        storage=None,
        floor_area=516.6672,  # ft2 (48 m2)
        units="Feet",
        rooms=[SimpleNamespace(identifier="R1", zone="R1")],
    )
    fake_model = SimpleNamespace(rooms=fake_lb.rooms, units="Feet")
    monkeypatch.setattr(summary, "_resolve_honeybee_model_for_run", lambda *a, **kw: fake_model)
    monkeypatch.setattr(summary.LoadBalance, "from_sql_file", classmethod(lambda cls, m, s: fake_lb))

    res_default = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="load_balance",
    )
    heat_default = _metrics_by_name(res_default)["heating"]
    assert res_default["floor_area_unit"] == "ft²"
    assert heat_default["normalized_unit"] == "kWh/ft²"
    assert heat_default["normalized_value"] == pytest.approx(1680.0 / 516.6672, rel=1e-6)
    assert res_default["time_range"]["is_annual"] is False
    assert res_default["time_range"]["start_date"] == "01-06"
    assert res_default["time_range"]["end_date"] == "01-12"

    res_si = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="load_balance",
        unit_preference="si",
    )
    heat_si = _metrics_by_name(res_si)["heating"]
    assert heat_si["normalized_unit"] == "kWh/m²"
    assert heat_si["normalized_value"] == pytest.approx(1680.0 / 48.0, rel=1e-5)

    res_ip = summary.summarize_energy_results(
        garden_root=str(garden_root),
        run_target=target,
        summary_kind="load_balance",
        unit_preference="ip",
    )
    heat_ip = _metrics_by_name(res_ip)["heating"]
    assert heat_ip["unit"] == "kBtu"
    assert heat_ip["normalized_unit"] == "kBtu/ft²"
    expected_kbtu = Energy().to_unit([1680.0], "kBtu", "kWh")[0]
    assert heat_ip["normalized_value"] == pytest.approx(expected_kbtu / 516.6672, rel=1e-5)
    # Cross-check SI/IP normalized equivalence via upstream EnergyIntensity!
    expected_eui_ip = EnergyIntensity().to_unit([heat_si["normalized_value"]], "kBtu/ft2", "kWh/m2")[0]
    assert heat_ip["normalized_value"] == pytest.approx(expected_eui_ip, rel=1e-4)
