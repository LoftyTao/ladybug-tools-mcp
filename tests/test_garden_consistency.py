"""Regressions for writes, run identity, and cancellation through the shared services."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier

import pytest

from garden import manifest, runs_control
from garden.dragonfly_core.creation import (
    create_dragonfly_building,
    create_dragonfly_model,
    create_dragonfly_objects,
    create_dragonfly_story,
)
from garden.dragonfly_core.model_files import import_dragonfly_model_file
from garden.manifest import GardenManifest, GardenRevisionConflictError
from garden.radiance.metrics import summarize_radiance_grid_results
from garden.radiance.run import _RADIANCE_RUNS
from garden.run_energy.annual import _ENERGY_RUNS
from garden.run_energy.summary import summarize_energy_results


def test_one_winner_for_two_snapshots(tmp_path):
    GardenManifest.new("Test").write(tmp_path)
    ready = Barrier(2)

    def commit(name):
        snapshot = GardenManifest.read(tmp_path)
        snapshot.name = name
        ready.wait(timeout=10)
        try:
            snapshot.write(tmp_path, staged_writes={f"models/{name}": name.encode()})
        except GardenRevisionConflictError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(commit, ["first", "second"])) == [False, True]
    saved = GardenManifest.read(tmp_path)
    assert saved.revision == 2
    assert [f.name for f in (tmp_path / "models").iterdir()] == [saved.name]


@pytest.mark.parametrize("fail_on", ["last", "garden.json"])
def test_failed_batch_restores_previous_bytes_and_revision(tmp_path, monkeypatch, fail_on):
    project = GardenManifest.new("Test")
    project.write(tmp_path, staged_writes={"models/a": b"original", "models/abc": b"draft"})
    before = (tmp_path / "garden.json").read_bytes()
    original_write = manifest.atomic_write_bytes

    def fail(path: Path, data: bytes):
        if path.name == fail_on:
            raise OSError("simulated I/O failure")
        original_write(path, data)

    monkeypatch.setattr(manifest, "atomic_write_bytes", fail)
    with pytest.raises(OSError, match="simulated"):
        project.write(
            tmp_path,
            staged_writes={"models/a": b"changed", "models/b": b"new", "models/last": b"final"},
            staged_deletes=["models/abc"],
        )
    assert project.revision == 1
    assert before == (tmp_path / "garden.json").read_bytes()
    assert (tmp_path / "models/a").read_bytes() == b"original"
    assert not (tmp_path / "models/b").exists()
    assert not (tmp_path / "models/last").exists()
    assert (tmp_path / "models/abc").read_bytes() == b"draft"


@pytest.mark.parametrize("manager,reader", [(_ENERGY_RUNS, summarize_energy_results), (_RADIANCE_RUNS, summarize_radiance_grid_results)])
def test_run_references_are_checked_before_outputs(tmp_path, manager, reader):
    owner = GardenManifest.new("B")
    owner.write(tmp_path)
    target = manager.make_target(owner.garden_id, "same")
    manager.upsert(tmp_path, {"run_id": "same", "target": target, "recipe": target["recipe"], "status": "completed"})
    for read in (reader, runs_control.poll_run):
        for patch in ({"garden_id": "A"}, {"recipe": "a-different-recipe"}, {"domain": "other"}):
            with pytest.raises(ValueError):
                read(garden_root=str(tmp_path), run_target={**target, **patch})
        with pytest.raises(ValueError, match="run_id"):
            read(garden_root=str(tmp_path), run_target=target, run_id="different")
    assert runs_control.poll_run(garden_root=str(tmp_path), run_target=target)["run_target"] == target


def test_automatic_run_ids_are_unique_even_at_same_timestamp(monkeypatch):
    monkeypatch.setattr("garden.run_ledger.utc_now_iso", lambda: "2026-12-27T10:00:00Z")
    assert len({_RADIANCE_RUNS.normalize_run_id(None) for _ in range(100)}) == 100
    assert _RADIANCE_RUNS.normalize_run_id("my-run") == "my-run"


def test_failed_cancellation_keeps_work_active_and_late_updates_cannot_revive_it(tmp_path, monkeypatch):
    owner = GardenManifest.new("Run")
    owner.write(tmp_path)
    target = _ENERGY_RUNS.make_target(owner.garden_id, "active")
    active = {"run_id": "active", "target": target, "recipe": target["recipe"], "status": "running", "worker_pid": 123}
    _ENERGY_RUNS.upsert(tmp_path, active)
    monkeypatch.setattr(runs_control, "terminate_pid", lambda pid: {"terminated":False, "already_exited":False, "error":"denied"})
    refused = runs_control.cancel_run(garden_root=str(tmp_path), run_target=target)
    assert not refused["cancelled"]
    assert refused["report"]["status"] == "blocked"
    assert _ENERGY_RUNS.require(tmp_path, "active")["status"] == "running"
    monkeypatch.setattr(runs_control, "terminate_pid", lambda pid: {"terminated":True, "already_exited":False})
    assert runs_control.cancel_run(garden_root=str(tmp_path), run_target=target)["cancelled"]
    assert not _ENERGY_RUNS.upsert(tmp_path, {**active,"status":"completed"})
    assert _ENERGY_RUNS.require(tmp_path, "active")["status"] == "cancelled"


@pytest.mark.parametrize("kind", ["room2d", "context_shade"])
def test_dragonfly_batch_is_one_edit_or_none(tmp_path, kind):
    GardenManifest.new("District").write(tmp_path)
    root = str(tmp_path)
    a, b = [create_dragonfly_model(garden_root=root, identifier=name, set_base=True)["model_target"] for name in "AB"]
    snapshot = GardenManifest.read(tmp_path)
    first = dict(identifier="First", x_dim=4, y_dim=3, height=3, model_target=a)
    second = dict(identifier="Second", x_dim=4, y_dim=3, height=3, origin=[4, 0, 0])
    before = (tmp_path / a["path"]).read_bytes()
    for bad in (
        {"identifier": "MissingGeometry"},
        {**second, "identifier": "FIRST"},
        {**second, "model_target": b},
        {**second, "model_target": {**a, "garden_id": "foreign"}},
    ):
        with pytest.raises(ValueError, match=r"items\[1\]"):
            create_dragonfly_objects(garden_root=root, object_type=kind, items=[first, bad])
        assert GardenManifest.read(tmp_path).revision == snapshot.revision
        assert (tmp_path / a["path"]).read_bytes() == before
        assert not (tmp_path / "models/dragonfly/objects").exists()

    result = create_dragonfly_objects(
        garden_root=root, object_type=kind, items=[first, second], return_object_dict=False,
    )
    assert GardenManifest.read(tmp_path).revision == snapshot.revision + 1
    assert result["model_target"] == a
    assert result["persistence_receipt"]["status"] == "persisted"
    assert [t["object_identifier"] for t in result["targets"]] == ["First", "Second"]
    assert all("object_dict" not in obj for obj in result["results"])
    if kind == "context_shade":
        assert len(json.loads((tmp_path / a["path"]).read_text())["context_shades"]) == 2
        return

    args = dict(garden_root=root, identifier="S", room2d_targets=result["targets"])
    with pytest.raises(ValueError, match="belongs to Dragonfly model"):
        create_dragonfly_story(**args, model_target=b)
    with pytest.raises(ValueError, match="draft path"):
        create_dragonfly_story(**{**args, "room2d_targets": [{**result["targets"][0], "path": a["path"]}]})
    story = create_dragonfly_story(**args)
    assert story["model_target"] == a
    with pytest.raises(ValueError, match="belongs to Dragonfly model"):
        create_dragonfly_building(garden_root=root, identifier="B", story_targets=[story["target"]], model_target=b)
    assert create_dragonfly_building(garden_root=root, identifier="B", story_targets=[story["target"]])["model_target"] == a


def test_geojson_project_coordinates_and_explicit_origin(tmp_path):
    GardenManifest.new("Geo").write(tmp_path)
    project = {"latitude": 42.366151, "longitude": -71.019357}
    polygon = [[-71.019, 42.366], [-71.018, 42.366], [-71.018, 42.367], [-71.019, 42.367], [-71.019, 42.366]]
    data = {
        "type": "FeatureCollection", "project": project,
        "features": [{
            "type": "Feature", "properties": {"type": "Building", "id": "Test"},
            "geometry": {"type": "Polygon", "coordinates": [polygon]},
        }],
    }
    (tmp_path / "site.geojson").write_text(json.dumps(data))
    for location in (None, {"latitude": 42.36, "longitude": -71.01}):
        report = import_dragonfly_model_file(
            garden_root=str(tmp_path), file_path="site.geojson", file_type="geojson", location=location,
            all_polygons_to_buildings=True, identifier="Site",
        )["summary_view"]
        assert report["building_count"] == 1
        for key, value in (location or project).items():
            assert report["location"][key] == pytest.approx(value)
