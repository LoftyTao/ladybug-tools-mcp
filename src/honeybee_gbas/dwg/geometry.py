"""Geometry comparison, oblique wall projection and opening profile helpers."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from heapq import heappop, heappush
from math import atan, cos, dist, hypot, radians, sin, tan, ulp

from honeybee.face import Face
from ladybug_geometry.geometry3d import Face3D, Point3D
from ladybug_geometry.triangulation import earcut
from shapely import STRtree, set_precision
from shapely.affinity import translate
from shapely.geometry import Polygon, box
from shapely.ops import unary_union
from shapely.validation import explain_validity

from .. import model

RATIO_EPSILON = 1e-10
AREA_EPSILON = 1e-7
PLANE_NORMAL_LIMIT_DEGREES = 1.0
OVERLAY_PRECISION_MM = 1e-7


def _convex_region(polygon):
    tolerance = max(1e-7, max(ulp(value) for value in polygon.bounds) * 4)
    return not polygon.interiors and polygon.boundary.hausdorff_distance(polygon.convex_hull.boundary) <= tolerance


def convex_regions(polygon):
    if polygon.is_empty or not polygon.is_valid or polygon.area <= 0:
        raise ValueError("Native regions require a valid positive-area polygon")
    source = set_precision(polygon, 0.0)
    origin_x, origin_y, _, _ = source.bounds
    polygon = translate(source, -origin_x, -origin_y)
    tolerance = max(1e-6, polygon.area * 1e-12)
    if _convex_region(polygon):
        return [source]
    points = list(polygon.exterior.coords)[:-1]
    holes = []
    for ring in polygon.interiors:
        holes.append(len(points))
        points.extend(list(ring.coords)[:-1])
    indices = earcut([value for point in points for value in point], holes or None)
    regions = {index // 3: Polygon([points[value] for value in indices[index:index + 3]])
               for index in range(0, len(indices), 3)}
    if any(not part.is_valid or part.area <= 0 for part in regions.values()):
        raise ValueError("Native regions require valid positive-area triangulation")
    edges = defaultdict(list)
    neighbors = defaultdict(set)
    for identity, part in regions.items():
        ring = list(part.exterior.coords)
        for first, last in zip(ring, ring[1:]):
            edges[tuple(sorted((first, last)))].append(identity)
    for shared in edges.values():
        for first in shared:
            neighbors[first].update(set(shared) - {first})
    candidates = []

    def candidate(first, second):
        first, second = sorted((first, second))
        a, b = regions[first], regions[second]
        shared = a.boundary.intersection(b.boundary).length
        merged = a.union(b)
        if shared > 0 and merged.geom_type == "Polygon" and merged.is_valid and _convex_region(merged):
            heappush(candidates, (-shared, *merged.bounds, first, second, merged))

    for first in regions:
        for second in sorted(neighbors[first]):
            if first < second:
                candidate(first, second)
    identity = len(regions)
    while candidates:
        _, _, _, _, _, first, second, merged = heappop(candidates)
        if first not in regions or second not in regions:
            continue
        adjacent = (neighbors.pop(first) | neighbors.pop(second)) - {first, second}
        regions.pop(first)
        regions.pop(second)
        regions[identity] = merged
        neighbors[identity] = adjacent
        for other in sorted(adjacent):
            neighbors[other].difference_update((first, second))
            neighbors[other].add(identity)
            candidate(identity, other)
        identity += 1
    result = list(regions.values())
    union = unary_union(result)
    if polygon.symmetric_difference(union).area > tolerance or abs(sum(part.area for part in result) - polygon.area) > tolerance:
        raise ValueError("Native regions require conserved concavities and courtyard coverage")
    result = [translate(part, origin_x, origin_y) for part in result]
    tolerance = max(tolerance, source.length * max(ulp(value) for value in source.bounds) * 2)
    if source.symmetric_difference(unary_union(result)).area > tolerance or abs(sum(part.area for part in result) - source.area) > tolerance:
        raise ValueError("Native region placement requires conserved area and courtyard coverage")
    return sorted(result, key=lambda part: (*part.bounds, part.area))


def simple_roof_regions(shape):
    regions = convex_regions(shape)
    while len(regions) > 1:
        pairs = []
        for i, j in STRtree(regions).query(regions, predicate="touches").T:
            if i >= j:
                continue
            first, second = regions[i], regions[j]
            seam = first.boundary.intersection(second.boundary).length
            if seam <= 0:
                continue
            joined = first.union(second)
            if joined.geom_type != "Polygon" or not joined.is_valid or joined.interiors:
                continue
            ring = list(joined.exterior.coords)[:-1]
            sign = 1 if joined.exterior.is_ccw else -1
            reflex = sum(sign * ((b[0]-a[0]) * (c[1]-b[1]) - (b[1]-a[1]) * (c[0]-b[0])) < -1e-12 * dist(a, b) * dist(b, c)
                         for a, b, c in zip(ring[-1:] + ring[:-1], ring, ring[1:] + ring[:1]))
            pairs.append((-seam, reflex, i, j, joined))
        if not pairs:
            break
        used, merged = set(), []
        for _, _, i, j, joined in sorted(pairs, key=lambda pair: pair[:-1]):
            if i not in used and j not in used:
                used.update((i, j))
                merged.append(joined)
        regions = [piece for i, piece in enumerate(regions) if i not in used] + merged
    union = unary_union(regions)
    if max(shape.symmetric_difference(union).area, abs(sum(p.area for p in regions) - union.area)) > shape.area * 1e-10:
        raise ValueError("Simple roof regions require conserved opaque area and disjoint interiors")
    return sorted(regions, key=lambda p: (*p.bounds, p.area))


@dataclass(frozen=True)
class _Surface:
    identifier: str
    kind: str
    geometry: Face3D
    source_identifier: str = ""
    host_identifier: str = ""


def _points(surface):
    return tuple(surface.geometry.boundary) + tuple(
        point for hole in surface.geometry.holes or () for point in hole
    )


def _polygon(surface, plane, decodings=None, shared_vertices=None):
    def ring(points):
        return [tuple(plane.xyz_to_xy(shared_vertices.get(tuple(point), point) if shared_vertices else point)) for point in points]

    polygon = Polygon(
        ring(surface.geometry.boundary),
        [ring(hole) for hole in surface.geometry.holes or ()],
    )
    if polygon.is_valid:
        stable = set_precision(polygon, OVERLAY_PRECISION_MM)
        return stable if stable.area > AREA_EPSILON and abs(stable.area - polygon.area) <= max(AREA_EPSILON, polygon.area * 1e-9) else polygon
    decoded = polygon.buffer(0)
    limit = max(AREA_EPSILON, abs(polygon.area) * 1e-9)
    if decoded.is_empty or not decoded.is_valid or abs(decoded.area - polygon.area) > limit:
        return polygon
    if decodings is not None:
        decodings.append({"identifier": surface.identifier, "encoding": "area_preserving_projected_boundary", "original_area_mm2": polygon.area, "decoded_area_mm2": decoded.area, "area_delta_mm2": decoded.area - polygon.area, "original_validity": explain_validity(polygon)})
    stable = set_precision(decoded, OVERLAY_PRECISION_MM)
    return stable if stable.area > AREA_EPSILON and abs(stable.area - decoded.area) <= limit else decoded


def _plane_report(plane):
    return {
        "origin_mm": list(plane.o),
        "normal": list(plane.n),
        "offset_mm": plane.n.dot(plane.o),
    }


def _plane_distance(first, second):
    return max(second.geometry.plane.distance_to_point(point) for point in _points(first))


def _coplanar(first, second, absolute_tolerance_mm):
    limit = absolute_tolerance_mm + 1e-7
    parallel = abs(first.geometry.normal.dot(second.geometry.normal)) >= cos(radians(PLANE_NORMAL_LIMIT_DEGREES))
    return parallel and _plane_distance(first, second) <= limit and _plane_distance(second, first) <= limit


def _groups(sources, observed, absolute_tolerance_mm):
    groups = []
    for side, surfaces in (("source", sources), ("observed", observed)):
        for surface in surfaces:
            for group in groups:
                if surface.kind == group["kind"] and all(
                    _coplanar(surface, member, absolute_tolerance_mm)
                    for member in group["source"] + group["observed"]
                ):
                    break
            else:
                group = {"kind": surface.kind, "plane": surface.geometry.plane, "source": [], "observed": []}
                groups.append(group)
            group[side].append(surface)
    return groups


def _metrics(source_area, observed_area, overlap_area, tolerance):
    overlap_area = max(0.0, min(source_area, observed_area, overlap_area))
    missing_area = max(0.0, source_area - overlap_area)
    extra_area = max(0.0, observed_area - overlap_area)
    missing_ratio = missing_area / source_area if source_area > AREA_EPSILON else 0.0
    extra_ratio = extra_area / source_area if source_area > AREA_EPSILON else float(extra_area > AREA_EPSILON)
    relative = abs(observed_area - source_area) / source_area if source_area > AREA_EPSILON else float(observed_area > AREA_EPSILON)
    return {
        "source_area_m2": source_area / 1e6,
        "observed_area_m2": observed_area / 1e6,
        "overlap_area_m2": overlap_area / 1e6,
        "missing_area_m2": missing_area / 1e6,
        "extra_area_m2": extra_area / 1e6,
        "missing_ratio": missing_ratio,
        "extra_ratio": extra_ratio,
        "coverage": 1.0 - missing_ratio,
        "relative_area_difference": relative,
        "passed": max(missing_ratio, extra_ratio, relative) <= tolerance + RATIO_EPSILON,
    }


def _compare(sources, observed, tolerance, absolute_tolerance_mm):
    plane_groups, source_components, observed_components = [], [], []
    decodings = []
    source_area = observed_area = overlap_area = source_overlap = observed_overlap = 0.0
    for group in _groups(sources, observed, absolute_tolerance_mm):
        source_polygons = [_polygon(surface, group["plane"], decodings) for surface in group["source"]]
        observed_polygons = [_polygon(surface, group["plane"], decodings) for surface in group["observed"]]
        source_union, observed_union = unary_union(source_polygons), unary_union(observed_polygons)
        intersection = source_union.intersection(observed_union).area
        source_area += source_union.area
        observed_area += observed_union.area
        overlap_area += intersection
        source_overlap += max(0.0, sum(polygon.area for polygon in source_polygons) - source_union.area)
        observed_overlap += max(0.0, sum(polygon.area for polygon in observed_polygons) - observed_union.area)
        plane_groups.append({
            "plane": _plane_report(group["plane"]),
            "source_identifiers": [surface.identifier for surface in group["source"]],
            "observed_identifiers": [surface.identifier for surface in group["observed"]],
            **_metrics(source_union.area, observed_union.area, intersection, tolerance),
        })
        for surface, polygon in zip(group["source"], source_polygons):
            covered = polygon.intersection(observed_union).area
            missing = max(0.0, polygon.area - covered)
            ratio = missing / polygon.area if polygon.area > AREA_EPSILON else 0.0
            source_components.append({
                "identifier": surface.identifier,
                "source_area_m2": polygon.area / 1e6,
                "observed_covered_area_m2": covered / 1e6,
                "missing_area_m2": missing / 1e6,
                "missing_ratio": ratio,
                "coverage": 1.0 - ratio,
                "passed": ratio <= tolerance + RATIO_EPSILON,
            })
        for surface, polygon in zip(group["observed"], observed_polygons):
            covered = polygon.intersection(source_union).area
            extra = max(0.0, polygon.area - covered)
            ratio = extra / polygon.area if polygon.area > AREA_EPSILON else 0.0
            observed_components.append({
                "identifier": surface.identifier,
                "source_identifier": surface.source_identifier,
                "observed_area_m2": polygon.area / 1e6,
                "source_covered_area_m2": covered / 1e6,
                "extra_area_m2": extra / 1e6,
                "extra_ratio": ratio,
                "coverage": 1.0 - ratio,
                "passed": ratio <= tolerance + RATIO_EPSILON,
            })
    metrics = _metrics(source_area, observed_area, overlap_area, tolerance)
    metrics.update({
        "source_overlap_area_m2": source_overlap / 1e6,
        "observed_overlap_area_m2": observed_overlap / 1e6,
        "source_surfaces": source_components,
        "observed_surfaces": observed_components,
        "plane_groups": plane_groups,
        "polygon_decodings": decodings,
    })
    metrics["passed"] = metrics["passed"] and all(
        item["passed"] for item in source_components + observed_components
    )
    return metrics


def wall_point(row, along, elevation):
    first, last = row["start_mm"], row["end_mm"]
    length = hypot(last[0] - first[0], last[1] - first[1])
    ux, uy = (last[0] - first[0]) / length, (last[1] - first[1]) / length
    shift = -tan(row.get("oblique_angle", 0.0)) * (elevation - first[2])
    return first[0] + along * ux - shift * uy, first[1] + along * uy + shift * ux, elevation


def wall_points(row):
    first, last = row["start_mm"], row["end_mm"]
    length = hypot(last[0] - first[0], last[1] - first[1])
    rise = last[2] - first[2]
    if row.get("oblique_angle"):
        angle = row["oblique_angle"]
        ux, uy = (last[0] - first[0]) / length, (last[1] - first[1]) / length
        normal = (uy * cos(angle), -ux * cos(angle), -sin(angle))
        distance = sum((last[index] - first[index]) * normal[index] for index in range(3))
        projected = tuple(last[index] - distance * normal[index] for index in range(3))
        points = [first, projected, wall_point(row, length, first[2] + row["height_mm"]), wall_point(row, 0, first[2] + row["height_mm"])]
        clean = []
        for point in points:
            if not clean or sum((a - b) ** 2 for a, b in zip(clean[-1], point)) > 1e-12:
                clean.append(point)
        if len(clean) > 1 and sum((a - b) ** 2 for a, b in zip(clean[0], clean[-1])) <= 1e-12:
            clean.pop()
        return clean
    if abs(rise) > 1e-8 and not row.get("oblique_angle"):
        if not row.get("profile_mm"):
            return [first, last, (last[0], last[1], last[2] + row["height_mm"]), (first[0], first[1], first[2] + row["height_mm"])]
        distance = hypot(length, rise)
        ux, uy = (last[0] - first[0]) / length, (last[1] - first[1]) / length
        points = [first, last, *[(first[0] + ux * (along * length - height * rise) / distance,
                                first[1] + uy * (along * length - height * rise) / distance,
                                first[2] + (along * rise + height * length) / distance) for along, height in reversed(row["profile_mm"])]]
        clean = []
        for point in points:
            if not clean or sum((a - b) ** 2 for a, b in zip(clean[-1], point)) > 1e-12:
                clean.append(point)
        if len(clean) > 1 and sum((a - b) ** 2 for a, b in zip(clean[0], clean[-1])) <= 1e-12:
            clean.pop()
        return clean
    profile = row.get("profile_mm") or [(0.0, row["height_mm"]), (length, row["height_mm"])]
    return [first, last, *[wall_point(row, along, first[2] + height) for along, height in reversed(profile)]]


def opening_boundary_profile(row, boundary):
    angle = row["angle_rad"]
    nx, ny, nz = boundary["normal"]
    direction = 1.0 if -nx * sin(angle) + ny * cos(angle) < -1e-6 else -1.0
    return [(direction * x, z) for x, z in boundary["points"]]


def opening_points(row, host, profile=None):
    profile = row.get("profile_mm", ()) if profile is None else profile
    x, y, z = row["position_mm"]
    angle = row["angle_rad"]
    first, last = host["start_mm"], host["end_mm"]
    length = hypot(last[0] - first[0], last[1] - first[1])
    ux, uy = (last[0] - first[0]) / length, (last[1] - first[1]) / length
    oblique = host.get("oblique_angle", 0.0)
    result = []
    for u, v in profile:
        elevation = z + v * row["height_mm"] / 1200 * cos(oblique)
        shift = -tan(oblique) * (elevation - first[2])
        along = u * row["width_mm"] / 1200
        result.append((x + along * cos(angle) - shift * uy, y + along * sin(angle) + shift * ux, elevation))
    return result


def source_oblique_wall(face, room, floor, geometry=None):
    from .walls import source_wall

    geometry = geometry or face.geometry
    scale = floor["scale"]
    normal = face.normal
    horizontal = hypot(normal.x, normal.y)
    if abs(normal.z) <= 1e-8 or horizontal <= 1e-4 or geometry.holes:
        return None
    if any(max(item.plane.distance_to_point(point) * scale for point in (*item.boundary, *(point for ring in item.holes or () for point in ring))) > 0.001 for item in (geometry, face.geometry)):
        return None
    bottom = min(point.z for point in geometry.boundary)
    slope = normal.z / horizontal
    left = (-normal.x / horizontal, -normal.y / horizontal)
    boundary = tuple(Point3D(point.x - (point.z - bottom) * slope * left[0], point.y - (point.z - bottom) * slope * left[1], point.z) for point in geometry.boundary)
    flattened = Face(face.identifier, Face3D(boundary), face.type, face.boundary_condition)
    flattened.properties.energy.construction = face.properties.energy.construction
    row = source_wall(flattened, room, floor, allow_base=True)
    if row is None:
        return None
    first, last = row["start_mm"], row["end_mm"]
    length = hypot(last[0] - first[0], last[1] - first[1])
    left = (-(last[1] - first[1]) / length, (last[0] - first[0]) / length)
    row.update(oblique_angle=-atan(-normal.z / (normal.x * left[0] + normal.y * left[1])), source_oblique=True, profile_status="source_oblique_native_wall")
    candidate = Face3D(tuple(Point3D(point[0] - floor["offset_mm"][0], point[1] - floor["offset_mm"][1], point[2] + floor["reference_elevation_mm"]) for point in wall_points(row)))
    source = geometry.scale(scale)
    expected = _polygon(_Surface(face.identifier, "Wall", source), source.plane)
    actual = _polygon(_Surface(face.identifier, "Wall", candidate), source.plane)
    if max(source.plane.distance_to_point(point) for point in candidate.boundary) > 0.001 or expected.symmetric_difference(actual).area > max(1.0, expected.area * 1e-8):
        return None
    row.update(source_area_m2=source.area / 1e6, native_area_m2=candidate.area / 1e6)
    return row


def sloped_oblique_wall(face, room, floor, geometry=None):

    geometry = geometry or face.geometry
    horizontal = hypot(face.normal.x, face.normal.y)
    if abs(face.normal.z) <= 1e-8 or horizontal <= 1e-4 or geometry.holes:
        return None
    scale = floor["scale"]
    source = geometry.scale(scale)
    if max(source.plane.distance_to_point(point) for point in source.boundary) > 0.001:
        return None
    top, bottom = source.max.z, source.min.z
    if top - bottom <= 0.001:
        return None
    points = list(source.boundary)
    expected = _polygon(_Surface(face.identifier, "Wall", source), source.plane)
    for index, first in enumerate(points):
        if first.z - bottom > 0.001:
            continue
        for last in (points[index - 1], points[(index + 1) % len(points)]):
            rise = last.z - first.z
            if rise <= 0.001:
                continue
            ux, uy = -face.normal.y / horizontal, face.normal.x / horizontal
            along = (last.x - first.x) * ux + (last.y - first.y) * uy
            reversed_axis = along < 0
            if reversed_axis:
                ux, uy, along = -ux, -uy, -along
            if along <= 0.01:
                continue
            angle = atan(face.normal.z / (-face.normal.x * uy + face.normal.y * ux))
            dx, dy = floor["offset_mm"]
            row = {"identifier": face.identifier, "source_identifiers": [face.identifier], "story": floor["story"], "source_room": room.identifier,
                   "start_mm": (first.x + dx, first.y + dy, first.z - floor["reference_elevation_mm"]),
                   "end_mm": (first.x + along * ux + dx, first.y + along * uy + dy, first.z + rise / cos(angle) ** 2 - floor["reference_elevation_mm"]),
                   "height_mm": top - first.z, "thickness_mm": max(1.0, model.face_thickness_m(face) * 1000),
                    "oblique_angle": angle, "openings": [], "neighbors": [0, 0, 0, 0],
                    "left_space": 0 if reversed_axis else floor["room_handle"], "right_space": floor["room_handle"] if reversed_axis else 0,
                   "source_oblique": True, "source_sloped_base": True, "source_oblique_sloped_base": True,
                   "source_elevated": first.z - model.room_floor_elevation(room) * scale > 0.5,
                   "profile_status": "native_oblique_3D_baseline_side_projection"}
            candidate = Face3D(tuple(Point3D(point[0] - dx, point[1] - dy, point[2] + floor["reference_elevation_mm"]) for point in wall_points(row)))
            actual = _polygon(_Surface(face.identifier, "Wall", candidate), source.plane)
            if max(source.plane.distance_to_point(point) for point in candidate.boundary) <= 0.001 and expected.symmetric_difference(actual).area <= max(1.0, expected.area * 1e-8):
                row.update(source_area_m2=source.area / 1e6, native_area_m2=candidate.area / 1e6)
                return row
    return None


def polygons(shape, min_area=1e-6):
    if shape.geom_type == "Polygon":
        return [shape] if shape.area > min_area else []
    return [piece for item in getattr(shape, "geoms", ()) for piece in polygons(item, min_area)]


def source_opening_parts(item, walls, scale, limits):
    if item.host_type != "Wall" or abs(item.normal.z) > 1e-4:
        return []
    ux, uy = item.normal.y, -item.normal.x
    length = hypot(ux, uy)
    ux, uy = ux / length, uy / length
    origin = item.boundary[0].scale(scale)
    source = set_precision(Polygon([((point.x * scale - origin.x) * ux + (point.y * scale - origin.y) * uy, point.z * scale) for point in item.boundary]), OVERLAY_PRECISION_MM)
    candidates = []
    elevation = limits[item.room_identifier][0]
    for index, segment in enumerate(walls):
        if abs(segment.normal.dot(item.normal)) < 0.9999 or abs(limits[segment.room_identifier][0] - elevation) * scale > 0.5:
            continue
        points = (segment.start.scale(scale), segment.end.scale(scale))
        if max(abs((point.x - origin.x) * uy - (point.y - origin.y) * ux) for point in points) > 0.5:
            continue
        low, high = sorted((point.x - origin.x) * ux + (point.y - origin.y) * uy for point in points)
        base, height = limits[segment.room_identifier]
        clipped = source.intersection(box(low, base * scale, high, (base + height) * scale))
        if clipped.area > 1e-6:
            candidates.append((segment.face_identifier != item.host_identifier, segment.room_identifier != item.room_identifier, segment.exterior != item.host_exterior, index, clipped))
    covered = Polygon()
    result = []
    for _, _, _, index, clipped in sorted(candidates, key=lambda row: row[:4]):
        segment = walls[index]
        dx, dy = (segment.end.x - segment.start.x) * scale, (segment.end.y - segment.start.y) * scale
        length = hypot(dx, dy)
        sx, sy = segment.start.x * scale, segment.start.y * scale
        for polygon in polygons(clipped.difference(covered)):
            if polygon.interiors:
                continue
            coordinates = [(((origin.x + x * ux - sx) * dx + (origin.y + x * uy - sy) * dy) / length, z) for x, z in list(polygon.exterior.coords)[:-1]]
            low, high = min(x for x, z in coordinates), max(x for x, z in coordinates)
            bottom, top = min(z for x, z in coordinates), max(z for x, z in coordinates)
            if high - low <= 1e-6 or top - bottom <= 1e-6:
                continue
            center = (low + high) / 2
            profile = [((x - center) * 1200 / (high - low), (z - bottom) * 1200 / (top - bottom)) for x, z in coordinates]
            result.append({"host": index, "low": low, "high": high, "bottom": bottom, "top": top, "profile": profile})
        covered = unary_union([covered, clipped])
    return result


def area_metrics(expected, observed, tolerance):
    missing = expected.difference(observed).area
    extra = observed.difference(expected).area
    limit = max(1.0, expected.area * tolerance)
    return {"source_area_m2": expected.area / 1e6, "native_area_m2": observed.area / 1e6, "missing_area_m2": missing / 1e6, "extra_area_m2": extra / 1e6, "passed": missing <= limit and extra <= limit}


def coverage(geometry, candidates, scale, tolerance=0.05, check_extra=True, expected_shape=None):
    geometry = geometry.scale(scale)
    plane = geometry.plane
    decodings = []
    expected = _polygon(_Surface("Source", "Surface", geometry), plane, decodings)
    if expected_shape is not None:
        expected = expected_shape
    if not expected.is_valid or expected.area <= 0 and expected_shape is None:
        area = max(0.0, expected.area) / 1e6
        return {"passed": False, "status": "source_polygon_review_required", "source_area_m2": area, "native_area_m2": 0.0, "missing_area_m2": area, "extra_area_m2": 0.0}
    polygons = []
    rejected = 0
    for boundary, holes in candidates:
        points = [Point3D(*point) for point in boundary]
        hole_points = [[Point3D(*point) for point in hole] for hole in holes]
        candidate = Face3D(tuple(points), holes=tuple(tuple(hole) for hole in hole_points) or None)
        normal = candidate.normal
        distance = max(plane.distance_to_point(point) for point in (*points, *(point for hole in hole_points for point in hole)))
        if abs(normal.dot(geometry.normal)) < cos(radians(1.0)) or distance > 1.0 + 1e-6:
            rejected += 1
            continue
        polygon = _polygon(_Surface(f"Native:{len(polygons) + rejected}", "Surface", candidate), plane, decodings)
        if polygon.is_valid:
            polygons.append(polygon)
        else:
            rejected += 1
    result = area_metrics(expected, unary_union(polygons), tolerance)
    if not check_extra:
        result["passed"] = result["missing_area_m2"] * 1e6 <= max(1.0, expected.area * tolerance)
        result["extra_area_scope"] = "room_wall_plane_unions"
    result.update(status="native_geometry_compared", native_parts=len(polygons), rejected_parts=rejected, polygon_decodings=decodings)
    return result
