"""Regression tests for consolidated Honeybee editing and per-request indexing."""

from __future__ import annotations

import ast
import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from honeybee.aperture import Aperture
from honeybee.boundarycondition import Surface
from honeybee.door import Door
from honeybee.face import Face
from honeybee.model import Model as HBModel
from honeybee.room import Room as HBRoom
from honeybee.shade import Shade as HBShade
from honeybee_energy.lib.constructions import generic_exterior_wall
from ladybug_geometry.geometry3d.face import Face3D
from ladybug_geometry.geometry3d.pointvector import Point3D

from garden.honeybee_core import edit as hb_edit
from garden.honeybee_core import locate as hb_locate
from garden.honeybee_core.creation import (
    create_honeybee_aperture,
    create_honeybee_door,
    create_honeybee_face,
    create_honeybee_model,
    create_honeybee_objects_batch,
    create_honeybee_room,
    create_honeybee_shade,
)
from garden.honeybee_core.edit import (
    edit_honeybee_aperture,
    edit_honeybee_door,
    edit_honeybee_face,
    edit_honeybee_objects,
    edit_honeybee_room,
    edit_honeybee_shade,
)
from garden.honeybee_core.locate import HoneybeeModelObjectIndex, find_object
from garden.honeybee_core.model_io import load_honeybee_model, save_honeybee_model
from garden.honeybee_core.relate import relate_honeybee_model
from garden.honeybee_core.room_energy import apply_room_energy_properties
from garden.honeybee_core.search import search_honeybee_model_objects
from garden.manifest import GardenManifest
from garden.store import create_garden


def _create_temp_garden(tmp_path: Path, name: str) -> Path:
    root = (tmp_path / name).resolve()
    create_garden(name=name, root_dir=str(root))
    return root


def _build_rich_model_garden(tmp_path: Path, name: str) -> tuple[Path, dict]:
    """Create a Garden with a model containing a Room, Face, Aperture, Door, and Shade."""
    root = _create_temp_garden(tmp_path, name)
    created = create_honeybee_model(garden_root=str(root), identifier="Case", set_base=True)
    model_target = created["model_target"]
    create_honeybee_room(
        garden_root=str(root),
        identifier="RoomA",
        x_dim=6.0,
        y_dim=4.0,
        height=3.0,
        origin=[0.0, 0.0, 0.0],
        postprocess_strategy="none",
    )
    south_face = search_honeybee_model_objects(
        garden_root=str(root),
        object_type="face",
        room_identifier="RoomA",
        orientation="S",
        model_target=model_target,
    )["matches"][0]["target"]
    ap = create_honeybee_aperture(
        garden_root=str(root),
        identifier="Win1",
        host_target=south_face,
        geometry={
            "type": "Face3D",
            "boundary": [[0.5, 0.0, 1.0], [2.5, 0.0, 1.0], [2.5, 0.0, 2.2], [0.5, 0.0, 2.2]],
        },
        postprocess_strategy="none",
    )["target"]
    dr = create_honeybee_door(
        garden_root=str(root),
        identifier="Door1",
        host_target=south_face,
        geometry={
            "type": "Face3D",
            "boundary": [[3.5, 0.0, 0.05], [5.0, 0.0, 0.05], [5.0, 0.0, 2.15], [3.5, 0.0, 2.15]],
        },
        postprocess_strategy="none",
    )["target"]
    shd = create_honeybee_shade(
        garden_root=str(root),
        identifier="Overhang1",
        host_target=ap,
        geometry={
            "type": "Face3D",
            "boundary": [[0.5, 0.0, 2.2], [2.5, 0.0, 2.2], [2.5, -0.6, 2.2], [0.5, -0.6, 2.2]],
        },
        postprocess_strategy="none",
    )["target"]
    room_target = search_honeybee_model_objects(
        garden_root=str(root),
        object_type="room",
        identifier="RoomA",
        model_target=model_target,
    )["matches"][0]["target"]
    return root, {
        "model": model_target,
        "room": room_target,
        "face": south_face,
        "aperture": ap,
        "door": dr,
        "shade": shd,
    }


def test_room_energy_decoupled_from_edit_privates() -> None:
    """room_energy.py must not import private (_-prefixed) symbols from honeybee_core.edit."""
    room_energy_path = Path(hb_edit.__file__).with_name("room_energy.py")
    tree = ast.parse(room_energy_path.read_text(encoding="utf-8"))
    private_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "garden.honeybee_core.edit":
            for alias in node.names:
                if alias.name.startswith("_"):
                    private_imports.append(alias.name)
    assert private_imports == [], f"Unexpected private imports from edit.py: {private_imports}"


def test_single_vs_batch_parity_across_all_object_types(tmp_path: Path) -> None:
    """Single-object entrypoints and batch edit_honeybee_objects produce identical persisted HBJSON."""
    root_single, refs_s = _build_rich_model_garden(tmp_path, "parity_single")
    root_batch, refs_b = _build_rich_model_garden(tmp_path, "parity_batch")

    # 1. Room edits (properties + energy + radiance)
    room_kwargs = {
        "display_name": "Office Room A",
        "user_data": {"dept": "eng"},
        "multiplier": 2,
        "zone": "Zone-North",
        "story": "Level-1",
        "program_type": "Generic Office Program",
        "lighting": {"identifier": "Parity_Light", "watts_per_area": 8.5},
        "modifier_set": "Generic_Interior_Visible_Modifier_Set",
        "postprocess_strategy": "none",
    }
    res_rs = edit_honeybee_room(garden_root=str(root_single), target=refs_s["room"], **room_kwargs)
    res_rb = edit_honeybee_objects(garden_root=str(root_batch), targets=[refs_b["room"]], **room_kwargs)
    assert res_rs["persistence_receipt"]["status"] == "persisted"
    assert res_rb["persistence_receipt"]["status"] == "persisted"
    assert res_rb["summary_view"]["edited_count"] == 1
    assert res_rb["summary_view"]["updated_room_count"] == 1

    # 2. Face edits
    face_kwargs = {
        "display_name": "SouthFacade",
        "user_data": {"side": "S"},
        "boundary_condition": {"type": "Outdoors", "sun_exposure": True, "wind_exposure": False},
        "construction": generic_exterior_wall.to_dict(),
        "postprocess_strategy": "none",
    }
    edit_honeybee_face(garden_root=str(root_single), target=refs_s["face"], **face_kwargs)
    edit_honeybee_objects(garden_root=str(root_batch), targets=[refs_b["face"]], **face_kwargs)

    # 3. Aperture edits
    ap_kwargs = {
        "display_name": "OperableWindow",
        "is_operable": True,
        "dynamic_group_identifier": "DynWinGrp",
        "postprocess_strategy": "none",
    }
    edit_honeybee_aperture(garden_root=str(root_single), target=refs_s["aperture"], **ap_kwargs)
    edit_honeybee_objects(garden_root=str(root_batch), targets=[refs_b["aperture"]], **ap_kwargs)

    # 4. Door edits
    door_kwargs = {
        "display_name": "GlassEntryDoor",
        "is_glass": True,
        "dynamic_group_identifier": "DynDoorGrp",
        "postprocess_strategy": "none",
    }
    edit_honeybee_door(garden_root=str(root_single), target=refs_s["door"], **door_kwargs)
    edit_honeybee_objects(garden_root=str(root_batch), targets=[refs_b["door"]], **door_kwargs)

    # 5. Shade edits
    shade_kwargs = {
        "display_name": "SouthOverhang",
        "dynamic_group_identifier": "DynShadeGrp",
        "postprocess_strategy": "none",
    }
    edit_honeybee_shade(garden_root=str(root_single), target=refs_s["shade"], **shade_kwargs)
    edit_honeybee_objects(garden_root=str(root_batch), targets=[refs_b["shade"]], **shade_kwargs)

    hb_single = json.loads((root_single / "models/honeybee/Case.hbjson").read_text(encoding="utf-8"))
    hb_batch = json.loads((root_batch / "models/honeybee/Case.hbjson").read_text(encoding="utf-8"))
    assert hb_single == hb_batch

    # 6. apply_room_energy_properties parity & no_change detection
    no_change = apply_room_energy_properties(
        garden_root=str(root_batch),
        room_targets=[refs_b["room"]],
        energy_properties={
            "program_type": "Generic Office Program",
            "lighting": {"identifier": "Parity_Light", "watts_per_area": 8.5},
        },
    )
    assert no_change["runtime_status"] == "no_change"
    assert no_change["persistence_receipt"]["status"] == "no_change"
    assert no_change["summary_view"]["updated_room_count"] == 0
    assert no_change["summary_view"]["requested_room_count"] == 1


def test_duplicate_identifiers_disambiguated_by_parent_paths(tmp_path: Path) -> None:
    """Duplicate object IDs under distinct parents resolve accurately in index, find_object, and batch edit."""
    r1 = HBRoom.from_box("Room_1", 4.0, 3.0, 3.0, origin=Point3D(0.0, 0.0, 0.0))
    r2 = HBRoom.from_box("Room_2", 4.0, 3.0, 3.0, origin=Point3D(10.0, 0.0, 0.0))

    # Attach shades with the exact same identifier to Room_1, Room_2, Room_1's south face,
    # Room_1's north face, and as an orphaned shade.
    s_r1 = HBShade("SharedShade", Face3D([Point3D(0, 0, 3), Point3D(1, 0, 3), Point3D(1, 1, 3), Point3D(0, 1, 3)]))
    s_r2 = HBShade("SharedShade", Face3D([Point3D(10, 0, 3), Point3D(11, 0, 3), Point3D(11, 1, 3), Point3D(10, 1, 3)]))
    s_r1_f0 = HBShade("SharedShade", Face3D([Point3D(0, 0, 2), Point3D(1, 0, 2), Point3D(1, -0.5, 2), Point3D(0, -0.5, 2)]))
    s_r1_f1 = HBShade("SharedShade", Face3D([Point3D(0, 3, 2), Point3D(1, 3, 2), Point3D(1, 3.5, 2), Point3D(0, 3.5, 2)]))
    s_orphan = HBShade("SharedShade", Face3D([Point3D(25, 0, 0), Point3D(26, 0, 0), Point3D(26, 1, 0), Point3D(25, 1, 0)]))

    r1.add_outdoor_shade(s_r1)
    r2.add_outdoor_shade(s_r2)
    f0 = r1.faces[1]
    f1 = r1.faces[2]
    f0.add_outdoor_shade(s_r1_f0)
    f1.add_outdoor_shade(s_r1_f1)

    model = HBModel("DupParentModel", rooms=[r1, r2], orphaned_shades=[s_orphan])
    idx = HoneybeeModelObjectIndex(model)

    def _ref(parent: dict[str, str] | None = None, *, include_parent: bool = True) -> dict:
        base = {
            "target_type": "honeybee_object",
            "domain": "honeybee",
            "model_identifier": "DupParentModel",
            "object_type": "shade",
            "object_identifier": "SharedShade",
        }
        if include_parent:
            base["parent"] = parent if parent is not None else {}
        return base

    # Exact parent paths disambiguate every single copy, identically for index and linear scan.
    cases = [
        (_ref({"room_identifier": "Room_1"}), s_r1),
        (_ref({"room_identifier": "Room_2"}), s_r2),
        (_ref({"room_identifier": "Room_1", "face_identifier": f0.identifier}), s_r1_f0),
        (_ref({"room_identifier": "Room_1", "face_identifier": f1.identifier}), s_r1_f1),
        (_ref({}), s_orphan),
        # Omitted parent preserves legacy first-match order (Room_1 face shade precedes Room_1 shade).
        (_ref(include_parent=False), s_r1_f0),
    ]
    for target, expected in cases:
        assert idx.find(target) is expected
        assert find_object(model, target) is expected

    # Partial parent pointing uniquely to f1's shade resolves it.
    assert idx.find(_ref({"face_identifier": f1.identifier})) is s_r1_f1
    assert find_object(model, _ref({"face_identifier": f1.identifier})) is s_r1_f1

    # Non-matching parent raises instead of silently returning another object.
    with pytest.raises(ValueError, match="not found"):
        idx.find(_ref({"room_identifier": "Room_DoesNotExist"}))
    with pytest.raises(ValueError, match="not found"):
        find_object(model, _ref({"room_identifier": "Room_DoesNotExist"}))

    # Ambiguous partial parent (Room_1 has 2 face-hosted + 1 room-hosted? Exact match hits s_r1,
    # while a face-only scenario without room-level shade raises Ambiguous).
    r_amb = HBRoom.from_box("RoomAmb", 4.0, 3.0, 3.0)
    sh_a = HBShade("DupFaceShade", Face3D([Point3D(0, 0, 2), Point3D(1, 0, 2), Point3D(1, -1, 2), Point3D(0, -1, 2)]))
    sh_b = HBShade("DupFaceShade", Face3D([Point3D(0, 3, 2), Point3D(1, 3, 2), Point3D(1, 4, 2), Point3D(0, 4, 2)]))
    r_amb.faces[1].add_outdoor_shade(sh_a)
    r_amb.faces[2].add_outdoor_shade(sh_b)
    amb_model = HBModel("AmbModel", rooms=[r_amb])
    amb_idx = HoneybeeModelObjectIndex(amb_model)
    amb_target = {
        "target_type": "honeybee_object",
        "domain": "honeybee",
        "model_identifier": "AmbModel",
        "object_type": "shade",
        "object_identifier": "DupFaceShade",
        "parent": {"room_identifier": "RoomAmb"},
    }
    with pytest.raises(ValueError, match="Ambiguous"):
        amb_idx.find(amb_target)
    with pytest.raises(ValueError, match="Ambiguous"):
        find_object(amb_model, amb_target)

    # End-to-end batch edit with duplicate IDs under different parents edits BOTH objects
    # (never collapsing them during target deduplication).
    root = _create_temp_garden(tmp_path, "dup_parent_batch")
    manifest = GardenManifest.read(root)
    mt, _ = save_honeybee_model(root, manifest, model, name="DupParentModel", set_base=True)
    found_shades = search_honeybee_model_objects(
        garden_root=str(root),
        object_type="shade",
        identifier="SharedShade",
        model_target=mt,
    )["matches"]
    assert len(found_shades) == 5

    t_r2 = next(m["target"] for m in found_shades if m["parent"] == {"room_identifier": "Room_2"})
    t_orphan = next(m["target"] for m in found_shades if m["parent"] == {})
    t_r1 = next(m["target"] for m in found_shades if m["parent"] == {"room_identifier": "Room_1"})

    # Pass t_r2 twice + t_orphan once: requested_count=3, deduplicated edited_count=2, t_r1 untouched.
    res = edit_honeybee_objects(
        garden_root=str(root),
        targets=[t_r2, t_orphan, t_r2],
        display_name="TargetedDupEdit",
        postprocess_strategy="none",
    )
    assert res["summary_view"]["requested_count"] == 3
    assert res["summary_view"]["edited_count"] == 2

    reloaded = load_honeybee_model(root, mt)
    assert find_object(reloaded, t_r2).display_name == "TargetedDupEdit"
    assert find_object(reloaded, t_orphan).display_name == "TargetedDupEdit"
    assert find_object(reloaded, t_r1).display_name != "TargetedDupEdit"


def test_model_copy_index_isolation_and_geometry_invalidation(tmp_path: Path) -> None:
    """Index stays scoped to one model instance and invalidates affected entries on geometry mutation."""
    # 1. Scoped invalidation keeps _rooms warm when only non-room geometry mutates.
    r1 = HBRoom.from_box("IsoRoom", 4.0, 3.0, 3.0)
    f_orphan = Face(
        "OrphanF",
        Face3D([Point3D(10, 0, 0), Point3D(12, 0, 0), Point3D(12, 2, 0), Point3D(10, 2, 0)]),
    )
    model = HBModel("IsoModel", rooms=[r1], orphaned_faces=[f_orphan])
    idx = HoneybeeModelObjectIndex(model)

    room_ref = {
        "target_type": "honeybee_object",
        "domain": "honeybee",
        "model_identifier": "IsoModel",
        "object_type": "room",
        "object_identifier": "IsoRoom",
    }
    face_ref = {
        "target_type": "honeybee_object",
        "domain": "honeybee",
        "model_identifier": "IsoModel",
        "object_type": "face",
        "object_identifier": "OrphanF",
    }

    assert idx.find(room_ref) is r1
    assert idx.find(face_ref) is f_orphan
    assert idx._rooms is not None and idx._objects is not None

    # Replace orphaned face and invalidate only "face": _rooms stays populated, _objects resets.
    f_replacement = Face(
        "OrphanF",
        Face3D([Point3D(10, 0, 1), Point3D(13, 0, 1), Point3D(13, 3, 1), Point3D(10, 3, 1)]),
    )
    model.remove_faces(face_ids=["OrphanF"])
    model.add_face(f_replacement)
    idx.invalidate(object_types=("face",))
    assert idx._rooms is not None
    assert idx._objects is None
    assert idx.find(face_ref) is f_replacement

    # Duplicate copy isolation: passing original idx to find_object(dup, ...) ignores original idx.
    dup = model.duplicate()
    assert find_object(dup, room_ref, index=idx) is dup.rooms[0]
    assert find_object(dup, room_ref, index=idx) is not r1
    assert find_object(dup, face_ref, index=idx) is dup.orphaned_faces[0]
    assert find_object(dup, face_ref, index=idx) is not f_replacement

    # 2. Batch geometry replacement on multiple orphaned faces + Surface-adjacent paired door edit.
    root = _create_temp_garden(tmp_path, "geom_inv")
    mt = create_honeybee_model(garden_root=str(root), identifier="GeomCase", set_base=True)["model_target"]
    create_honeybee_room(
        garden_root=str(root),
        identifier="WestRoom",
        x_dim=4.0,
        y_dim=4.0,
        height=3.0,
        origin=[0.0, 0.0, 0.0],
        postprocess_strategy="none",
    )
    create_honeybee_room(
        garden_root=str(root),
        identifier="EastRoom",
        x_dim=4.0,
        y_dim=4.0,
        height=3.0,
        origin=[4.0, 0.0, 0.0],
        postprocess_strategy="none",
    )
    relate_honeybee_model(garden_root=str(root), model_target=mt, relation_mode="solve_adjacency")

    shared_wall = search_honeybee_model_objects(
        garden_root=str(root),
        object_type="face",
        room_identifier="WestRoom",
        boundary_condition="Surface",
        model_target=mt,
    )["matches"][0]["target"]
    door_res = create_honeybee_door(
        garden_root=str(root),
        identifier="SharedDoor",
        host_target=shared_wall,
        geometry={
            "type": "Face3D",
            "boundary": [[4.0, 1.0, 0.05], [4.0, 2.0, 0.05], [4.0, 2.0, 2.05], [4.0, 1.0, 2.05]],
        },
        postprocess_strategy="none",
    )
    door_target = door_res["target"]

    # Resize the Surface-adjacent door via batch edit_honeybee_objects and verify both paired doors update.
    resized = edit_honeybee_objects(
        garden_root=str(root),
        targets=[door_target],
        geometry={
            "type": "Face3D",
            "boundary": [[4.0, 0.8, 0.05], [4.0, 2.4, 0.05], [4.0, 2.4, 2.25], [4.0, 0.8, 2.25]],
        },
        display_name="WiderSharedDoor",
        postprocess_strategy="none",
    )
    assert resized["summary_view"]["edited_count"] == 1
    m_after = load_honeybee_model(root, mt)
    doors = [d for room in m_after.rooms for face in room.faces for d in face.doors]
    assert len(doors) == 2
    assert all(isinstance(d.boundary_condition, Surface) for d in doors)
    assert all(pytest.approx(d.area, rel=1e-4) == 1.6 * 2.2 for d in doors)

    # Atomic failure mid-batch: an invalid second target leaves persisted model completely untouched.
    f1 = create_honeybee_face(
        garden_root=str(root),
        identifier="Orphan1",
        geometry={
            "type": "Face3D",
            "boundary": [[20.0, 0.0, 0.0], [22.0, 0.0, 0.0], [22.0, 2.0, 0.0], [20.0, 2.0, 0.0]],
        },
        model_target=mt,
        postprocess_strategy="none",
    )["target"]
    before_bytes = (root / "models/honeybee/GeomCase.hbjson").read_bytes()
    with pytest.raises(ValueError, match="Room-hosted Honeybee Face geometry updates are not supported"):
        edit_honeybee_objects(
            garden_root=str(root),
            targets=[f1, shared_wall],
            geometry={
                "type": "Face3D",
                "boundary": [[20.0, 0.0, 1.0], [23.0, 0.0, 1.0], [23.0, 3.0, 1.0], [20.0, 3.0, 1.0]],
            },
            postprocess_strategy="none",
        )
    assert (root / "models/honeybee/GeomCase.hbjson").read_bytes() == before_bytes


def test_multi_hundred_room_batch_correctness_equivalence_and_speedup(tmp_path: Path) -> None:
    """250-room batch edits match linear-scan HBJSON exactly and show large lookup speedup."""
    n_rooms = 250
    root_idx = _create_temp_garden(tmp_path, "scale_idx")
    root_lin = _create_temp_garden(tmp_path, "scale_lin")

    items = [
        {
            "identifier": f"R{i}",
            "x_dim": 4.0,
            "y_dim": 3.0,
            "height": 3.0,
            "origin": [i * 5.0, 0.0, 0.0],
        }
        for i in range(n_rooms)
    ]
    for root in (root_idx, root_lin):
        create_honeybee_model(garden_root=str(root), identifier="ScaleCase", set_base=True)
        create_honeybee_objects_batch(
            garden_root=str(root),
            object_type="room",
            items=items,
            postprocess_strategy="none",
        )

    room_targets_idx = [
        m["target"]
        for m in search_honeybee_model_objects(garden_root=str(root_idx), object_type="room")["matches"]
    ]
    room_targets_lin = [
        m["target"]
        for m in search_honeybee_model_objects(garden_root=str(root_lin), object_type="room")["matches"]
    ]
    assert len(room_targets_idx) == n_rooms

    # 1. Room batch edit: indexed vs linear-scan produces identical HBJSON, with zero extra nested scans.
    with patch.object(hb_locate, "iter_model_objects", wraps=hb_locate.iter_model_objects) as spy_scan:
        res_idx = edit_honeybee_objects(
            garden_root=str(root_idx),
            targets=room_targets_idx,
            zone="Zone-250",
            story="Floor-2",
            postprocess_strategy="none",
        )
        # Only save_honeybee_model's _patch_hbjson_extension_resources walks all objects once.
        assert spy_scan.call_count == 1
    assert res_idx["summary_view"]["edited_count"] == n_rooms

    orig_find = hb_locate.find_object

    def _linear_find(model, target, *, index=None):
        return orig_find(model, target, index=None)

    with patch.object(hb_edit, "find_object", side_effect=_linear_find):
        res_lin = edit_honeybee_objects(
            garden_root=str(root_lin),
            targets=room_targets_lin,
            zone="Zone-250",
            story="Floor-2",
            postprocess_strategy="none",
        )
    assert res_lin["summary_view"]["edited_count"] == n_rooms

    hb_idx = json.loads((root_idx / "models/honeybee/ScaleCase.hbjson").read_text(encoding="utf-8"))
    hb_lin = json.loads((root_lin / "models/honeybee/ScaleCase.hbjson").read_text(encoding="utf-8"))
    assert hb_idx == hb_lin
    assert all(r["zone"] == "Zone-250" and r["story"] == "Floor-2" for r in hb_idx["rooms"])

    # 2. Nested face batch edit (250 roof faces across 250 rooms = 1,500 faces total):
    #    Verify exact HBJSON equivalence AND dramatic lookup speedup of indexed vs linear scan.
    face_targets_idx = [
        m["target"]
        for m in search_honeybee_model_objects(
            garden_root=str(root_idx),
            object_type="face",
            face_type="RoofCeiling",
        )["matches"]
    ]
    face_targets_lin = [
        m["target"]
        for m in search_honeybee_model_objects(
            garden_root=str(root_lin),
            object_type="face",
            face_type="RoofCeiling",
        )["matches"]
    ]
    assert len(face_targets_idx) == n_rooms

    import statistics

    model_for_bench = load_honeybee_model(
        root_idx,
        res_idx["model_target"],
    )
    linear_samples: list[float] = []
    indexed_samples: list[float] = []
    for _ in range(3):
        t0 = time.perf_counter()
        for t in face_targets_idx:
            orig_find(model_for_bench, t, index=None)
        linear_samples.append(time.perf_counter() - t0)

        t1 = time.perf_counter()
        bench_index = HoneybeeModelObjectIndex(model_for_bench)
        for t in face_targets_idx:
            orig_find(model_for_bench, t, index=bench_index)
        indexed_samples.append(time.perf_counter() - t1)

    linear_lookup_s = statistics.median(linear_samples)
    indexed_lookup_s = statistics.median(indexed_samples)

    assert indexed_lookup_s < linear_lookup_s / 5.0, (
        f"Expected >=5x nested lookup speedup on {n_rooms} rooms, got "
        f"linear={linear_lookup_s*1000:.2f}ms vs indexed={indexed_lookup_s*1000:.2f}ms"
    )

    edit_honeybee_objects(
        garden_root=str(root_idx),
        targets=face_targets_idx,
        display_name="InsulatedRoof",
        postprocess_strategy="none",
    )
    with patch.object(hb_edit, "find_object", side_effect=_linear_find):
        edit_honeybee_objects(
            garden_root=str(root_lin),
            targets=face_targets_lin,
            display_name="InsulatedRoof",
            postprocess_strategy="none",
        )

    hb_idx_faces = json.loads((root_idx / "models/honeybee/ScaleCase.hbjson").read_text(encoding="utf-8"))
    hb_lin_faces = json.loads((root_lin / "models/honeybee/ScaleCase.hbjson").read_text(encoding="utf-8"))
    assert hb_idx_faces == hb_lin_faces
