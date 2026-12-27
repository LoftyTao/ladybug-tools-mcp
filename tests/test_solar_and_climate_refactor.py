"""Regression and feature tests for Solar Studies refactoring, Climate/Comfort P0 fixes, and Ladybug SDK alignment."""

from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any

from fastmcp import Client, FastMCP
from ladybug.analysisperiod import AnalysisPeriod
from ladybug.datacollection import DailyCollection, HourlyContinuousCollection
from ladybug.datatype.energyflux import Irradiance
from ladybug.datatype.energyintensity import EnergyIntensity
from ladybug.datatype.fraction import RelativeHumidity
from ladybug.datatype.speed import AirSpeed, WindSpeed
from ladybug.datatype.temperature import (
    DryBulbTemperature,
    OperativeTemperature,
    PrevailingOutdoorTemperature,
    WetBulbTemperature,
)
from ladybug.header import Header
from ladybug.wea import Wea
from ladybug_geometry.geometry3d import Face3D, Point3D
from ladybug_radiance.config import folders as lb_radiance_folders
from ladybug_radiance.skymatrix import SkyMatrix
from ladybug_radiance.study.radiation import RadiationStudy
import pytest

from garden.climate_calc import calculate_directional_irradiance, climate_calc
from garden.comfort import (
    calculate_adaptive,
    calculate_passive_strategy,
    calculate_pmv,
    calculate_utci,
)
from garden.data_collection import (
    analyze_data_collection,
    load_data_collection,
    save_data_collection,
)
from garden.manifest import GardenManifest
from garden.solar_studies import (
    _radiance_cwd_guard,
    run_radiation_study_batch,
    run_solar_geometry_study,
)
from garden.visualize.artifacts import load_visualization_set
from garden.visualize.psychrometric_chart import (
    adaptive_chart_to_visualization_set,
    psychrometric_chart_to_visualization_set,
)
from ladybug_tools_mcp.registry import register_tools

REPO_ROOT = Path(__file__).resolve().parents[1]
CHICAGO_EPW = (
    REPO_ROOT / "resources" / "ladybug" / "tests" / "assets" / "epw" / "chicago.epw"
)


def _init_garden(tmp_path: Path, name: str = "solar_climate_test") -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    GardenManifest.new(name).write(root)
    return root


def _copy_chicago_epw(garden_root: Path) -> Path:
    weather_dir = garden_root / "weather"
    weather_dir.mkdir(parents=True, exist_ok=True)
    epw_dst = weather_dir / "chicago.epw"
    shutil.copy2(CHICAGO_EPW, epw_dst)
    return epw_dst


def _make_hourly_target(
    garden_root: Path,
    *,
    identifier: str,
    data_type: Any,
    unit: str,
    values: list[float],
    st_day: int = 1,
    end_day: int = 1,
    timestep: int = 1,
) -> dict[str, Any]:
    ap = AnalysisPeriod(
        st_month=1,
        st_day=st_day,
        st_hour=0,
        end_month=1,
        end_day=end_day,
        end_hour=23,
        timestep=timestep,
    )
    col = HourlyContinuousCollection(Header(data_type, unit, ap), values)
    saved = save_data_collection(
        garden_root=garden_root,
        data_collection=col,
        identifier=identifier,
    )
    return saved["target"]


def _parse_tool_result(res: Any) -> dict[str, Any]:
    data = getattr(res, "data", None)
    if isinstance(data, dict):
        return data
    for block in getattr(res, "content", []) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip():
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
    raise AssertionError(f"Unable to parse FastMCP tool result: {res!r}")


async def _call(client: Client, name: str, args: dict[str, Any]) -> dict[str, Any]:
    res = await client.call_tool(name, args)
    return _parse_tool_result(res)


# ---------------------------------------------------------------------------
# 1. P0 Psychrometrics dual-output overwrite & input validation
# ---------------------------------------------------------------------------


def test_psychrometrics_dual_output_explicit_identifier_no_overwrite(
    tmp_path: Path,
) -> None:
    """Explicit identifier on dual-output psychrometrics disambiguates files and preserves units/values."""
    root = _init_garden(tmp_path, "psy_dual")
    wb_c = _make_hourly_target(
        root,
        identifier="wb_c",
        data_type=WetBulbTemperature(),
        unit="C",
        values=[20.0] * 24,
    )
    rh = _make_hourly_target(
        root,
        identifier="rh",
        data_type=RelativeHumidity(),
        unit="%",
        values=[50.0] * 24,
    )

    scalar_ref = climate_calc(
        garden_root=str(root),
        action="psychrometrics",
        operation="db_temp_and_hr_from_wb_rh",
        inputs={"wb": 20.0, "rh": 50.0},
    )

    res = climate_calc(
        garden_root=str(root),
        action="psychrometrics",
        operation="db_temp_and_hr_from_wb_rh",
        inputs={"wb": wb_c, "rh": rh},
        identifier="office",
        return_data_collection=True,
    )

    targets = res["data_collection_targets"]
    db_target = targets["dry_bulb_temperature"]
    hr_target = targets["humidity_ratio"]
    assert db_target["path"] != hr_target["path"]
    assert db_target["identifier"] == "office_db"
    assert hr_target["identifier"] == "office_hr"

    db_col = load_data_collection(garden_root=root, data_collection_target=db_target)
    hr_col = load_data_collection(garden_root=root, data_collection_target=hr_target)
    assert db_col.header.unit == "C"
    assert hr_col.header.unit == "fraction"
    assert db_col.values[0] == pytest.approx(
        scalar_ref["dry_bulb_temperature"], rel=1e-6
    )
    assert hr_col.values[0] == pytest.approx(scalar_ref["humidity_ratio"], rel=1e-6)
    assert "dry_bulb_temperature" in res["data_collections"]
    assert "humidity_ratio" in res["data_collections"]


def test_psychrometrics_rejects_misaligned_timelines_and_normalizes_ip_units(
    tmp_path: Path,
) -> None:
    """Psychrometrics rejects same-length misaligned timelines and normalizes F to C before calling SDK."""
    root = _init_garden(tmp_path, "psy_validate")
    wb_day1_c = _make_hourly_target(
        root,
        identifier="wb_day1_c",
        data_type=WetBulbTemperature(),
        unit="C",
        values=[20.0] * 24,
        st_day=1,
        end_day=1,
    )
    wb_day1_f = _make_hourly_target(
        root,
        identifier="wb_day1_f",
        data_type=WetBulbTemperature(),
        unit="F",
        values=[68.0] * 24,
        st_day=1,
        end_day=1,
    )
    rh_day1 = _make_hourly_target(
        root,
        identifier="rh_day1",
        data_type=RelativeHumidity(),
        unit="%",
        values=[50.0] * 24,
        st_day=1,
        end_day=1,
    )
    rh_day2 = _make_hourly_target(
        root,
        identifier="rh_day2",
        data_type=RelativeHumidity(),
        unit="%",
        values=[50.0] * 24,
        st_day=2,
        end_day=2,
    )

    with pytest.raises(ValueError, match="not time-aligned"):
        climate_calc(
            garden_root=str(root),
            action="psychrometrics",
            operation="db_temp_and_hr_from_wb_rh",
            inputs={"wb": wb_day1_c, "rh": rh_day2},
            identifier="misaligned",
        )

    out_c = climate_calc(
        garden_root=str(root),
        action="psychrometrics",
        operation="db_temp_and_hr_from_wb_rh",
        inputs={"wb": wb_day1_c, "rh": rh_day1},
        identifier="si_ref",
    )
    out_f = climate_calc(
        garden_root=str(root),
        action="psychrometrics",
        operation="db_temp_and_hr_from_wb_rh",
        inputs={"wb": wb_day1_f, "rh": rh_day1},
        identifier="ip_norm",
    )
    db_c = load_data_collection(
        garden_root=root,
        data_collection_target=out_c["targets"]["dry_bulb_temperature"],
    )
    db_f = load_data_collection(
        garden_root=root,
        data_collection_target=out_f["targets"]["dry_bulb_temperature"],
    )
    hr_c = load_data_collection(
        garden_root=root,
        data_collection_target=out_c["targets"]["humidity_ratio"],
    )
    hr_f = load_data_collection(
        garden_root=root,
        data_collection_target=out_f["targets"]["humidity_ratio"],
    )
    assert db_f.values[0] == pytest.approx(db_c.values[0], rel=1e-6)
    assert hr_f.values[0] == pytest.approx(hr_c.values[0], rel=1e-6)


# ---------------------------------------------------------------------------
# 2. P0 Thermal Comfort vs Psychrometric / Adaptive Chart Consistency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operative_c", [29.0, 30.0])
def test_adaptive_comfort_and_adaptive_chart_consistent_with_variable_wind(
    tmp_path: Path, operative_c: float
) -> None:
    """Variable wind speed yields identical hourly comfort % (50%) in calculate_adaptive and adaptive_chart."""
    root = _init_garden(tmp_path, f"adp_{int(operative_c)}")
    outdoor = _make_hourly_target(
        root,
        identifier="outdoor",
        data_type=PrevailingOutdoorTemperature(),
        unit="C",
        values=[25.0] * 24,
    )
    operative = _make_hourly_target(
        root,
        identifier="operative",
        data_type=OperativeTemperature(),
        unit="C",
        values=[operative_c] * 24,
    )
    wind = _make_hourly_target(
        root,
        identifier="wind",
        data_type=AirSpeed(),
        unit="m/s",
        values=[0.1, 1.3] * 12,
    )

    calc = calculate_adaptive(
        garden_root=str(root),
        outdoor_temperature_target=outdoor,
        operative_temperature_target=operative,
        air_speed_target=wind,
        identifier="calc_adp",
    )
    chart = adaptive_chart_to_visualization_set(
        garden_root=str(root),
        outdoor_temperature_target=outdoor,
        operative_temperature_target=operative,
        air_speed_target=wind,
        name="chart_adp",
        return_visualization_set=False,
    )

    calc_pct = calc["summary_view"]["percentages"]
    chart_pct = chart["summary_view"]["comfort_percentages"]
    assert calc_pct["comfortable"] == pytest.approx(50.0, abs=1e-6)
    assert chart_pct["comfortable"] == pytest.approx(calc_pct["comfortable"], abs=1e-6)
    assert chart_pct["uncomfortable"] == pytest.approx(
        calc_pct["uncomfortable"], abs=1e-6
    )
    assert chart_pct["hot"] == pytest.approx(calc_pct["hot"], abs=1e-6)
    assert chart_pct["cold"] == pytest.approx(calc_pct["cold"], abs=1e-6)
    assert chart["summary_view"]["comfort_percentages_source"] == "hourly_adaptive_model"
    assert chart["summary_view"]["chart_boundary_representative_air_speed"] == pytest.approx(
        0.7, abs=1e-6
    )
    assert chart["summary_view"]["air_speed_varies_hourly"] is True
    pstats = chart["summary_view"]["passive_strategy_statistics"]
    assert pstats["adaptive_fan_comfort_percent"] >= chart_pct["comfortable"]


def test_pmv_and_utci_psychrometric_chart_consistent_with_variable_wind(
    tmp_path: Path,
) -> None:
    """Variable wind speed on psychrometric_chart matches hourly calculate_pmv and calculate_utci (50%)."""
    root = _init_garden(tmp_path, "psy_wind_consistency")
    rh = _make_hourly_target(
        root,
        identifier="rh_50",
        data_type=RelativeHumidity(),
        unit="%",
        values=[50.0] * 24,
    )

    # PMV case: 29 C with air_speed alternating [0.1, 1.3] m/s -> 50% hourly vs 0% average-speed polygon
    ta_pmv = _make_hourly_target(
        root,
        identifier="ta_29",
        data_type=DryBulbTemperature(),
        unit="C",
        values=[29.0] * 24,
    )
    air_speed = _make_hourly_target(
        root,
        identifier="air_spd",
        data_type=AirSpeed(),
        unit="m/s",
        values=[0.1, 1.3] * 12,
    )
    pmv_calc = calculate_pmv(
        garden_root=str(root),
        air_temperature_target=ta_pmv,
        relative_humidity_target=rh,
        air_speed=air_speed,
        identifier="pmv_var_wind",
    )
    pmv_chart = psychrometric_chart_to_visualization_set(
        garden_root=str(root),
        temperature_target=ta_pmv,
        relative_humidity_target=rh,
        air_speed_target=air_speed,
        comfort_polygon={"model": "pmv"},
        name="psy_pmv_var_wind",
        return_visualization_set=False,
    )
    assert pmv_calc["summary_view"]["percentages"]["comfortable"] == pytest.approx(
        50.0, abs=1e-6
    )
    assert pmv_chart["summary_view"]["comfort_polygon"][
        "baseline_comfort_percent"
    ] == pytest.approx(50.0, abs=1e-6)
    assert pmv_chart["summary_view"]["comfort_percentages"][
        "comfortable"
    ] == pytest.approx(50.0, abs=1e-6)
    assert (
        pmv_chart["summary_view"]["comfort_polygon"]["comfort_statistics_source"]
        == "hourly_pmv_model"
    )
    assert pmv_chart["summary_view"]["comfort_polygon"][
        "total_comfort_percent"
    ] >= pmv_chart["summary_view"]["comfort_polygon"]["baseline_comfort_percent"]

    # UTCI case: 14 C and 15 C with wind [0.5, 6.0] m/s -> 50% hourly vs 0%/100% avg-speed polygon
    wind_utci = _make_hourly_target(
        root,
        identifier="wind_utci",
        data_type=WindSpeed(),
        unit="m/s",
        values=[0.5, 6.0] * 12,
    )
    for t_c in (14.0, 15.0):
        ta_utci = _make_hourly_target(
            root,
            identifier=f"ta_utci_{int(t_c)}",
            data_type=DryBulbTemperature(),
            unit="C",
            values=[t_c] * 24,
        )
        utci_calc = calculate_utci(
            garden_root=str(root),
            air_temperature_target=ta_utci,
            relative_humidity_target=rh,
            wind_speed_target=wind_utci,
            identifier=f"utci_calc_{int(t_c)}",
        )
        utci_chart = psychrometric_chart_to_visualization_set(
            garden_root=str(root),
            temperature_target=ta_utci,
            relative_humidity_target=rh,
            wind_speed_target=wind_utci,
            comfort_polygon={"model": "utci"},
            include_passive_strategies=False,
            name=f"psy_utci_{int(t_c)}",
            return_visualization_set=False,
        )
        assert utci_calc["summary_view"]["percentages"]["comfortable"] == pytest.approx(
            50.0, abs=1e-6
        )
        assert utci_chart["summary_view"]["comfort_polygon"][
            "baseline_comfort_percent"
        ] == pytest.approx(50.0, abs=1e-6)
        assert utci_chart["summary_view"]["comfort_percentages"][
            "comfortable"
        ] == pytest.approx(50.0, abs=1e-6)
        assert (
            utci_chart["summary_view"]["comfort_polygon"]["comfort_statistics_source"]
            == "hourly_utci_model"
        )


# ---------------------------------------------------------------------------
# 3. DataCollection Area De-Normalization (LB011) + Degree-Days / Daily Fix
# ---------------------------------------------------------------------------


def test_data_collection_aggregate_by_area_and_roundtrip(tmp_path: Path) -> None:
    """LB011: aggregate_by_area converts 2 kWh/m2 * 5 m2 -> 10 kWh and round-trips via normalize_by_area."""
    root = _init_garden(tmp_path, "area_denorm")
    eui_target = _make_hourly_target(
        root,
        identifier="eui_series",
        data_type=EnergyIntensity(),
        unit="kWh/m2",
        values=[2.0] * 24,
    )

    mcp = FastMCP("area-denorm-test", strict_input_validation=True)
    register_tools(mcp)

    async def _run() -> None:
        async with Client(mcp) as client:
            tot_res = await _call(
                client,
                "LB_Analyze_Data_Collection",
                {
                    "garden_root": str(root),
                    "action": "aggregate",
                    "operation": "aggregate_by_area",
                    "area": 5.0,
                    "area_unit": "m2",
                    "data_collection_target": eui_target,
                    "identifier": "total_energy",
                    "return_data_collection": True,
                },
            )
            assert tot_res["summary_view"]["unit"] == "kWh"
            assert tot_res["summary_view"]["average"] == pytest.approx(10.0, rel=1e-6)
            assert tot_res["summary_view"]["total"] == pytest.approx(240.0, rel=1e-6)

            reloaded = load_data_collection(
                garden_root=root, data_collection_target=tot_res["target"]
            )
            assert reloaded.header.unit == "kWh"
            assert reloaded.values[0] == pytest.approx(10.0, rel=1e-6)

            back_res = await _call(
                client,
                "LB_Analyze_Data_Collection",
                {
                    "garden_root": str(root),
                    "action": "aggregate",
                    "operation": "normalize_by_area",
                    "area": 5.0,
                    "area_unit": "m2",
                    "data_collection_target": tot_res["target"],
                    "identifier": "eui_roundtrip",
                },
            )
            assert back_res["summary_view"]["unit"] == "kWh/m2"
            assert back_res["summary_view"]["average"] == pytest.approx(2.0, rel=1e-6)

    asyncio.run(_run())


def test_degree_days_timestep_ip_and_daily_collection_consistency(
    tmp_path: Path,
) -> None:
    """Hourly (10C), half-hourly (10C), IP (50F), and Daily (10C) produce identical 192 degC-hr / 8 degC-day."""
    root = _init_garden(tmp_path, "degree_days_consistency")
    period = {
        "st_month": 1,
        "st_day": 1,
        "st_hour": 0,
        "end_month": 1,
        "end_day": 1,
        "end_hour": 23,
        "timestep": 1,
        "is_leap_year": False,
    }

    cases = [
        ("hourly_c", "HourlyContinuous", "C", [10.0] * 24, {**period, "timestep": 1}),
        ("half_c", "HourlyContinuous", "C", [10.0] * 48, {**period, "timestep": 2}),
        ("hourly_f", "HourlyContinuous", "F", [50.0] * 24, {**period, "timestep": 1}),
        ("daily_c", "Daily", "C", [10.0], {**period, "timestep": 1}),
    ]
    for label, col_type, unit, vals, ap in cases:
        created = analyze_data_collection(
            garden_root=str(root),
            action="create",
            collection_type=col_type,
            identifier=label,
            data_type="DryBulbTemperature",
            unit=unit,
            values=vals,
            analysis_period=ap,
        )
        reloaded = load_data_collection(
            garden_root=root, data_collection_target=created["target"]
        )
        if col_type == "Daily":
            assert isinstance(reloaded, DailyCollection)

        dd = analyze_data_collection(
            garden_root=str(root),
            action="degree_days",
            data_collection_target=created["target"],
            degree_day_type="heating",
            heating_base_temperature=18.0,
            identifier=f"{label}_dd",
        )
        h_stats = dd["summary_view"]["degree_days"]["heating"]
        assert h_stats["degree_hours_total"] == pytest.approx(192.0, rel=1e-6), label
        assert h_stats["degree_days_total"] == pytest.approx(8.0, rel=1e-6), label


# ---------------------------------------------------------------------------
# 4. Directional Hourly Irradiance (LB041)
# ---------------------------------------------------------------------------


def test_directional_hourly_irradiance_two_orientations_and_passive_strategy(
    tmp_path: Path,
) -> None:
    """LB041: directional_irradiance produces 4 distinct series per orientation matching upstream Wea."""
    root = _init_garden(tmp_path, "dir_irr")
    epw_dst = _copy_chicago_epw(root)

    south_wall = calculate_directional_irradiance(
        garden_root=str(root),
        epw_path=str(epw_dst),
        altitude=0.0,
        azimuth=180.0,
        ground_reflectance=0.2,
        isotropic=True,
        identifier="south_wall",
    )
    east_tilt = climate_calc(
        garden_root=str(root),
        action="skymodel",
        operation="directional_irradiance",
        epw_path=str(epw_dst),
        inputs={
            "altitude": 45.0,
            "azimuth": 90.0,
            "ground_reflectance": 0.25,
            "isotropic": False,
        },
        identifier="east_tilt",
    )

    all_paths = [t["path"] for t in south_wall["targets"].values()] + [
        t["path"] for t in east_tilt["targets"].values()
    ]
    assert len(all_paths) == 8
    assert len(set(all_paths)) == 8

    # Verify exact hour-by-hour numerical equivalence with upstream Wea.directional_irradiance
    wea = Wea.from_epw_file(str(epw_dst))
    ref_tot, ref_dir, ref_dif, ref_ref = wea.directional_irradiance(
        altitude=0.0, azimuth=180.0, ground_reflectance=0.2, isotropic=True
    )
    for key, ref_col in (
        ("total", ref_tot),
        ("direct", ref_dir),
        ("diffuse", ref_dif),
        ("reflected", ref_ref),
    ):
        loaded = load_data_collection(
            garden_root=root, data_collection_target=south_wall["targets"][key]
        )
        assert loaded.header.unit == "W/m2"
        assert len(loaded) == len(ref_col) == 8760
        for idx in (0, 12, 4380, 4392, 8759):
            assert loaded.values[idx] == pytest.approx(ref_col.values[idx], abs=1e-6)

    # Verify total == direct + diffuse + reflected on east_tilt
    et_cols = {
        k: load_data_collection(garden_root=root, data_collection_target=tgt)
        for k, tgt in east_tilt["targets"].items()
    }
    for idx in (12, 2000, 4392, 6500):
        assert et_cols["total"].values[idx] == pytest.approx(
            et_cols["direct"].values[idx]
            + et_cols["diffuse"].values[idx]
            + et_cols["reflected"].values[idx],
            abs=1e-6,
        )

    # Verify direct downstream consumption in passive_strategy
    ps = calculate_passive_strategy(
        garden_root=str(root),
        epw_path=str(epw_dst),
        incident_irradiance_target=south_wall["target"],
        strategies=["passive_solar"],
        identifier="ps_south_wall",
    )
    assert ps["summary_view"]["strategy_percents"]["passive_solar"] > 0.0
    assert (
        ps["summary_view"]["strategy_details"]["passive_solar"]["evaluation_mode"]
        == "passive_solar_annual"
    )


# ---------------------------------------------------------------------------
# 5. Solar Studies Refactor, Thread/CWD Lock & Batch Radiation Reuse (LB087)
# ---------------------------------------------------------------------------


def test_radiance_cwd_guard_serializes_concurrent_chdir() -> None:
    """Concurrent threads entering _radiance_cwd_guard never observe each other's cwd mutations."""
    initial_cwd = Path.cwd().resolve()
    errors: list[str] = []
    observed_dirs: list[Path] = []
    lock_check = threading.Lock()

    def _worker() -> None:
        try:
            with _radiance_cwd_guard() as sim_dir:
                resolved_sim = sim_dir.resolve()
                os.chdir(resolved_sim)
                time.sleep(0.02)
                current = Path.cwd().resolve()
                if current != resolved_sim:
                    errors.append(f"Expected cwd {resolved_sim}, got {current}")
                with lock_check:
                    observed_dirs.append(resolved_sim)
        except Exception as exc:
            errors.append(repr(exc))

    threads = [threading.Thread(target=_worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(observed_dirs) == 5
    assert Path.cwd().resolve() == initial_cwd


def _make_study_quad_mesh() -> dict[str, Any]:
    face = Face3D(
        (
            Point3D(0.0, 0.0, 0.0),
            Point3D(4.0, 0.0, 0.0),
            Point3D(4.0, 4.0, 0.0),
            Point3D(0.0, 4.0, 0.0),
        )
    )
    return face.mesh_grid(2.0).to_dict()


def _make_shading_wall(y: float = 0.0, height: float = 3.0) -> dict[str, Any]:
    return Face3D(
        (
            Point3D(-1.0, y, 0.0),
            Point3D(5.0, y, 0.0),
            Point3D(5.0, y, height),
            Point3D(-1.0, y, height),
        )
    ).to_dict()


def test_radiation_batch_reuses_intersection_matrix_and_rebuilds_on_north_or_geometry_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LB087: In-batch RadiationStudy reuses intersection matrix when invariant, rebuilds on north/geometry/density change."""
    root = _init_garden(tmp_path, "rad_batch_mock")
    epw_dst = _copy_chicago_epw(root)
    mesh_dict = _make_study_quad_mesh()
    wall_a = _make_shading_wall(y=0.0, height=3.0)
    wall_b = _make_shading_wall(y=0.0, height=5.0)

    # Deterministic mock of SkyMatrix.data & sky_intersection_matrix so this test validates
    # exact reuse/rebuild counts & numerical dependence on north/geometry/density offline.
    def _fake_sky_data(self: SkyMatrix) -> tuple[Any, list[float], list[float]]:
        n_patches = 577 if self.high_density else 145
        hoys = getattr(getattr(self, "wea", None), "hoys", ()) or (0.0,)
        scale = 1.0 + (float(hoys[0]) / 8760.0)
        direct = [scale * (1.0 + (i % 5) * 0.1) for i in range(n_patches)]
        diffuse = [0.5 * scale for _ in range(n_patches)]
        meta = [self.wea.location, 1, 1, 0, 12, 31, 23, 1]
        return (meta, direct, diffuse)

    compute_calls: list[tuple[float, bool, int]] = []

    def _fake_compute_intersection_matrix(self: RadiationStudy) -> None:
        n_patches = 577 if self.sky_matrix.high_density else 145
        north_factor = 1.0 + (float(self.sky_matrix.north) / 360.0)
        ctx_factor = 0.8 if len(self.context_geometry) > 0 else 1.0
        # Distinct matrix per (north, density, context geometry)
        h_z = (
            max(v.z for v in self.context_geometry[0].vertices)
            if self.context_geometry
            else 0.0
        )
        weight = (0.01 * north_factor * ctx_factor) / (1.0 + 0.05 * h_z)
        self._intersection_matrix = [
            [weight] * (2 * n_patches) for _ in self.study_points
        ]
        compute_calls.append(
            (float(self.sky_matrix.north), bool(self.sky_matrix.high_density), len(self.study_points))
        )

    monkeypatch.setattr(SkyMatrix, "data", property(_fake_sky_data))
    monkeypatch.setattr(
        RadiationStudy,
        "_compute_intersection_matrix",
        _fake_compute_intersection_matrix,
    )

    batch = run_solar_geometry_study(
        garden_root=str(root),
        study_type="radiation_batch",
        study_mesh=mesh_dict,
        context_geometry=[wall_a],
        epw_path=str(epw_dst),
        include_values=True,
        return_visualization_set=False,
        name="seasonal_batch",
        sky_specs=[
            {"name": "june_n0", "hoys": list(range(171 * 24, 172 * 24)), "north_angle": 0.0},
            {"name": "dec_n0", "hoys": list(range(354 * 24, 355 * 24)), "north_angle": 0.0},
            {"name": "dec_n90", "hoys": list(range(354 * 24, 355 * 24)), "north_angle": 90.0},
            {
                "name": "dec_n90_wall_b",
                "hoys": list(range(354 * 24, 355 * 24)),
                "north_angle": 90.0,
                "context_geometry": [wall_b],
            },
            {
                "name": "dec_n90_hd",
                "hoys": list(range(354 * 24, 355 * 24)),
                "north_angle": 90.0,
                "context_geometry": [wall_b],
                "high_density": True,
            },
        ],
    )

    sv = batch["summary_view"]
    assert sv["study_type"] == "radiation_batch"
    assert sv["case_count"] == 5
    assert sv["intersection_rebuilds"] == 4
    assert sv["intersection_reuses"] == 1
    assert len(compute_calls) == 4

    cases_by_label = {c["label"]: c for c in sv["cases"]}
    assert cases_by_label["june_n0"]["reused_intersection_matrix"] is False
    assert cases_by_label["dec_n0"]["reused_intersection_matrix"] is True
    assert cases_by_label["dec_n90"]["reused_intersection_matrix"] is False
    assert cases_by_label["dec_n90_wall_b"]["reused_intersection_matrix"] is False
    assert cases_by_label["dec_n90_hd"]["reused_intersection_matrix"] is False

    # North rotation and context change must alter radiation results (no stale reuse)
    assert cases_by_label["dec_n90"]["mean"] != pytest.approx(
        cases_by_label["dec_n0"]["mean"], rel=1e-4
    )
    assert cases_by_label["dec_n90_wall_b"]["mean"] != pytest.approx(
        cases_by_label["dec_n90"]["mean"], rel=1e-4
    )

    # All 5 VisualizationSets have distinct paths and reopen cleanly
    vis_paths = [t["path"] for t in batch["visualization_set_targets"].values()]
    assert len(vis_paths) == 5
    assert len(set(vis_paths)) == 5
    for tgt in batch["visualization_set_targets"].values():
        loaded_vs = load_visualization_set(
            garden_root=str(root), visualization_set_target=tgt
        )
        assert loaded_vs["type"] == "VisualizationSet"


@pytest.mark.skipif(
    not lb_radiance_folders.radbin_path,
    reason="Radiance binary not configured in ladybug_radiance",
)
def test_radiation_batch_real_radiance_matches_fresh_studies(tmp_path: Path) -> None:
    """Real Radiance verification: batch reuse matches fresh RadiationStudy and rebuilds on north change."""
    root = _init_garden(tmp_path, "rad_batch_real")
    epw_dst = _copy_chicago_epw(root)
    mesh_dict = _make_study_quad_mesh()
    wall_dict = _make_shading_wall(y=0.0, height=3.0)

    june_hoys = list(range(171 * 24, 172 * 24))
    dec_hoys = list(range(354 * 24, 355 * 24))

    batch = run_radiation_study_batch(
        garden_root=str(root),
        study_mesh=mesh_dict,
        context_geometry=[wall_dict],
        epw_path=str(epw_dst),
        include_values=True,
        persist_visualization_sets=True,
        name="real_batch",
        sky_specs=[
            {"name": "june_0", "hoys": june_hoys, "north_angle": 0.0},
            {"name": "dec_0", "hoys": dec_hoys, "north_angle": 0.0},
            {"name": "dec_90", "hoys": dec_hoys, "north_angle": 90.0},
        ],
    )

    sv = batch["summary_view"]
    assert sv["intersection_rebuilds"] == 2
    assert sv["intersection_reuses"] == 1
    by_label = {c["label"]: c for c in sv["cases"]}
    assert by_label["dec_0"]["reused_intersection_matrix"] is True
    assert by_label["dec_90"]["reused_intersection_matrix"] is False

    # Compare point-for-point against standalone fresh RadiationStudy runs
    ref_dec_0 = run_solar_geometry_study(
        garden_root=str(root),
        study_type="radiation",
        study_mesh=mesh_dict,
        context_geometry=[wall_dict],
        epw_path=str(epw_dst),
        hoys=dec_hoys,
        north_angle=0.0,
        include_values=True,
        return_visualization_set=False,
        name="ref_dec_0",
    )
    ref_dec_90 = run_solar_geometry_study(
        garden_root=str(root),
        study_type="radiation",
        study_mesh=mesh_dict,
        context_geometry=[wall_dict],
        epw_path=str(epw_dst),
        hoys=dec_hoys,
        north_angle=90.0,
        include_values=True,
        return_visualization_set=False,
        name="ref_dec_90",
    )

    assert by_label["dec_0"]["radiation_values"] == pytest.approx(
        ref_dec_0["summary_view"]["radiation_values"], abs=1e-6
    )
    assert by_label["dec_90"]["radiation_values"] == pytest.approx(
        ref_dec_90["summary_view"]["radiation_values"], abs=1e-6
    )
    # Verify north=90 actually differs from north=0 (catching stale matrix bug)
    diffs = [
        abs(a - b)
        for a, b in zip(
            by_label["dec_0"]["radiation_values"],
            by_label["dec_90"]["radiation_values"],
        )
    ]
    assert max(diffs) > 1e-3
