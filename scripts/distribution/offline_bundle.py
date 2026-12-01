"""Shared runtime layout, verified downloads and native launcher for offline distributions."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from typing import Any
import urllib.request
from zipfile import ZipFile

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_DIR = REPO_ROOT / "build" / "offline-cache"
DEFAULT_MANIFEST = REPO_ROOT / "scripts" / "distribution" / "runtime_manifest.windows-x64.json"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def dir_stats(root: Path) -> dict[str, int]:
    if not root.exists():
        return {"files": 0, "bytes": 0}
    files = 0
    total = 0
    for item in root.rglob("*"):
        if item.is_file() and not item.is_symlink():
            files += 1
            total += item.stat().st_size
    return {"files": files, "bytes": total}


def read_project_version() -> str:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def _inject_tls_store() -> None:
    try:
        import truststore  # type: ignore[import-not-found]

        truststore.inject_into_ssl()
    except Exception:
        pass


def ensure_cached_file(
    *,
    cache_dir: Path,
    relpath: str,
    url: str,
    expected_sha256: str | None = None,
    skip_downloads: bool = False,
) -> Path:
    """Return verified cached archive path, downloading into cache_dir if absent."""
    dest = (cache_dir / relpath).resolve()
    if not dest.is_relative_to(cache_dir.resolve()):
        raise ValueError(f"Cache path escapes cache directory: {relpath}")

    if dest.is_file():
        if expected_sha256:
            actual = sha256_file(dest)
            if actual.lower() == expected_sha256.lower():
                return dest
            if skip_downloads:
                raise RuntimeError(
                    f"Cached file SHA-256 mismatch for {dest}: expected {expected_sha256}, got {actual}"
                )
        else:
            return dest

    if skip_downloads:
        raise FileNotFoundError(f"Missing offline cache file (--skip-downloads): {dest}")

    dest.parent.mkdir(parents=True, exist_ok=True)
    _inject_tls_store()
    print(f"Downloading {relpath} from {url} ...", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "lbt-mcp-offline-bundler/1.0"})
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".part", delete=False) as out:
        tmp = Path(out.name)
    try:
        with urllib.request.urlopen(req, timeout=600) as resp, tmp.open("wb") as out:
            while chunk := resp.read(1024 * 1024):
                out.write(chunk)
                digest.update(chunk)
        actual_sha = digest.hexdigest()
        if expected_sha256 and actual_sha != expected_sha256.lower():
            raise RuntimeError(
                f"Downloaded {relpath} failed SHA-256 verification: expected {expected_sha256}, got {actual_sha}"
            )
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def safe_tar_dest(root: Path, rel_posix: str) -> Path:
    pure = PurePosixPath(rel_posix)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        raise ValueError(f"Unsafe tar member path: {rel_posix!r}")
    dest = (root / pure.as_posix()).resolve()
    root_res = root.resolve()
    if dest != root_res and not dest.is_relative_to(root_res):
        raise ValueError(f"Tar member escapes destination: {rel_posix!r}")
    return dest


def safe_zip_dest(root: Path, rel_posix: str) -> Path:
    return safe_tar_dest(root, rel_posix)


def build_launcher(staging_dir: Path) -> Path:
    cargo = shutil.which("cargo")
    launcher_dir = REPO_ROOT / "scripts" / "distribution" / "launcher"
    name = "lbt-mcp.exe" if os.name == "nt" else "lbt-mcp"
    if not (launcher_dir / "Cargo.toml").is_file():
        raise FileNotFoundError(f"Missing launcher Cargo project: {launcher_dir}")
    if not cargo:
        raise RuntimeError(f"`cargo` is required on PATH to build bin/{name}.")
    print(f"Building Rust launcher bin/{name}...", flush=True)
    target_dir = REPO_ROOT / "build" / "offline-launcher"
    subprocess.run([cargo, "build", "--locked", "--release", "--target-dir", target_dir], cwd=launcher_dir, check=True)
    built = target_dir / "release" / name
    if not built.is_file():
        raise FileNotFoundError(f"Launcher build succeeded without producing {built}")
    dest = staging_dir / "bin" / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, dest)
    return dest


def _prune_venv(venv_dir: Path) -> dict[str, Any]:
    sp_dir = venv_dir / ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages")
    removed_paths: list[str] = []
    removed_bytes = 0

    for entry in sorted(sp_dir.iterdir()):
        name_low = entry.name.lower()
        is_cuda_noise = (
            name_low.startswith("cupy")
            or name_low.startswith("fastrlock")
        )
        if not is_cuda_noise:
            continue
        if entry.is_dir():
            stats = dir_stats(entry)
            removed_bytes += stats["bytes"]
            shutil.rmtree(entry)
        elif entry.is_file():
            removed_bytes += entry.stat().st_size
            entry.unlink()
        removed_paths.append(entry.name)

    pdb_count = 0
    for pdb_file in sorted(venv_dir.rglob("*.pdb")):
        if pdb_file.is_file():
            removed_bytes += pdb_file.stat().st_size
            pdb_file.unlink()
            pdb_count += 1

    return {
        "pruned_packages": removed_paths,
        "pruned_pdb_files": pdb_count,
        "pruned_bytes": removed_bytes,
    }


def build_isolated_venv(
    *,
    portable_python: Path,
    staging_dir: Path,
    version: str,
    wheel_path: Path,
) -> tuple[Path, dict[str, Any]]:
    venv_dir = staging_dir / "app" / "releases" / version / "venv"
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("`uv` is required on PATH to prepare isolated release venv.")

    print(f"Creating relocatable venv at {venv_dir}...", flush=True)
    subprocess.run(
        [uv, "venv", "--python", str(portable_python), "--relocatable", str(venv_dir)],
        check=True,
    )
    venv_python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not venv_python.is_file():
        raise FileNotFoundError(f"Missing venv Python executable: {venv_python}")

    install_cmd = [
        uv,
        "pip",
        "install",
        "--link-mode",
        "copy",
        "--python",
        str(venv_python),
        "--prerelease",
        "allow",
    ]
    req_txt = REPO_ROOT / "requirements.txt"
    if req_txt.is_file():
        install_cmd.extend(["-r", str(req_txt)])
    # queenbee-local==1.0.3 imports distutils.dir_util.copy_tree (removed in Python 3.12 stdlib).
    install_cmd.extend(["setuptools", str(wheel_path)])

    print("Installing wheel + pinned dependencies into isolated venv...", flush=True)
    subprocess.run(install_cmd, cwd=str(REPO_ROOT), check=True)

    raw_stats = dir_stats(venv_dir)
    prune_info = _prune_venv(venv_dir)
    pruned_stats = dir_stats(venv_dir)

    # Verify honeybee_radiance_postprocess imports cleanly with zero stderr (no CuPy/CUDA warning).
    probe = subprocess.run(
        [
            str(venv_python),
            "-I",
            "-c",
            (
                "import honeybee_radiance_postprocess as p, "
                "queenbee_local, "
                "pyhygrothermfem_fairyfly._native as n, "
                "gmsh, shapely, openstudio, ladybug_tools_mcp; "
                "assert p.IS_CPU and not p.IS_GPU; "
                "print(openstudio.openStudioVersion())"
            ),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if probe.returncode != 0:
        raise RuntimeError(
            f"Isolated venv verification failed (rc={probe.returncode}):\n"
            f"stdout={probe.stdout}\nstderr={probe.stderr}"
        )
    if probe.stderr.strip():
        raise RuntimeError(
            f"Isolated venv import emitted unexpected stderr noise:\n{probe.stderr}"
        )

    # Verify console script .exe launchers are relocatable (must not embed staging path).
    staging_marker = str(staging_dir).lower().encode("utf-8")
    for script_exe in sorted((venv_dir / "Scripts").glob("*.exe")):
        if script_exe.name.lower() in {"python.exe", "pythonw.exe"}:
            continue
        raw = script_exe.read_bytes()
        shebang_idx = raw.rfind(b"#!")
        if shebang_idx < 0:
            continue
        shebang_line = raw[shebang_idx : raw.find(b"\n", shebang_idx) if b"\n" in raw[shebang_idx:] else len(raw)]
        if staging_marker in shebang_line.lower() or b":\\" in shebang_line:
            raise RuntimeError(
                f"Non-relocatable shebang in {script_exe.name}: {shebang_line!r}"
            )
    hb_cli = venv_python.parent / ("honeybee-energy.exe" if os.name == "nt" else "honeybee-energy")
    if not hb_cli.is_file():
        raise FileNotFoundError(f"Expected console entrypoint missing: {hb_cli}")
    hb_probe = subprocess.run([str(hb_cli), "--version"], capture_output=True, text=True, check=False)
    if hb_probe.returncode != 0:
        raise RuntimeError(f"{hb_cli.name} --version failed: {hb_probe.stderr}")

    if os.name != "nt":
        # uv relocates console scripts, but its interpreter symlink still points at the build host.
        relative_python = os.path.relpath(portable_python, venv_python.parent)
        venv_python.unlink()
        venv_python.symlink_to(relative_python)

    return venv_python, {
        "raw": raw_stats,
        "pruned": pruned_stats,
        "prune_details": prune_info,
        "openstudio_python_version": probe.stdout.strip(),
    }


def stage_lbt_measures(
    *,
    measures_archive: Path,
    gem_archive: Path,
    staging_dir: Path,
) -> dict[str, Any]:
    measures_dir = staging_dir / "runtimes" / "lbt_home" / "resources" / "measures"
    measures_dir.mkdir(parents=True, exist_ok=True)

    print("Staging LBT Measures + honeybee_openstudio_gem...", flush=True)
    with tarfile.open(measures_archive, "r:gz") as tf:
        for member in tf.getmembers():
            norm = member.name.replace("\\", "/").lstrip("./")
            marker = "/lib/"
            if marker not in norm:
                continue
            rel = norm.split(marker, 1)[1]
            if not rel:
                continue
            dest = safe_tar_dest(measures_dir, rel)
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                dest.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                assert src is not None
                with dest.open("wb") as out:
                    shutil.copyfileobj(src, out)

    gem_lib_dir = measures_dir / "honeybee_openstudio_gem" / "lib"
    gem_lib_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(gem_archive, "r:gz") as tf:
        for member in tf.getmembers():
            norm = member.name.replace("\\", "/").lstrip("./")
            marker = "/lib/"
            if marker not in norm:
                continue
            rel = norm.split(marker, 1)[1]
            if not rel:
                continue
            dest = safe_tar_dest(gem_lib_dir, rel)
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                dest.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                assert src is not None
                with dest.open("wb") as out:
                    shutil.copyfileobj(src, out)

    for expected in (
        measures_dir / "efficiency_standard",
        measures_dir / "inject_idf",
        measures_dir / "openstudio_results",
        measures_dir / "view_data",
        measures_dir / "honeybee_adapter.rb",
        gem_lib_dir / "honeybee.rb",
    ):
        if not expected.exists():
            raise FileNotFoundError(f"Expected staged LBT measure asset missing: {expected}")

    return dir_stats(measures_dir)


def stage_skills_and_metadata(
    *,
    staging_dir: Path,
    version: str,
    wheel_path: Path,
    manifest: dict[str, Any],
) -> None:
    targets_ver = manifest["target_versions"]
    skill_rel = f"app/releases/{version}/skills/ladybug-tools"
    rel_skill_dir = staging_dir / skill_rel
    cur_skill_dir = staging_dir / "app" / "current" / "skills" / "ladybug-tools"

    repo_skill = REPO_ROOT / ".agents" / "skills" / "ladybug-tools"
    if repo_skill.is_dir():
        shutil.copytree(
            repo_skill,
            rel_skill_dir,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("AGENTS.md", "__pycache__", "*.pyc"),
        )
        shutil.copytree(
            repo_skill,
            cur_skill_dir,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("AGENTS.md", "__pycache__", "*.pyc"),
        )
    else:
        with ZipFile(wheel_path, "r") as zf:
            prefix = "ladybug_tools_mcp/resources/skills/ladybug-tools/"
            skill_entries = [n for n in zf.namelist() if n.startswith(prefix) and not n.endswith("/")]
            for entry in skill_entries:
                sub = entry[len(prefix) :]
                data = zf.read(entry)
                for base in (rel_skill_dir, cur_skill_dir):
                    dest = safe_zip_dest(base, sub)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)

    venv_rel = f"app/releases/{version}/venv"
    current_json = {
        "schema_version": 1,
        "version": version,
        "release_dir": f"app/releases/{version}",
        "python": f"{venv_rel}/" + ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
        "python_home": f"runtimes/python/{targets_ver['python']}",
        "site_packages": f"{venv_rel}/" + ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages"),
        "skills_dir": skill_rel,
    }
    (staging_dir / "app" / "current.json").parent.mkdir(parents=True, exist_ok=True)
    (staging_dir / "app" / "current.json").write_text(
        json.dumps(current_json, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    default_runtime = {
        "schema_version": 1,
        "ladybug_tools_folder": "runtimes/lbt_home",
        "default_epw_folder": "",
        "default_simulation_folder": "",
        "default_standards_folder": "",
        "openstudio_path": f"runtimes/openstudio/{targets_ver['openstudio']}/bin",
        "energyplus_path": f"runtimes/openstudio/{targets_ver['openstudio']}/EnergyPlus",
        "radiance_path": f"runtimes/radiance/{targets_ver['radiance']}",
        "ironbug_path": f"runtimes/ironbug/{targets_ver['ironbug']}",
        "openstudio_csharp_path": f"runtimes/openstudio/{targets_ver['openstudio']}/CSharp/openstudio",
        "lbt_measures_path": "runtimes/lbt_home/resources/measures",
        "standards_data_folder": "",
        "standards_extension_folders": [],
        "defaults_file": "",
        "mapper_path": "",
        "urbanopt_gemfile_path": "",
        "urbanopt_cli_path": "",
        "urbanopt_env_path": "",
        "reopt_assumptions_path": "",
        "python_home": f"runtimes/python/{targets_ver['python']}",
    }
    (staging_dir / "config").mkdir(parents=True, exist_ok=True)
    (staging_dir / "config" / "runtime.json").write_text(
        json.dumps(default_runtime, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
