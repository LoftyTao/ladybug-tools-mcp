"""Select a Radiance output by recipe and match its files to SensorGrid metadata."""

from __future__ import annotations

from collections.abc import Iterator
from fnmatch import fnmatchcase
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from garden.paths import resolve_contained_path, slugify_name

_DEFAULT_OUTPUTS = {
    "annual-daylight": ("da",),
    "annual-daylight-enhanced": ("da",),
    "annual-irradiance": ("average-irradiance", "cumulative-radiation", "peak-irradiance"),
    "direct-sun-hours": ("cumulative-sun-hours", "direct-sun-hours", "results"),
    "cumulative-radiation": ("cumulative-radiation", "average-irradiance", "results"),
    "pmv-comfort-map": ("tcp", "hsp", "csp"),
    "utci-comfort-map": ("tcp", "hsp", "csp"),
    "adaptive-comfort-map": ("tcp", "hsp", "csp"),
}
_UNITS = {
    "da": "%", "cda": "%", "udi": "%", "udi-lower": "%", "udi-upper": "%",
    "average-irradiance": "W/m2", "peak-irradiance": "W/m2", "cumulative-radiation": "kWh/m2",
    "cumulative-sun-hours": "hr", "direct-sun-hours": "hr", "daylight-factor": "%",
}
_SCALAR_SUFFIXES = {".res", ".csv", ".txt", ".da", ".cda", ".udi", ".ase", ".ga"}


def output_paths(record: dict[str, Any]) -> dict[str, str]:
    outputs = record.get("outputs") or []
    if isinstance(outputs, dict):
        return {key: str(path) for key, path in outputs.items() if path}
    return {o["name"]: o["path"] for o in outputs if o.get("name") and o.get("path")}


def grid_directories(root: Path) -> Iterator[Path]:
    """Include grouped outputs but never follow a metadata path outside its output."""
    if root.is_dir():
        for info in sorted(root.rglob("grids_info.json")):
            info.resolve().relative_to(root.resolve())
            yield info.parent


def select_grid_folder(
    root: Path,
    record: dict[str, Any],
    output_name: str | None,
    result_subfolder: str | None = None,
) -> tuple[str, Path] | None:
    """Use the same scalar output for summaries and visualization by default."""
    paths = output_paths(record)
    recipe = str(record.get("recipe", "")).lower()
    if recipe.startswith("annual-daylight") and "metrics" in paths:
        paths.setdefault("da", str(Path(paths["metrics"]) / "da"))
    names = (output_name,) if output_name else _DEFAULT_OUTPUTS.get(recipe, ("results", *paths))
    for name in dict.fromkeys(names):
        if name not in paths:
            continue
        folder = resolve_contained_path(root, paths[name], label="Radiance output")
        if result_subfolder:
            folder = resolve_contained_path(folder, result_subfolder, label="Result subfolder")
        if not folder.is_dir():
            continue
        if not (folder / "grids_info.json").is_file():
            # Some annual recipes publish just a metrics directory.
            folders = list(grid_directories(folder))
            if len(folders) != 1:
                continue
            folder = folders[0]
        resolve_contained_path(folder, "grids_info.json", label="Grid metadata")
        if (folder / "sun-up-hours.txt").is_file() and name in {"results", "results-direct"}:
            continue
        return name, folder
    return None


def grid_files(
    folder: Path, grid_filter: str = "*", *, suffixes: set[str] = _SCALAR_SUFFIXES
) -> Iterator[tuple[str, Path, int]]:
    """Yield only declared grid files. Group IDs are significant, also for filtering."""
    info = resolve_contained_path(folder, "grids_info.json", label="Grid metadata")
    seen: set[str] = set()
    for grid in json.loads(info.read_text(encoding="utf-8")):
        gid = grid.get("full_id") or grid.get("identifier") or grid.get("name")
        if not gid or gid in seen:
            raise ValueError(f"Missing or duplicate SensorGrid ID in {info.name}: {gid!r}.")
        seen.add(gid)
        if grid_filter and not fnmatchcase(gid, grid_filter):
            continue
        stem = resolve_contained_path(folder, gid, label="SensorGrid ID")
        candidates = [Path(f"{stem}{ext}") for ext in sorted(suffixes)]
        matches = [path for path in candidates if path.is_file()]
        if len(matches) != 1:
            raise ValueError(f"Expected one result file for grid {gid!r}, found {len(matches)}.")
        path = matches[0].resolve()
        path.relative_to(folder.resolve())
        yield gid, path, int(grid["count"])


def grid_unit(folder: Path, output_name: str, recipe: str) -> str | None:
    path = resolve_contained_path(folder, "vis_metadata.json")
    if path.is_file():
        unit = json.loads(path.read_text(encoding="utf-8")).get("unit")
        if unit:
            return unit
    return _UNITS.get(output_name, _UNITS.get(recipe))


def result_identifier(run_id: str, kind: str, *selection: Any) -> str:
    """Distinguish filters, datasets and runs even after filesystem slugging."""
    identity = json.dumps([run_id, kind, *selection], sort_keys=True, ensure_ascii=False)
    digest = sha256(identity.encode()).hexdigest()[:12]
    return f"{slugify_name(run_id)[:60]}_{slugify_name(kind)[:48]}_{digest}"
