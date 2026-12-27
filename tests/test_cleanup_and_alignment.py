"""Tests for repository cleanup, single-source solver sync, recipe runner decoupling, and Radiance SDK alignment."""

from __future__ import annotations

import ast
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np
import pytest
from honeybee.model import Model
from honeybee.room import Room
from ladybug.analysisperiod import AnalysisPeriod
from ladybug.datacollection import HourlyContinuousCollection
from ladybug.datatype.speed import Speed
from ladybug.header import Header

from garden.data_collection import _load_json_collection, save_data_collection
from garden.honeybee_core.model_io import save_honeybee_model
from garden.manifest import GardenManifest, utc_now_iso
from garden.radiance import metrics, run as rad_run
from garden.radiance.run import RADIANCE_RUNS
from garden.recipes import runner as rec_runner
from garden.run_energy.annual import _ENERGY_RUNS
from garden.run_energy.parameters import create_simulation_parameter
from garden.runs_control import poll_run
from garden.store import create_garden

_REPO_ROOT = Path(__file__).resolve().parents[1]
_WEATHER_ASSETS = _REPO_ROOT / "resources" / "ladybug" / "tests" / "assets"


def _load_build_identity_module():
    spec = importlib.util.spec_from_file_location(
        "test_pyhygrothermfem_build_identity",
        _REPO_ROOT / "src" / "pyhygrothermfem_native" / "build_identity.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _copy_weather(garden_root: Path) -> tuple[str, str, dict[str, Any]]:
    epw_src = _WEATHER_ASSETS / "epw" / "chicago.epw"
    ddy_src = _WEATHER_ASSETS / "ddy" / "chicago.ddy"
    weather_dir = garden_root / "weather"
    weather_dir.mkdir(parents=True, exist_ok=True)
    epw_dst = weather_dir / epw_src.name
    ddy_dst = weather_dir / ddy_src.name
    shutil.copy2(epw_src, epw_dst)
    shutil.copy2(ddy_src, ddy_dst)
    manifest = GardenManifest.read(garden_root)
    epw_rel = f"weather/{epw_dst.name}"
    ddy_rel = f"weather/{ddy_dst.name}"
    target = {
        "target_type": "weather_file",
        "garden_id": manifest.garden_id,
        "id": epw_dst.stem,
        "epw_path": epw_rel,
        "ddy_path": ddy_rel,
    }
    return epw_rel, ddy_rel, target


def _save_simple_model(garden_root: Path, name: str = "cleanup_box") -> dict[str, Any]:
    room = Room.from_box("Room_1", width=4.0, depth=5.0, height=3.0)
    room[1].apertures_by_ratio(0.35, 0.01)
    model = Model(name, rooms=[room])
    manifest = GardenManifest.read(garden_root)
    target, _ = save_honeybee_model(
        garden_root=garden_root,
        manifest=manifest,
        model=model,
        name=name,
    )
    return target


def _register_completed_radiance_run(
    garden_root: Path,
    *,
    run_id: str,
    recipe: str,
    run_folder_rel: str,
    outputs: list[dict[str, Any]],
) -> dict[str, Any]:
    manifest = GardenManifest.read(garden_root)
    target = RADIANCE_RUNS.make_target(manifest.garden_id, run_id, recipe=recipe)
    record = {
        "run_id": run_id,
        "target": target,
        "domain": "honeybee_radiance",
        "recipe": recipe,
        "garden_id": manifest.garden_id,
        "status": "completed",
        "created_at": utc_now_iso(),
        "completed_at": utc_now_iso(),
        "run_folder": run_folder_rel,
        "outputs": outputs,
        "status_source": "test_fixture",
    }
    RADIANCE_RUNS.upsert(garden_root, record, recipe=recipe)
    return record


def _write_half_hour_daylight_fixture(
    results_dir: Path,
    *,
    grid_id: str = "office_grid",
    raw_suh: list[float],
    matrix: np.ndarray,
) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / "sun-up-hours.txt").write_text(
        "\n".join(str(h) for h in raw_suh) + "\n",
        encoding="utf-8",
    )
    grids_info = [
        {
            "full_id": grid_id,
            "name": grid_id,
            "identifier": grid_id,
            "count": int(matrix.shape[0]),
            "min": [0, 0, 0],
            "max": [3, 3, 0],
            "light_path": [["__static_apertures__"]],
        }
    ]
    (results_dir / "grids_info.json").write_text(json.dumps(grids_info), encoding="utf-8")
    total_dir = results_dir / "__static_apertures__" / "default" / "total"
    total_dir.mkdir(parents=True, exist_ok=True)
    np.save(total_dir / f"{grid_id}.npy", matrix)


# ---------------------------------------------------------------------------
# 1. Rust launcher target untracking & .gitignore
# ---------------------------------------------------------------------------


def test_launcher_target_untracked_and_ignored() -> None:
    gitignore = (_REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "scripts/distribution/launcher/target/" in [line.strip() for line in gitignore]

    tracked_target = subprocess.check_output(
        ["git", "-C", str(_REPO_ROOT), "ls-files", "scripts/distribution/launcher/target/"],
        text=True,
    ).strip()
    assert tracked_target == ""

    tracked_sources = set(
        subprocess.check_output(
            ["git", "-C", str(_REPO_ROOT), "ls-files", "scripts/distribution/launcher/"],
            text=True,
        ).splitlines()
    )
    assert "scripts/distribution/launcher/Cargo.toml" in tracked_sources
    assert "scripts/distribution/launcher/Cargo.lock" in tracked_sources
    assert "scripts/distribution/launcher/src/main.rs" in tracked_sources


# ---------------------------------------------------------------------------
# 2. Single-source solver provenance & vendor sync verification
# ---------------------------------------------------------------------------


def test_solver_vendor_sync_and_drift_detection(tmp_path: Path) -> None:
    from pyhygrothermfem_fairyfly._build_source import verified_kernel_commit

    build_identity = _load_build_identity_module()
    report = build_identity.verify_vendor_sync(_REPO_ROOT, strict=True)
    assert report["in_sync"] is True
    assert report["file_count"] == 9
    assert report["patched_files"] == ["run.py"]
    assert report["missing"] == []
    assert report["extra"] == []
    assert report["drifted"] == []

    # Compiled native provenance remains intact.
    kernel_commit = verified_kernel_commit()
    assert len(kernel_commit) == 40
    assert kernel_commit == report["kernel_commit"]

    # Build a miniature fake repo copy to verify drift detection and deterministic sync repair.
    fake_repo = tmp_path / "fake_repo"
    vendor_pkg = fake_repo / "vendor" / "pyHygroThermFEM-Fairyfly" / "pyhygrothermfem_fairyfly"
    src_pkg = fake_repo / "src" / "pyhygrothermfem_fairyfly"
    shutil.copytree(_REPO_ROOT / "vendor" / "pyHygroThermFEM-Fairyfly" / "pyhygrothermfem_fairyfly", vendor_pkg)
    (fake_repo / "vendor" / "pyHygroThermFEM-Fairyfly" / "vendor" / "HygroThermFEM").mkdir(parents=True)
    ((fake_repo / "vendor" / "pyHygroThermFEM-Fairyfly" / "vendor" / "HygroThermFEM") / "stub.txt").write_text(
        "ok", encoding="utf-8"
    )
    shutil.copytree(_REPO_ROOT / "src" / "pyhygrothermfem_fairyfly", src_pkg, ignore=shutil.ignore_patterns("*.pyd", "*.so", "__pycache__", "_build_source.json"))

    assert build_identity.verify_vendor_sync(fake_repo, strict=True)["in_sync"] is True

    # Introduce unauthorized drift and an extra file.
    (src_pkg / "errors.py").write_text("# drifted\n", encoding="utf-8")
    (src_pkg / "stray.py").write_text("# stray\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="drifted"):
        build_identity.verify_vendor_sync(fake_repo, strict=True)

    repaired = build_identity.sync_from_vendor(fake_repo)
    assert repaired["in_sync"] is True
    assert "errors.py" in repaired["updated"]
    assert "stray.py" in repaired["removed"]
    assert not (src_pkg / "stray.py").exists()


# ---------------------------------------------------------------------------
# 3. Generic recipe runner decoupling + annual-energy-use Energy domain routing
# ---------------------------------------------------------------------------


def test_recipes_runner_has_zero_private_imports_from_radiance_run() -> None:
    runner_path = _REPO_ROOT / "src" / "garden" / "recipes" / "runner.py"
    tree = ast.parse(runner_path.read_text(encoding="utf-8"))
    private_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "garden.radiance.run":
            for alias in node.names:
                if alias.name.startswith("_"):
                    private_imports.append(alias.name)
    assert private_imports == []


def test_generic_recipe_annual_energy_returns_energy_run_target_and_validates_inputs(tmp_path: Path) -> None:
    garden_root = Path(create_garden(name="energy_recipe_garden", root_dir=str(tmp_path))["garden_root"])
    model_target = _save_simple_model(garden_root, name="energy_box")
    epw_rel, ddy_rel, weather_target = _copy_weather(garden_root)

    sp_created = create_simulation_parameter(
        garden_root=str(garden_root),
        identifier="custom_sim_par",
        timestep=4,
    )
    sp_target = sp_created["target"]
    assert sp_target["target_type"] == "simulation_parameter"

    # Unknown recipe input keys must be rejected cleanly instead of silently ignored.
    with pytest.raises(ValueError, match="Unknown input"):
        rec_runner.start_generic_recipe(
            garden_root=str(garden_root),
            recipe="annual-energy-use",
            model_target=model_target,
            weather_file_target=weather_target,
            inputs={"typo-input-key": 123},
            run_id="bad_energy_key",
        )

    # Built-in annual-energy-use routes to the Energy domain run ledger and returns energy_run target.
    with mock.patch(
        "garden.run_energy.annual.submit_worker_process",
        return_value=mock.Mock(pid=7777),
    ):
        res = rec_runner.start_generic_recipe(
            garden_root=str(garden_root),
            recipe="annual-energy-use",
            model_target=model_target,
            weather_file_target=weather_target,
            sim_par=sp_target,
            inputs={"units": "si"},
            run_id="generic_annual_ep",
        )

    assert res["status"] == "running"
    assert res["target"]["target_type"] == "energy_run"
    assert res["target"]["domain"] == "honeybee_energy"
    assert res["run_target"]["target_type"] == "energy_run"
    assert res["energy_run_target"] == res["target"]
    assert "radiance_run_target" not in res
    assert _ENERGY_RUNS.get(garden_root, "generic_annual_ep") is not None
    assert RADIANCE_RUNS.get(garden_root, "generic_annual_ep") is None

    polled = poll_run(garden_root=str(garden_root), run_target=res["run_target"])
    assert polled["domain"] == "honeybee_energy"
    assert polled["run_target"]["target_type"] == "energy_run"


def test_generic_recipe_materializes_ladybug_data_collection_and_utci_schedule_category(tmp_path: Path) -> None:
    garden_root = Path(create_garden(name="dc_recipe_garden", root_dir=str(tmp_path))["garden_root"])
    model_target = _save_simple_model(garden_root, name="utci_box")
    _, _, weather_target = _copy_weather(garden_root)

    header = Header(Speed(), "m/s", AnalysisPeriod())
    dc = HourlyContinuousCollection(header, [0.25] * 8760)
    saved_dc = save_data_collection(
        garden_root=garden_root,
        data_collection=dc,
        identifier="wind_profile",
    )
    assert saved_dc["target"]["target_type"] == "ladybug_data_collection"

    captured: list[dict[str, Any]] = []

    def _fake_submit(**kwargs: Any):
        captured.append(kwargs)
        return mock.Mock(pid=8888)

    with mock.patch("garden.radiance.run.submit_worker_process", side_effect=_fake_submit):
        res = rad_run.start_radiance_simulation(
            garden_root=str(garden_root),
            recipe="utci-comfort-map",
            model_target=model_target,
            weather_file_target=weather_target,
            schedule=[1] * 8760,
            recipe_options={"wind-speed": saved_dc["target"]},
            run_id="utci_dc_run",
        )
    assert res["status"] == "running"
    req_inputs = captured[0]["request"]["inputs"]
    assert str(req_inputs["schedule"]).endswith("schedule.csv")
    assert str(req_inputs["wind-speed"]).endswith("wind_speed.csv")
    assert len(Path(req_inputs["wind-speed"]).read_text(encoding="utf-8").splitlines()) == 8760

    # Verify summarize_comfort_map_metrics surfaces UTCI category output.
    cat_dir = garden_root / "runs" / "radiance" / "utci_cat_run" / "category"
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / "office.csv").write_text("0\n1\n2\n1\n", encoding="utf-8")
    _register_completed_radiance_run(
        garden_root,
        run_id="utci_cat_done",
        recipe="utci-comfort-map",
        run_folder_rel="runs/radiance/utci_cat_run",
        outputs=[{"name": "category", "path": "runs/radiance/utci_cat_run/category"}],
    )
    comfort = metrics.summarize_comfort_map_metrics(
        garden_root=str(garden_root),
        run_id="utci_cat_done",
        save_report=False,
    )
    assert "category" in comfort["summary_view"]["metrics"]
    assert comfort["summary_view"]["metrics"]["category"]["overall"]["mean"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 4. Radiance SDK alignment: annual sensor timeseries, annual statistics, first-sun-up-hour guard
# ---------------------------------------------------------------------------


def test_radiance_annual_sensor_timeseries_and_statistics_with_first_hour_guard(tmp_path: Path) -> None:
    garden_root = Path(create_garden(name="rad_align_garden", root_dir=str(tmp_path))["garden_root"])
    raw_suh = [7.5, 8.5, 9.5, 10.5, 11.5]
    # 4 sensors x 5 sun-up hours, with strictly non-zero distinct values in column 0 (first sun-up hour!)
    matrix = np.array(
        [
            [111.0, 200.0, 300.0, 400.0, 500.0],
            [222.0, 250.0, 350.0, 450.0, 550.0],
            [333.0, 300.0, 400.0, 500.0, 600.0],
            [444.0, 350.0, 450.0, 550.0, 650.0],
        ],
        dtype=float,
    )
    results_dir = garden_root / "runs" / "radiance" / "adl_half_hour" / "results"
    _write_half_hour_daylight_fixture(results_dir, grid_id="office_grid", raw_suh=raw_suh, matrix=matrix)
    _register_completed_radiance_run(
        garden_root,
        run_id="adl_half_hour",
        recipe="annual-daylight",
        run_folder_rel="runs/radiance/adl_half_hour",
        outputs=[{"name": "results", "path": "runs/radiance/adl_half_hour/results"}],
    )

    # 4a. Extract 8760 sensor time-series for specific sensors and persist DataCollections.
    ts = metrics.extract_annual_sensor_timeseries(
        garden_root=str(garden_root),
        run_id="adl_half_hour",
        sensor_index={"office_grid": [0, 3]},
        save_data_collections=True,
        include_values=True,
    )
    assert ts["report"]["status"] == "ok"
    assert ts["summary_view"]["time_basis"]["has_half_hour_offset"] is True
    assert ts["summary_view"]["time_basis"]["raw_first_hoy"] == pytest.approx(7.5)
    assert ts["summary_view"]["time_basis"]["sdk_first_hoy"] == pytest.approx(7.0)
    sensors = ts["summary_view"]["grids"]["office_grid"]["sensors"]
    assert len(sensors) == 2
    assert sensors[0]["sensor_index"] == 0
    assert sensors[0]["value_count"] == 8760
    assert sensors[0]["values"][7] == pytest.approx(111.0)
    assert sensors[0]["values"][11] == pytest.approx(500.0)
    assert sensors[0]["values"][0] == pytest.approx(0.0)
    assert sensors[1]["sensor_index"] == 3
    assert sensors[1]["values"][7] == pytest.approx(444.0)
    assert len(ts["data_collection_targets"]) == 2
    reloaded = _load_json_collection(garden_root / ts["data_collection_targets"][0]["path"])
    assert len(reloaded.values) == 8760
    assert reloaded.values[7] == pytest.approx(111.0)

    # Bounds validation on sensor_index.
    with pytest.raises(ValueError, match="out of range"):
        metrics.extract_annual_sensor_timeseries(
            garden_root=str(garden_root),
            run_id="adl_half_hour",
            sensor_index=[99],
        )

    # 4b. First-sun-up-hour guard: both raw HOY 7.5 AND SDK integer HOY 7.0 MUST return column 0 (NOT zeros!).
    for requested_hoy, expected_basis in ((7.5, "raw_sun_up_hours"), (7.0, "sdk_hourly")):
        pit_first = metrics.compute_annual_radiance_statistics(
            garden_root=str(garden_root),
            run_id="adl_half_hour",
            hoy=requested_hoy,
            include_values=True,
        )
        pit_meta = pit_first["summary_view"]["point_in_time"]
        assert pit_meta["column_index"] == 0
        assert pit_meta["is_sun_up"] is True
        assert pit_meta["matched_time_basis"] == expected_basis
        assert pit_meta["resolved_raw_hoy"] == pytest.approx(7.5)
        assert pit_meta["resolved_sdk_hoy"] == pytest.approx(7.0)
        assert pit_first["summary_view"]["grids"]["office_grid"]["values"] == pytest.approx(
            [111.0, 222.0, 333.0, 444.0]
        )

    # Last sun-up hour (column 4) and genuinely sun-down hour (HOY 2.0).
    pit_last = metrics.compute_annual_radiance_statistics(
        garden_root=str(garden_root),
        run_id="adl_half_hour",
        hoy=11.5,
        include_values=True,
    )
    assert pit_last["summary_view"]["point_in_time"]["column_index"] == 4
    assert pit_last["summary_view"]["grids"]["office_grid"]["values"] == pytest.approx(
        [500.0, 550.0, 600.0, 650.0]
    )

    pit_night = metrics.compute_annual_radiance_statistics(
        garden_root=str(garden_root),
        run_id="adl_half_hour",
        hoy=2.0,
        include_values=True,
    )
    assert pit_night["summary_view"]["point_in_time"]["is_sun_up"] is False
    assert pit_night["summary_view"]["point_in_time"]["column_index"] is None
    assert pit_night["summary_view"]["grids"]["office_grid"]["values"] == [0.0, 0.0, 0.0, 0.0]

    # 4c. Per-sensor annual statistics (axis=1) including raw half-hour HOY filter.
    stats_axis1 = metrics.compute_annual_radiance_statistics(
        garden_root=str(garden_root),
        run_id="adl_half_hour",
        axis=1,
        include_values=True,
    )
    g1 = stats_axis1["summary_view"]["grids"]["office_grid"]
    assert g1["average"]["values"] == pytest.approx((matrix.sum(axis=1) / 8760.0).tolist(), rel=1e-5)
    assert g1["maximum"]["values"] == pytest.approx(matrix.max(axis=1).tolist())
    assert g1["cumulative"]["values"] == pytest.approx(matrix.sum(axis=1).tolist())

    stats_axis1_filtered = metrics.compute_annual_radiance_statistics(
        garden_root=str(garden_root),
        run_id="adl_half_hour",
        axis=1,
        hoys=[7.5, 8.5],
        include_values=True,
    )
    g1_f = stats_axis1_filtered["summary_view"]["grids"]["office_grid"]
    assert g1_f["average"]["values"] == pytest.approx(matrix[:, :2].mean(axis=1).tolist(), rel=1e-5)
    assert g1_f["maximum"]["values"] == pytest.approx(matrix[:, :2].max(axis=1).tolist())

    # 4d. Per-timestep annual statistics (axis=0) + DataCollection persistence.
    stats_axis0 = metrics.compute_annual_radiance_statistics(
        garden_root=str(garden_root),
        run_id="adl_half_hour",
        axis=0,
        save_data_collections=True,
        include_values=True,
    )
    g0 = stats_axis0["summary_view"]["grids"]["office_grid"]
    assert g0["average"]["value_count"] == 8760
    assert g0["average"]["values"][7] == pytest.approx(float(matrix[:, 0].mean()))
    assert g0["maximum"]["values"][7] == pytest.approx(444.0)
    assert g0["minimum"]["values"][7] == pytest.approx(111.0)
    assert g0["average"]["values"][0] == pytest.approx(0.0)
    assert len(stats_axis0["data_collection_targets"]) == 5


def test_radiance_static_ill_irradiance_timeseries_and_statistics(tmp_path: Path) -> None:
    garden_root = Path(create_garden(name="irr_ill_garden", root_dir=str(tmp_path))["garden_root"])
    results_dir = garden_root / "runs" / "radiance" / "irr_static" / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    raw_suh = [7.5, 8.5, 9.5]
    (results_dir / "sun-up-hours.txt").write_text("\n".join(str(h) for h in raw_suh) + "\n", encoding="utf-8")
    (results_dir / "timestep.txt").write_text("1\n", encoding="utf-8")
    (results_dir / "grids_info.json").write_text(
        json.dumps([{"full_id": "roof_grid", "name": "roof_grid", "count": 2}]),
        encoding="utf-8",
    )
    # 2 sensors x 3 sun-up hours plain ASCII .ill layout
    (results_dir / "roof_grid.ill").write_text("100 200 300\n400 500 600\n", encoding="utf-8")
    _register_completed_radiance_run(
        garden_root,
        run_id="irr_static",
        recipe="annual-irradiance",
        run_folder_rel="runs/radiance/irr_static",
        outputs=[{"name": "results", "path": "runs/radiance/irr_static/results"}],
    )

    ts = metrics.extract_annual_sensor_timeseries(
        garden_root=str(garden_root),
        run_id="irr_static",
        sensor_index=[0, 1],
        include_values=True,
    )
    assert ts["summary_view"]["mode"] == "irradiance"
    assert ts["summary_view"]["unit"] == "W/m2"
    sensors = ts["summary_view"]["grids"]["roof_grid"]["sensors"]
    assert sensors[0]["values"][7] == pytest.approx(100.0)
    assert sensors[1]["values"][9] == pytest.approx(600.0)

    pit = metrics.compute_annual_radiance_statistics(
        garden_root=str(garden_root),
        run_id="irr_static",
        hoy=7.5,
        include_values=True,
    )
    assert pit["summary_view"]["point_in_time"]["column_index"] == 0
    assert pit["summary_view"]["grids"]["roof_grid"]["values"] == pytest.approx([100.0, 400.0])

    st1 = metrics.compute_annual_radiance_statistics(
        garden_root=str(garden_root),
        run_id="irr_static",
        axis=1,
        include_values=True,
    )
    assert st1["summary_view"]["grids"]["roof_grid"]["cumulative"]["values"] == pytest.approx([0.6, 1.5])

    st0 = metrics.compute_annual_radiance_statistics(
        garden_root=str(garden_root),
        run_id="irr_static",
        axis=0,
        include_values=True,
    )
    assert st0["summary_view"]["grids"]["roof_grid"]["average"]["values"][7] == pytest.approx(250.0)
