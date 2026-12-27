"""Regression tests for unified model/object target identity and edit indexing."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from honeybee.aperture import Aperture
from honeybee.model import Model as HBModel
from honeybee.room import Room as HBRoom
from honeybee.shade import Shade as HBShade
from ladybug_geometry.geometry3d.face import Face3D
from ladybug_geometry.geometry3d.pointvector import Point3D

from garden.dragonfly_core.conversion import dragonfly_model_to_honeybee
from garden.dragonfly_core.creation import (
    create_dragonfly_building,
    create_dragonfly_model,
    create_dragonfly_room2d,
    create_dragonfly_story,
)
from garden.dragonfly_core.editing import (
    edit_dragonfly_object,
    edit_dragonfly_room2d,
    remove_dragonfly_room2ds,
)
from garden.dragonfly_core.model_io import (
    load_dragonfly_model,
    resolve_model_target as resolve_df_model_target,
    validate_dragonfly_model,
)
from garden.dragonfly_core.properties import apply_dragonfly_energy_properties
from garden.dragonfly_core.queries import get_dragonfly_geometry_properties
from garden.dragonfly_core.search import search_dragonfly_model_objects
from garden.honeybee_core import locate as hb_locate
from garden.honeybee_core.creation import (
    create_honeybee_aperture,
    create_honeybee_face,
    create_honeybee_model,
    create_honeybee_objects_batch,
    create_honeybee_room,
    create_honeybee_shade,
)
from garden.honeybee_core.edit import (
    edit_honeybee_model,
    edit_honeybee_objects,
    edit_honeybee_room,
)
from garden.honeybee_core.locate import HoneybeeModelObjectIndex, find_object
from garden.honeybee_core.model_io import (
    load_honeybee_model,
    resolve_model_target as resolve_hb_model_target,
    save_honeybee_model,
    validate_honeybee_model,
)
from garden.honeybee_core.removal import remove_honeybee_objects
from garden.honeybee_core.room_energy import apply_room_energy_properties
from garden.honeybee_core.search import search_honeybee_model_objects
from garden.honeybee_core.transform import transform_objects
from garden.manifest import GardenManifest
from garden.model_io import (
    normalize_domain_model_target,
    resolve_garden_model_target,
)
from garden.store import create_garden


def _create_temp_garden(tmp_path: Path, name: str) -> Path:
    root = (tmp_path / name).resolve()
    create_garden(name=name, root_dir=str(root))
    return root


def _setup_hb_ab_garden(tmp_path: Path, name: str = "hb_ab"):
    """Create a temp Garden with HB models A and B, each with Room 'R'; B is base."""
    root = _create_temp_garden(tmp_path, name)
    models: dict[str, dict] = {}
    room_refs: dict[str, dict] = {}
    for model_id in ("A", "B"):
        created = create_honeybee_model(
            garden_root=str(root),
            identifier=model_id,
            set_base=True,
        )
        models[model_id] = created["model_target"]
        create_honeybee_room(
            garden_root=str(root),
            identifier="R",
            x_dim=4.0,
            y_dim=3.0,
            height=3.0,
            display_name=f"{model_id}-original",
            postprocess_strategy="none",
        )
        found = search_honeybee_model_objects(
            garden_root=str(root),
            object_type="room",
            identifier="R",
            model_target=models[model_id],
        )
        room_refs[model_id] = found["matches"][0]["target"]
    return root, models, room_refs


def _read_hb_room_names(root: Path, models: dict[str, dict]) -> dict[str, str]:
    out: dict[str, str] = {}
    for model_id, ref in models.items():
        found = search_honeybee_model_objects(
            garden_root=str(root),
            object_type="room",
            identifier="R",
            model_target=ref,
        )
        out[model_id] = found["matches"][0]["display_name"]
    return out


def _setup_df_ab_garden(tmp_path: Path, name: str = "df_ab"):
    """Create a temp Garden with DF models A and B, each with identical IDs; B is base."""
    root = _create_temp_garden(tmp_path, name)
    models: dict[str, dict] = {}
    refs: dict[str, dict[str, dict]] = {}
    for model_id in ("A", "B"):
        created = create_dragonfly_model(
            garden_root=str(root),
            identifier=model_id,
            set_base=True,
        )
        models[model_id] = created["model_target"]
        rm = create_dragonfly_room2d(
            garden_root=str(root),
            identifier="RoomSame",
            vertices=[[0, 0], [5, 0], [5, 4], [0, 4]],
            floor_to_ceiling_height=3.0,
            display_name=f"{model_id}-room-orig",
            model_target=models[model_id],
        )
        st = create_dragonfly_story(
            garden_root=str(root),
            identifier="StorySame",
            room2d_targets=[rm["target"]],
            display_name=f"{model_id}-story-orig",
            model_target=models[model_id],
        )
        create_dragonfly_building(
            garden_root=str(root),
            identifier="BldgSame",
            story_targets=[st["target"]],
            display_name=f"{model_id}-bldg-orig",
            model_target=models[model_id],
        )
        found = search_dragonfly_model_objects(
            garden_root=str(root),
            model_target=models[model_id],
        )
        by_type = {match["object_type"]: match["target"] for match in found["matches"]}
        refs[model_id] = by_type
    return root, models, refs


def test_hb_same_name_ab_single_batch_and_conflict_rejection(tmp_path: Path) -> None:
    """Single and batch HB edits resolve object ownership consistently and reject conflicts."""
    root, models, room_refs = _setup_hb_ab_garden(tmp_path)
    assert _read_hb_room_names(root, models) == {"A": "A-original", "B": "B-original"}

    # Single-select with omitted model_target resolves owning model A, never corrupting base B.
    res_single = edit_honeybee_objects(
        garden_root=str(root),
        target=room_refs["A"],
        display_name="A-single-edit",
        postprocess_strategy="none",
    )
    assert res_single["persistence_receipt"]["persisted_path"] == "models/honeybee/A.hbjson"
    assert _read_hb_room_names(root, models) == {"A": "A-single-edit", "B": "B-original"}

    # Batch-select with omitted model_target behaves identically and edits A, leaving B untouched.
    res_batch = edit_honeybee_objects(
        garden_root=str(root),
        targets=[room_refs["A"]],
        display_name="A-batch-edit",
        postprocess_strategy="none",
    )
    assert res_batch["persistence_receipt"]["persisted_path"] == "models/honeybee/A.hbjson"
    assert _read_hb_room_names(root, models) == {"A": "A-batch-edit", "B": "B-original"}

    # Snapshot disk state before negative tests to assert zero mutations on rejection.
    a_before = (root / "models/honeybee/A.hbjson").read_bytes()
    b_before = (root / "models/honeybee/B.hbjson").read_bytes()
    manifest_before = (root / "garden.json").read_bytes()

    # Single explicit conflict: target from A + model_target B -> rejected.
    with pytest.raises(ValueError, match="belongs to Honeybee model"):
        edit_honeybee_objects(
            garden_root=str(root),
            target=room_refs["A"],
            model_target=models["B"],
            display_name="should-fail",
            postprocess_strategy="none",
        )

    # Batch explicit conflict: targets=[A.R] + model_target B -> rejected.
    with pytest.raises(ValueError, match="belongs to Honeybee model"):
        edit_honeybee_objects(
            garden_root=str(root),
            targets=[room_refs["A"]],
            model_target=models["B"],
            display_name="should-fail",
            postprocess_strategy="none",
        )

    # Multi-model batch conflict: targets=[A.R, B.R] -> rejected (with or without model_target).
    with pytest.raises(ValueError, match="different Honeybee models"):
        edit_honeybee_objects(
            garden_root=str(root),
            targets=[room_refs["A"], room_refs["B"]],
            display_name="should-fail",
            postprocess_strategy="none",
        )
    with pytest.raises(ValueError, match=r"targets\[1\] belongs to Honeybee model 'B', expected 'A'"):
        edit_honeybee_objects(
            garden_root=str(root),
            targets=[room_refs["A"], room_refs["B"]],
            model_target=models["A"],
            display_name="should-fail",
            postprocess_strategy="none",
        )

    # Explicit empty values must never silently fall back to base model B.
    for bad_model_target in ({}, "", {"target_type": "honeybee_model", "id": ""}, {"target_type": "honeybee_model", "id": "A", "garden_id": ""}, {"target_type": "honeybee_model", "id": "A", "path": ""}):
        with pytest.raises(ValueError):
            edit_honeybee_objects(
                garden_root=str(root),
                target=room_refs["A"],
                model_target=bad_model_target,  # type: ignore[arg-type]
                display_name="should-fail",
                postprocess_strategy="none",
            )
    with pytest.raises(ValueError):
        edit_honeybee_objects(
            garden_root=str(root),
            target="",
            display_name="should-fail",
            postprocess_strategy="none",
        )

    # Remove, transform, room_energy, search children_scope also reject A/B conflicts.
    with pytest.raises(ValueError, match="belongs to Honeybee model"):
        remove_honeybee_objects(
            garden_root=str(root),
            target=room_refs["A"],
            model_target=models["B"],
            postprocess_strategy="none",
        )
    with pytest.raises(ValueError, match="belongs to Honeybee model"):
        transform_objects(
            garden_root=str(root),
            operation="move",
            vector=[1, 0, 0],
            target=room_refs["A"],
            model_target=models["B"],
            postprocess_strategy="none",
        )
    with pytest.raises(ValueError, match="belongs to Honeybee model"):
        apply_room_energy_properties(
            garden_root=str(root),
            room_targets=[room_refs["A"]],
            model_target=models["B"],
            energy_properties={"program_type": "2019::MediumOffice::OpenOffice"},
        )
    with pytest.raises(ValueError, match="belongs to Honeybee model"):
        search_honeybee_model_objects(
            garden_root=str(root),
            children_scope=room_refs["A"],
            model_target=models["B"],
        )

    # Confirm zero disk or manifest changes occurred on any rejected call.
    assert (root / "models/honeybee/A.hbjson").read_bytes() == a_before
    assert (root / "models/honeybee/B.hbjson").read_bytes() == b_before
    assert (root / "garden.json").read_bytes() == manifest_before

    # Existing valid shorthands continue working cleanly.
    # 1. String room ID with omitted model_target -> base model B.
    edit_honeybee_objects(
        garden_root=str(root),
        target="R",
        display_name="B-via-shorthand",
        postprocess_strategy="none",
    )
    assert _read_hb_room_names(root, models) == {"A": "A-batch-edit", "B": "B-via-shorthand"}

    # 2. Pathless model shorthand (e.g. GD_List_Models(include_paths=False)) resolves via manifest.
    pathless_a = {
        "target_type": "honeybee_model",
        "id": "A",
        "garden_id": models["A"]["garden_id"],
        "domain": "honeybee",
        "model_identifier": "A",
    }
    val_a = validate_honeybee_model(garden_root=str(root), model_target=pathless_a)
    assert val_a["model_target"] == models["A"]
    assert val_a["is_valid"] is True

    # 3. Viewport-style object target without garden_id still resolves model A and rejects B.
    viewport_ref_a = {k: v for k, v in room_refs["A"].items() if k != "garden_id"}
    with pytest.raises(ValueError, match="belongs to Honeybee model"):
        edit_honeybee_room(
            garden_root=str(root),
            target=viewport_ref_a,
            model_target=models["B"],
            display_name="bad",
            postprocess_strategy="none",
        )
    edit_honeybee_room(
        garden_root=str(root),
        target=viewport_ref_a,
        display_name="A-via-viewport",
        postprocess_strategy="none",
    )
    assert _read_hb_room_names(root, models) == {"A": "A-via-viewport", "B": "B-via-shorthand"}


def test_hb_cross_garden_pseudo_match_and_store_helpers(tmp_path: Path) -> None:
    """Same model identifier & relative path in two Gardens never cross-match."""
    root1 = _create_temp_garden(tmp_path, "garden_one")
    root2 = _create_temp_garden(tmp_path, "garden_two")

    m1 = create_honeybee_model(garden_root=str(root1), identifier="Shared", set_base=True)["model_target"]
    m2 = create_honeybee_model(garden_root=str(root2), identifier="Shared", set_base=True)["model_target"]
    assert m1["path"] == m2["path"] == "models/honeybee/Shared.hbjson"
    assert m1["garden_id"] != m2["garden_id"]

    r1 = create_honeybee_room(
        garden_root=str(root1),
        identifier="R",
        x_dim=4.0,
        y_dim=3.0,
        height=3.0,
        display_name="G1-room",
        postprocess_strategy="none",
    )["target"]
    create_honeybee_room(
        garden_root=str(root2),
        identifier="R",
        x_dim=4.0,
        y_dim=3.0,
        height=3.0,
        display_name="G2-room",
        postprocess_strategy="none",
    )

    g2_before = (root2 / "models/honeybee/Shared.hbjson").read_bytes()

    # Cross-Garden model target rejected on create, edit, load, and store helper.
    with pytest.raises(ValueError, match="different Garden"):
        create_honeybee_room(
            garden_root=str(root2),
            identifier="Intruder",
            x_dim=2.0,
            y_dim=2.0,
            height=3.0,
            model_target=m1,
            postprocess_strategy="none",
        )
    with pytest.raises(ValueError, match="different Garden"):
        edit_honeybee_model(
            garden_root=str(root2),
            target=m1,
            display_name="hijacked",
            postprocess_strategy="none",
        )
    with pytest.raises(ValueError, match="different Garden"):
        load_honeybee_model(root2, m1)
    with pytest.raises(ValueError, match="different Garden"):
        resolve_hb_model_target(root2, m1)
    with pytest.raises(ValueError, match="different Garden"):
        resolve_garden_model_target(root2, m1, domain="honeybee")

    # Cross-Garden object target rejected on single, batch, remove, transform, search.
    with pytest.raises(ValueError, match="different Garden"):
        edit_honeybee_objects(
            garden_root=str(root2),
            target=r1,
            display_name="hijacked",
            postprocess_strategy="none",
        )
    with pytest.raises(ValueError, match="different Garden"):
        edit_honeybee_objects(
            garden_root=str(root2),
            targets=[r1],
            display_name="hijacked",
            postprocess_strategy="none",
        )
    with pytest.raises(ValueError, match="different Garden"):
        remove_honeybee_objects(
            garden_root=str(root2),
            target=r1,
            postprocess_strategy="none",
        )
    with pytest.raises(ValueError, match="different Garden"):
        transform_objects(
            garden_root=str(root2),
            operation="move",
            vector=[1, 0, 0],
            target=r1,
            postprocess_strategy="none",
        )
    with pytest.raises(ValueError, match="different Garden"):
        search_honeybee_model_objects(
            garden_root=str(root2),
            children_scope=r1,
        )

    assert (root2 / "models/honeybee/Shared.hbjson").read_bytes() == g2_before

    # Public helpers intended for store.py reject unregistered, mismatched path, wrong domain, empty.
    ghost = {
        "target_type": "honeybee_model",
        "id": "DoesNotExist",
        "garden_id": m2["garden_id"],
        "domain": "honeybee",
        "model_identifier": "DoesNotExist",
        "path": "models/honeybee/DoesNotExist.hbjson",
    }
    with pytest.raises(ValueError, match="not registered"):
        resolve_garden_model_target(root2, ghost, domain="honeybee")

    renamed_path = dict(m2, path="models/honeybee/Renamed.hbjson")
    with pytest.raises(ValueError, match="does not match registered path"):
        resolve_garden_model_target(root2, renamed_path, domain="honeybee")

    with pytest.raises(ValueError):
        resolve_garden_model_target(root2, {}, domain="honeybee")
    with pytest.raises(ValueError):
        resolve_garden_model_target(root2, None, domain="honeybee", allow_base_fallback=False)
    with pytest.raises(ValueError):
        normalize_domain_model_target(m2, domain="dragonfly")

    # Valid shorthand resolves cleanly through resolve_garden_model_target.
    manifest2, resolved_domain, resolved_target = resolve_garden_model_target(
        root2,
        {"target_type": "honeybee_model", "id": "Shared"},
        domain="honeybee",
    )
    assert manifest2.garden_id == m2["garden_id"]
    assert resolved_domain == "honeybee"
    assert resolved_target == m2


def test_df_object_identity_conflicts_cross_garden_and_conversion_receipt(tmp_path: Path) -> None:
    """Dragonfly object edits, removals, queries, properties, and cross-Garden checks enforce ownership."""
    root, models, refs = _setup_df_ab_garden(tmp_path, "df_main")

    # Omitted model_target with A's Room2D edits A (not base model B).
    res_edit_a = edit_dragonfly_object(
        garden_root=str(root),
        target=refs["A"]["room2d"],
        display_name="A-room-edited",
    )
    assert res_edit_a["persistence_receipt"]["persisted_path"] == "models/dragonfly/A.dfjson"
    assert load_dragonfly_model(root, models["A"]).room_2ds[0].display_name == "A-room-edited"
    assert load_dragonfly_model(root, models["B"]).room_2ds[0].display_name == "B-room-orig"

    a_before = (root / "models/dragonfly/A.dfjson").read_bytes()
    b_before = (root / "models/dragonfly/B.dfjson").read_bytes()

    # Single explicit conflicts rejected for room2d, story, building, query, properties.
    with pytest.raises(ValueError, match="belongs to Dragonfly model"):
        edit_dragonfly_room2d(
            garden_root=str(root),
            room2d_target=refs["A"]["room2d"],
            model_target=models["B"],
            display_name="bad",
        )
    with pytest.raises(ValueError, match="belongs to Dragonfly model"):
        edit_dragonfly_object(
            garden_root=str(root),
            target=refs["A"]["story"],
            model_target=models["B"],
            display_name="bad",
        )
    with pytest.raises(ValueError, match="belongs to Dragonfly model"):
        edit_dragonfly_object(
            garden_root=str(root),
            target=refs["A"]["building"],
            model_target=models["B"],
            display_name="bad",
        )
    with pytest.raises(ValueError, match="belongs to Dragonfly model"):
        get_dragonfly_geometry_properties(
            garden_root=str(root),
            target=refs["A"]["room2d"],
            model_target=models["B"],
        )
    with pytest.raises(ValueError, match="belongs to Dragonfly model"):
        apply_dragonfly_energy_properties(
            garden_root=str(root),
            host_target=refs["A"]["room2d"],
            model_target=models["B"],
            program_type="2019::MediumOffice::OpenOffice",
        )
    with pytest.raises(ValueError, match="belongs to Dragonfly model"):
        remove_dragonfly_room2ds(
            garden_root=str(root),
            object_targets=[refs["A"]["room2d"]],
            model_target=models["B"],
        )
    with pytest.raises(ValueError, match="different Dragonfly models"):
        remove_dragonfly_room2ds(
            garden_root=str(root),
            object_targets=[refs["A"]["room2d"], refs["B"]["room2d"]],
        )
    with pytest.raises(ValueError):
        edit_dragonfly_object(
            garden_root=str(root),
            target=refs["A"]["room2d"],
            model_target={},
            display_name="bad",
        )

    assert (root / "models/dragonfly/A.dfjson").read_bytes() == a_before
    assert (root / "models/dragonfly/B.dfjson").read_bytes() == b_before

    # Cross-Garden DF pseudo-match rejected.
    other_root, other_models, other_refs = _setup_df_ab_garden(tmp_path, "df_other")
    with pytest.raises(ValueError, match="different Garden"):
        resolve_df_model_target(root, other_models["A"])
    with pytest.raises(ValueError, match="different Garden"):
        edit_dragonfly_room2d(
            garden_root=str(root),
            room2d_target=other_refs["A"]["room2d"],
            display_name="cross-garden-hijack",
        )
    with pytest.raises(ValueError, match="different Garden"):
        search_dragonfly_model_objects(
            garden_root=str(root),
            children_scope=other_refs["A"]["building"],
        )

    # DF validate returns top-level model_target.
    df_val = validate_dragonfly_model(garden_root=str(root), model_target=models["A"])
    assert df_val["model_target"] == models["A"]

    # DF -> HB conversion receipt matches summary_view base_honeybee_model_changed.
    conv = dragonfly_model_to_honeybee(
        garden_root=str(root),
        model_target=models["A"],
        set_base=True,
    )
    assert conv["summary_view"]["base_honeybee_model_changed"] is True
    assert conv["persistence_receipt"]["base_honeybee_model_changed"] is True


def test_hb_valid_batch_indexing_copy_isolation_and_nested_duplicate_semantics(tmp_path: Path) -> None:
    """Batch edits reuse per-model index without changing copy isolation, nested, or duplicate semantics."""
    root = _create_temp_garden(tmp_path, "hb_batch")
    created = create_honeybee_model(garden_root=str(root), identifier="BatchCase", set_base=True)
    model_target = created["model_target"]

    n_rooms = 25
    items = [
        {
            "identifier": f"Room_{i}",
            "x_dim": 4.0,
            "y_dim": 3.0,
            "height": 3.0,
            "origin": [i * 5.0, 0.0, 0.0],
        }
        for i in range(n_rooms)
    ]
    create_honeybee_objects_batch(
        garden_root=str(root),
        object_type="room",
        items=items,
        postprocess_strategy="none",
    )

    found = search_honeybee_model_objects(
        garden_root=str(root),
        object_type="room",
        model_target=model_target,
    )
    room_targets = [match["target"] for match in found["matches"]]
    assert len(room_targets) == n_rooms

    # Room lookup needs no nested scan. Saving still walks once for SDK resources.
    with patch.object(
        hb_locate,
        "iter_model_objects",
        wraps=hb_locate.iter_model_objects,
    ) as spy_full_scan:
        res = edit_honeybee_objects(
            garden_root=str(root),
            targets=room_targets,
            zone="Zone-Alpha",
            story="Floor-1",
            postprocess_strategy="none",
        )
        assert spy_full_scan.call_count == 1

    assert res["summary_view"]["edited_count"] == n_rooms
    assert res["persistence_receipt"]["status"] == "persisted"
    reloaded = load_honeybee_model(root, model_target)
    assert len(reloaded.rooms) == n_rooms
    assert all(room.zone == "Zone-Alpha" and room.story == "Floor-1" for room in reloaded.rooms)

    # Batch edit via room_identifiers shorthand also succeeds cleanly.
    res_ids = edit_honeybee_objects(
        garden_root=str(root),
        room_identifiers=[f"Room_{i}" for i in range(5)],
        zone="Zone-Beta",
        postprocess_strategy="none",
    )
    assert res_ids["summary_view"]["edited_count"] == 5
    reloaded2 = load_honeybee_model(root, model_target)
    zones = {room.identifier: room.zone for room in reloaded2.rooms}
    assert all(zones[f"Room_{i}"] == "Zone-Beta" for i in range(5))
    assert all(zones[f"Room_{i}"] == "Zone-Alpha" for i in range(5, n_rooms))

    # Nested objects (aperture + aperture-hosted shade) edited in batch via index.
    faces = search_honeybee_model_objects(
        garden_root=str(root),
        object_type="face",
        room_identifier="Room_0",
        orientation="S",
    )["matches"]
    south_face = faces[0]["target"]
    ap_res = create_honeybee_aperture(
        garden_root=str(root),
        identifier="SouthWin",
        host_target=south_face,
        geometry={
            "type": "Face3D",
            "boundary": [[1.0, 0.0, 1.0], [3.0, 0.0, 1.0], [3.0, 0.0, 2.0], [1.0, 0.0, 2.0]],
        },
        postprocess_strategy="none",
    )
    ap_target = ap_res["target"]
    shd_res = create_honeybee_shade(
        garden_root=str(root),
        identifier="SouthOverhang",
        host_target=ap_target,
        geometry={
            "type": "Face3D",
            "boundary": [[1.0, 0.0, 2.0], [3.0, 0.0, 2.0], [3.0, -0.5, 2.0], [1.0, -0.5, 2.0]],
        },
        postprocess_strategy="none",
    )
    shd_target = shd_res["target"]
    nested_edit = edit_honeybee_objects(
        garden_root=str(root),
        targets=[ap_target, shd_target],
        display_name="NestedEdited",
        postprocess_strategy="none",
    )
    assert nested_edit["summary_view"]["edited_count"] == 2
    reloaded3 = load_honeybee_model(root, model_target)
    assert find_object(reloaded3, ap_target).display_name == "NestedEdited"
    assert find_object(reloaded3, shd_target).display_name == "NestedEdited"

    # Lifecycle isolation: an index bound to original model is never reused on a duplicate copy.
    orig_index = HoneybeeModelObjectIndex(reloaded3)
    dup_model = reloaded3.duplicate()
    found_on_orig = find_object(reloaded3, room_targets[0], index=orig_index)
    found_on_dup = find_object(dup_model, room_targets[0], index=orig_index)
    assert found_on_orig is reloaded3.rooms[0]
    assert found_on_dup is dup_model.rooms[0]
    assert found_on_dup is not found_on_orig

    # Duplicate ID semantics: index preserves exact first-match order of iter_honeybee_objects.
    r_first = HBRoom.from_box("DupRoom", 4, 3, 3, origin=Point3D(0, 0, 0))
    r_first.display_name = "first-room"
    r_second = HBRoom.from_box("DupRoom", 4, 3, 3, origin=Point3D(10, 0, 0))
    r_second.display_name = "second-room"
    hosted_shade = HBShade(
        "DupShade",
        Face3D([Point3D(0, 0, 3), Point3D(1, 0, 3), Point3D(1, 1, 3), Point3D(0, 1, 3)]),
    )
    hosted_shade.display_name = "hosted-first"
    r_first.add_outdoor_shade(hosted_shade)
    orphan_shade = HBShade(
        "DupShade",
        Face3D([Point3D(20, 0, 0), Point3D(21, 0, 0), Point3D(21, 1, 0), Point3D(20, 1, 0)]),
    )
    orphan_shade.display_name = "orphan-second"
    dup_id_model = HBModel("DupModel", rooms=[r_first, r_second], orphaned_shades=[orphan_shade])
    dup_index = HoneybeeModelObjectIndex(dup_id_model)

    dup_room_target = {
        "target_type": "honeybee_object",
        "domain": "honeybee",
        "model_identifier": "DupModel",
        "object_type": "room",
        "object_identifier": "DupRoom",
    }
    dup_shade_target = {
        "target_type": "honeybee_object",
        "domain": "honeybee",
        "model_identifier": "DupModel",
        "object_type": "shade",
        "object_identifier": "DupShade",
    }
    assert dup_index.find(dup_room_target) is r_first
    assert find_object(dup_id_model, dup_room_target) is r_first
    assert dup_index.find(dup_shade_target) is hosted_shade
    assert find_object(dup_id_model, dup_shade_target) is hosted_shade


def test_hb_new_copy_edit_and_geometry_replacement_index_invalidation(tmp_path: Path) -> None:
    """Editing a newly saved model copy and replacing geometry in batch both remain isolated and consistent."""
    root, models, room_refs = _setup_hb_ab_garden(tmp_path, "hb_copy")

    # Save a new copy of model A under a new identifier and edit the copy without touching A or B.
    manifest = GardenManifest.read(root)
    model_a = load_honeybee_model(root, models["A"]).duplicate()
    model_a.identifier = "A_copy"
    copy_target, _ = save_honeybee_model(
        root,
        manifest,
        model_a,
        name="A_copy",
        set_base=False,
    )
    copy_room_ref = search_honeybee_model_objects(
        garden_root=str(root),
        object_type="room",
        identifier="R",
        model_target=copy_target,
    )["matches"][0]["target"]

    edit_honeybee_objects(
        garden_root=str(root),
        target=copy_room_ref,
        display_name="A-copy-edited",
        postprocess_strategy="none",
    )
    assert _read_hb_room_names(root, models) == {"A": "A-original", "B": "B-original"}
    copy_name = search_honeybee_model_objects(
        garden_root=str(root),
        object_type="room",
        identifier="R",
        model_target=copy_target,
    )["matches"][0]["display_name"]
    assert copy_name == "A-copy-edited"

    # edit_honeybee_model rejects remove_targets belonging to another model.
    with pytest.raises(ValueError, match="belongs to Honeybee model"):
        edit_honeybee_model(
            garden_root=str(root),
            target=models["B"],
            remove_targets=[room_refs["A"]],
            postprocess_strategy="none",
        )

    # Batch geometry replacement on orphaned faces invalidates index and persists new geometry.
    f1 = create_honeybee_face(
        garden_root=str(root),
        identifier="OrphanF1",
        geometry={
            "type": "Face3D",
            "boundary": [[0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [2.0, 2.0, 0.0], [0.0, 2.0, 0.0]],
        },
        model_target=copy_target,
        postprocess_strategy="none",
    )["target"]
    geom_edit = edit_honeybee_objects(
        garden_root=str(root),
        targets=[f1],
        geometry={
            "type": "Face3D",
            "boundary": [[0.0, 0.0, 1.0], [3.0, 0.0, 1.0], [3.0, 3.0, 1.0], [0.0, 3.0, 1.0]],
        },
        display_name="ResizedFace",
        postprocess_strategy="none",
    )
    assert geom_edit["summary_view"]["edited_count"] == 1
    updated_face = find_object(load_honeybee_model(root, copy_target), f1)
    assert updated_face.display_name == "ResizedFace"
    assert updated_face.area == pytest.approx(9.0)

