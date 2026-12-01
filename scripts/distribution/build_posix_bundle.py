#!/usr/bin/env python3
"""Build a per-user macOS arm64 or Linux x86_64 offline archive on its native host."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import platform
import shutil
import subprocess
import tarfile
import tempfile
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

from offline_bundle import (
    DEFAULT_CACHE_DIR,
    DEFAULT_MANIFEST,
    REPO_ROOT,
    build_isolated_venv,
    build_launcher,
    ensure_cached_file,
    read_project_version,
    sha256_file,
    stage_lbt_measures,
    stage_skills_and_metadata,
)

MANIFEST = Path(__file__).with_name("runtime_manifest.posix.json")


def host_platform() -> str:
    hosts = {("Darwin", "arm64"): "osx-arm64", ("Linux", "x86_64"): "linux-x64"}
    host = (platform.system(), platform.machine())
    if host not in hosts:
        raise SystemExit(f"Build on macOS arm64 or Linux x86_64 (running on {' '.join(host)}).")
    return hosts[host]


def stage_tar(archive: Path, target: Path, root: str = ".", keep: tuple[str, ...] = ()) -> None:
    """Keep POSIX modes and in-tree links, including EnergyPlus's versioned executable."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        with tarfile.open(archive, "r:gz") as tf:
            members = (m for m in tf if PurePosixPath(m.name).is_relative_to(root))
            if keep:
                roots = {f"{root}/{name}" for name in keep}
                prefixes = tuple(path + "/" for path in roots)
                members = (m for m in members if m.name in roots or m.name.startswith(prefixes))
            tf.extractall(tmp, members=members, filter="data")
        Path(tmp, root).rename(target)


def stage_ironbug(archive: Path, nuget: Path, rid: str, ironbug: Path, csharp: Path) -> None:
    ironbug.mkdir(parents=True)
    csharp.mkdir(parents=True)
    ext = "so" if rid == "linux-x64" else "dylib"
    libraries = ("openstudiolib", "openstudio_csharp", "openstudio_model_csharp", "openstudio_translators_csharp")
    members = ["lib/netstandard2.0/OpenStudio.dll"]
    members.extend(f"runtimes/{rid}/native/lib{lib}.{ext}" for lib in libraries)
    with ZipFile(nuget) as zf:
        for source in members:
            name = PurePosixPath(source).name
            (csharp / name).write_bytes(zf.read(source))
            (ironbug / name).symlink_to(os.path.relpath(csharp / name, ironbug))

    # The upstream console contains older OpenStudio bindings. Use the SDK-matched NuGet above.
    prefix = f"src/Ironbug.Console/bin/Release/net8/{rid}/"
    with ZipFile(archive) as zf:
        for name in (
            "Ironbug.Console",
            "Ironbug.Console.dll",
            "Ironbug.Console.deps.json",
            "Ironbug.Console.runtimeconfig.json",
            "Ironbug.Core.dll",
            "Ironbug.EPDoc.dll",
            "Ironbug.HVAC.dll",
            "Newtonsoft.Json.dll",
        ):
            (ironbug / name).write_bytes(zf.read(prefix + name))
    (ironbug / "Ironbug.Console").chmod(0o755)


def stage_radiance(archive: Path, rid: str, target: Path, work: Path, release_date: str) -> None:
    if rid == "linux-x64":
        with ZipFile(archive) as zf:
            (member,) = zf.namelist()
            tar_path = work / "radiance.tar.gz"
            with zf.open(member) as src, tar_path.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        root = PurePosixPath(member).name.removesuffix(".tar.gz") + "/usr/local/radiance"
        stage_tar(tar_path, target, root, ("bin", "lib"))
    else:
        # rad5R4's published macOS binaries are Intel-only. Build the pinned source for arm64.
        with tarfile.open(archive) as tf:
            source = work / "radiance-src"
            tf.extractall(source, filter="data")
        (source_dir,) = source.iterdir()
        build = source_dir / "build"
        # lbt-recipes uses the reported date to check compatibility. Upstream CMake
        # accepts a Version.c override and otherwise reports today's date and version 5.2.
        version_dir = source_dir / "src/rt"
        if (version_dir / "VERSION").read_text().strip() != f"RADIANCE {target.name}":
            raise ValueError("The Radiance source version differs from the runtime manifest")
        revision = source_dir.name.removeprefix("Radiance-")[:10]
        version_id = f"RADIANCE {target.name} {release_date} LBNL ({target.name}.{revision})"
        (version_dir / "Version.c").write_text(f'char VersionID[] = "{version_id}";\n', encoding="ascii")
        # Upstream builds the Tcl/Tk GUI even in headless mode and embeds the build path in trad.
        subprocess.run(
            ["patch", "-p1", "-i", str(Path(__file__).with_name("radiance-headless.patch").resolve())],
            cwd=source_dir,
            check=True,
        )
        subprocess.run(
            [
                "cmake",
                "-S",
                str(source_dir),
                "-B",
                str(build),
                "-DCMAKE_BUILD_TYPE=Release",
                "-DCMAKE_POLICY_VERSION_MINIMUM=3.5",
                "-DCMAKE_OSX_ARCHITECTURES=arm64",
                "-DBUILD_HEADLESS=ON",
                "-DCMAKE_IGNORE_PREFIX_PATH=/opt/homebrew;/usr/local",
                "-DCMAKE_DISABLE_FIND_PACKAGE_Git=ON",
            ],
            check=True,
        )
        subprocess.run(["cmake", "--build", str(build), "--parallel", "3"], check=True)
        subprocess.run(["cmake", "--install", str(build), "--prefix", str(target)], check=True)
        subprocess.run(["lipo", "-verify_arch", "arm64", str(target / "bin/rtrace")], check=True)
    reported = subprocess.check_output([target / "bin/rtrace", "-version"], text=True).strip()
    if not reported.startswith(f"RADIANCE {target.name} {release_date} "):
        raise ValueError(f"Unexpected Radiance release: {reported}")


def build(args: argparse.Namespace) -> Path:
    rid = host_platform()
    version = read_project_version()
    wheel = args.wheel.resolve(strict=True)
    if not wheel.name.startswith(f"lbt_mcp-{version}-cp312-cp312-"):
        raise ValueError(f"Expected the CPython 3.12 lbt-mcp {version} wheel, got {wheel.name}")
    common = json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))
    versions = common["target_versions"]
    entries = json.loads(MANIFEST.read_text(encoding="utf-8"))[rid]
    for name in ("lbt_measures", "honeybee_openstudio_gem"):
        entries[name] = common["runtimes"][name]
    archives = {
        name: ensure_cached_file(
            cache_dir=args.cache_dir,
            relpath=entry.get("filename") or unquote(Path(urlsplit(entry["url"]).path).name),
            url=entry["url"],
            expected_sha256=entry["sha256"],
            skip_downloads=args.skip_downloads,
        )
        for name, entry in entries.items()
    }
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    stem = f"lbt-mcp-{version}-{rid}"
    with tempfile.TemporaryDirectory(prefix="lbt-offline-") as tmp:
        work = Path(tmp)
        home = work / stem
        runtimes = home / "runtimes"
        py_home = runtimes / "python" / versions["python"]
        stage_tar(archives["python"], py_home, "python")
        py = py_home / "bin/python3"
        actual = subprocess.check_output(
            [py, "-I", "-c", "import platform;print(platform.python_version())"], text=True
        )
        if actual.strip() != versions["python"]:
            raise ValueError(f"Bundled CPython {actual.strip()} differs from {versions['python']}")
        launcher = build_launcher(home)
        venv_py, _ = build_isolated_venv(portable_python=py, staging_dir=home, version=version, wheel_path=wheel)
        sdk = runtimes / "openstudio" / versions["openstudio"]
        stage_tar(
            archives["openstudio"],
            sdk,
            entries["openstudio"]["root"],
            ("bin", "lib", "EnergyPlus", "LICENSE.md", "copyright.txt"),
        )
        stage_tar(archives["dotnet"], runtimes / "dotnet")
        stage_ironbug(
            archives["ironbug"],
            archives["openstudio_csharp"],
            rid,
            runtimes / "ironbug" / versions["ironbug"],
            sdk / "CSharp/openstudio",
        )
        stage_radiance(
            archives["radiance"],
            rid,
            runtimes / "radiance" / versions["radiance"],
            work,
            release_date=versions["radiance_date"],
        )
        stage_lbt_measures(
            measures_archive=archives["lbt_measures"], gem_archive=archives["honeybee_openstudio_gem"], staging_dir=home
        )
        stage_skills_and_metadata(staging_dir=home, version=version, wheel_path=wheel, manifest=common)
        shutil.copy2(REPO_ROOT / "LICENSE", home)
        shutil.copytree(REPO_ROOT / "licenses", home / "licenses")
        (home / "licenses/runtime_manifest.json").write_text(
            json.dumps(
                {"platform": rid, "wheel": wheel.name, "wheel_sha256": sha256_file(wheel), "runtimes": entries},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        site = venv_py.parent.parent / "lib/python3.12/site-packages"
        web = site / "ladybug_tools_mcp/resources/rune_viewer/web"
        web_source = args.web_dir or web
        for required in ("app.js", "app_bg.wasm", "index.html"):
            if not (web_source / required).is_file():
                raise FileNotFoundError(f"Missing Rune web asset {required}; supply --web-dir from build_rune_web.py")
        if args.web_dir:
            if web.exists():
                shutil.rmtree(web)
            shutil.copytree(args.web_dir, web)
        subprocess.run([launcher, "--version"], check=True)

        # Publish only a complete archive, even when replacing an earlier local build.
        archive = output / (stem + ".tar.gz")
        with tempfile.NamedTemporaryFile(dir=output, suffix=".tmp", delete=False) as handle:
            partial = Path(handle.name)
        try:
            with tarfile.open(partial, "w:gz", compresslevel=4) as tf:
                tf.add(home, arcname=stem)
            partial.chmod(0o644)
            partial.replace(archive)
        finally:
            partial.unlink(missing_ok=True)
        return archive


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, required=True, help="Native wheel from the distribution build")
    parser.add_argument("--web-dir", type=Path, help="Rune web build if the wheel omits it")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--output-dir", type=Path, default=REPO_ROOT / "dist/posix-offline")
    parser.add_argument("--skip-downloads", action="store_true", help="Use verified cached upstream runtime archives")
    print(build(parser.parse_args()), flush=True)


if __name__ == "__main__":
    main()
