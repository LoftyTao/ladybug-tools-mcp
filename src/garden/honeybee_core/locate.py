"""Locate Honeybee objects and parent paths inside a model."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from honeybee.aperture import Aperture
from honeybee.door import Door
from honeybee.face import Face
from honeybee.model import Model
from honeybee.room import Room

from garden.honeybee_core.targets import normalize_honeybee_object_target


def _parent_key(parent: dict[str, Any] | None) -> tuple[tuple[str, str], ...]:
    if not parent:
        return ()
    return tuple(
        sorted(
            (str(key), str(value))
            for key, value in parent.items()
            if value is not None
        )
    )


def _extract_requested_parent(ref: dict[str, Any]) -> tuple[bool, dict[str, str]]:
    has_parent_key = "parent" in ref
    raw_parent = ref.get("parent")
    if not raw_parent:
        return has_parent_key, {}
    return has_parent_key, {
        str(key): str(value)
        for key, value in raw_parent.items()
        if value is not None
    }


def _select_candidate(
    matches: list[tuple[Any, dict[str, str]]],
    *,
    kind: str,
    identifier: str,
    has_parent_key: bool,
    req_parent: dict[str, str],
    exact_lookup: Any = None,
) -> Any:
    if not matches:
        raise ValueError(f"Honeybee {kind} not found: {identifier}")
    if req_parent:
        if exact_lookup is not None:
            return exact_lookup
        for obj, parent in matches:
            if parent == req_parent:
                return obj
        subset = [
            obj
            for obj, parent in matches
            if all(parent.get(key) == val for key, val in req_parent.items())
        ]
        if len(subset) == 1:
            return subset[0]
        if len(subset) > 1:
            raise ValueError(
                f"Ambiguous Honeybee {kind} identifier {identifier!r} under parent "
                f"{req_parent}; specify a more specific parent path."
            )
        raise ValueError(
            f"Honeybee {kind} not found: {identifier} (parent={req_parent})"
        )
    if has_parent_key and len(matches) > 1:
        if exact_lookup is not None:
            return exact_lookup
        for obj, parent in matches:
            if not parent:
                return obj
    return matches[0][0]


def _face_entries(face: Face, parent: dict[str, str] | None = None):
    yield "face", face, parent
    face_parent = {**(parent or {}), "face_identifier": face.identifier}
    for kind, children in (("aperture", face.apertures), ("door", face.doors)):
        for child in children:
            yield kind, child, face_parent
            for shade in child.shades:
                yield "shade", shade, {**face_parent, f"{kind}_identifier": child.identifier}
    for shade in face.shades:
        yield "shade", shade, face_parent


def iter_model_objects(model: Model):
    """Use the same object order for search, single lookup and batch indexes."""
    for room in model.rooms:
        yield "room", room, None
        parent = {"room_identifier": room.identifier}
        for face in room.faces:
            yield from _face_entries(face, parent)
        for shade in room.shades:
            yield "shade", shade, parent
    for face in model.orphaned_faces:
        yield from _face_entries(face)
    for kind, objects in (
        ("aperture", model.orphaned_apertures),
        ("door", model.orphaned_doors),
        ("shade", model.orphaned_shades),
    ):
        for item in objects:
            yield kind, item, None


class HoneybeeModelObjectIndex:
    """Lazy, per-model index supporting parent-path disambiguation and scoped invalidation."""

    def __init__(self, model: Model) -> None:
        self.model = model
        self._rooms: dict[str, Room] | None = None
        self._objects: dict[tuple[str, str], list[tuple[Any, dict[str, str]]]] | None = None
        self._by_parent: dict[tuple[str, str, tuple[tuple[str, str], ...]], Any] | None = None

    def invalidate(self, *, object_types: Iterable[str] | None = None) -> None:
        """Invalidate cached index entries (all entries, or only affected object types)."""
        if object_types is None:
            self._rooms = None
            self._objects = None
            self._by_parent = None
            return
        affected = {str(item) for item in object_types}
        if "room" in affected:
            self._rooms = None
            self._objects = None
            self._by_parent = None
        elif affected:
            self._objects = None
            self._by_parent = None

    def _ensure_rooms(self) -> dict[str, Room]:
        if self._rooms is None:
            rooms: dict[str, Room] = {}
            for room in self.model.rooms:
                rooms.setdefault(room.identifier, room)
            self._rooms = rooms
        return self._rooms

    def _ensure_objects(
        self,
    ) -> tuple[
        dict[tuple[str, str], list[tuple[Any, dict[str, str]]]],
        dict[tuple[str, str, tuple[tuple[str, str], ...]], Any],
    ]:
        if self._objects is None or self._by_parent is None:
            objects: dict[tuple[str, str], list[tuple[Any, dict[str, str]]]] = {}
            by_parent: dict[tuple[str, str, tuple[tuple[str, str], ...]], Any] = {}
            for obj_type, obj, parent in iter_model_objects(self.model):
                if obj_type == "room":
                    continue
                parent_dict = dict(parent) if parent else {}
                objects.setdefault((obj_type, obj.identifier), []).append((obj, parent_dict))
                by_parent.setdefault((obj_type, obj.identifier, _parent_key(parent_dict)), obj)
            self._objects = objects
            self._by_parent = by_parent
        return self._objects, self._by_parent

    def find(self, target: dict[str, Any]) -> Any:
        ref = normalize_honeybee_object_target(target)
        kind, identifier = ref["object_type"], ref["object_identifier"]
        has_parent_key, req_parent = _extract_requested_parent(ref)
        if kind == "room":
            if req_parent:
                raise ValueError(f"Honeybee room not found: {identifier} (parent={req_parent})")
            found = self._ensure_rooms().get(identifier)
            if found is None:
                raise ValueError(f"Honeybee {kind} not found: {identifier}")
            return found

        objects, by_parent = self._ensure_objects()
        matches = objects.get((kind, identifier), [])
        exact_lookup = None
        if req_parent:
            exact_lookup = by_parent.get((kind, identifier, _parent_key(req_parent)))
        elif has_parent_key and len(matches) > 1:
            exact_lookup = by_parent.get((kind, identifier, ()))
        return _select_candidate(
            matches,
            kind=kind,
            identifier=identifier,
            has_parent_key=has_parent_key,
            req_parent=req_parent,
            exact_lookup=exact_lookup,
        )


def find_object(
    model: Model,
    target: dict[str, Any],
    *,
    index: HoneybeeModelObjectIndex | None = None,
) -> Any:
    """Find one object, optionally sharing a batch index on this model only."""
    if index is not None and index.model is model:
        return index.find(target)
    ref = normalize_honeybee_object_target(target)
    kind, identifier = ref["object_type"], ref["object_identifier"]
    has_parent_key, req_parent = _extract_requested_parent(ref)
    if kind == "room":
        if req_parent:
            raise ValueError(f"Honeybee room not found: {identifier} (parent={req_parent})")
        for room in model.rooms:
            if room.identifier == identifier:
                return room
        raise ValueError(f"Honeybee {kind} not found: {identifier}")

    matches = [
        (obj, dict(parent) if parent else {})
        for obj_type, obj, parent in iter_model_objects(model)
        if obj_type == kind and obj.identifier == identifier
    ]
    return _select_candidate(
        matches,
        kind=kind,
        identifier=identifier,
        has_parent_key=has_parent_key,
        req_parent=req_parent,
    )


def ensure_face_host(host: Any) -> Face:
    """Validate a Face host."""
    if not isinstance(host, Face):
        raise ValueError("Host target must identify a Honeybee Face.")
    return host


def ensure_shade_host(host: Any) -> None:
    """Validate whether a host can accept shades."""
    if not isinstance(host, (Room, Face, Aperture, Door)):
        raise ValueError("Shade host must be a Room, Face, Aperture, or Door target.")
