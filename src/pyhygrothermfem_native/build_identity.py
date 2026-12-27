"""Generate and finalize build provenance metadata for bundled pyHygroThermFEM-Fairyfly."""

from __future__ import annotations

import argparse
from hashlib import sha1, sha256
import json
from pathlib import Path
import subprocess
from typing import Any


_NON_INPUT_NAMES = frozenset({
    '.git', '.github', '.pytest_cache', 'build', 'dist', 'doc', 'docs',
    'patches', 'tests', '__pycache__',
})

# Codified sole permitted delta between pinned vendor/pyHygroThermFEM-Fairyfly
# and the bundled src/pyhygrothermfem_fairyfly copy: distribution version fallback
# so in-process runs under host package ``lbt-mcp`` do not fail with
# PackageNotFoundError when standalone ``pyHygroThermFEM-Fairyfly`` metadata is absent.
_BUNDLED_RUN_IMPORT_BLOCK = (
    'from importlib.metadata import PackageNotFoundError, version',
    'from io import BytesIO',
    '',
    '',
    'def _package_version():',
    '    """Return the distribution version for pyHygroThermFEM-Fairyfly or host package."""',
    "    for dist_name in ('pyHygroThermFEM-Fairyfly', 'lbt-mcp'):",
    '        try:',
    '            return version(dist_name)',
    '        except PackageNotFoundError:',
    '            continue',
    "    return '0.1.0+bundled'",
)
_VENDOR_RUN_IMPORT_PAIR = (
    'from importlib.metadata import version',
    'from io import BytesIO',
)
_VENDOR_RUN_VERSION_CALL = "        'pyhygrothermfem_fairyfly': version('pyHygroThermFEM-Fairyfly'),"
_BUNDLED_RUN_VERSION_CALL = "        'pyhygrothermfem_fairyfly': _package_version(),"
_EXPECTED_RUN_VERSION_CALL_COUNT = 2


def apply_bundled_run_py_patch(vendor_run_bytes: bytes) -> bytes:
    """Apply the codified host-package version-fallback patch to vendor run.py bytes."""
    newline = '\r\n' if b'\r\n' in vendor_run_bytes else '\n'
    text = vendor_run_bytes.decode('utf-8')
    vendor_header = newline.join(_VENDOR_RUN_IMPORT_PAIR)
    bundled_header = newline.join(_BUNDLED_RUN_IMPORT_BLOCK)
    if text.count(vendor_header) != 1:
        raise RuntimeError(
            'Unable to apply bundled run.py version-fallback patch: expected exact '
            'import header once in vendor/pyHygroThermFEM-Fairyfly/pyhygrothermfem_fairyfly/run.py.'
        )
    if text.count(_VENDOR_RUN_VERSION_CALL) != _EXPECTED_RUN_VERSION_CALL_COUNT:
        raise RuntimeError(
            'Unable to apply bundled run.py version-fallback patch: expected '
            f'{_EXPECTED_RUN_VERSION_CALL_COUNT} version() provenance sites in vendor run.py, '
            f'found {text.count(_VENDOR_RUN_VERSION_CALL)}.'
        )
    patched = text.replace(vendor_header, bundled_header, 1)
    patched = patched.replace(_VENDOR_RUN_VERSION_CALL, _BUNDLED_RUN_VERSION_CALL)
    return patched.encode('utf-8')


def expected_bundled_python_sources(repo_root: Path) -> dict[str, bytes]:
    """Derive canonical bundled Python file bytes from the pinned vendor submodule."""
    repo_root = Path(repo_root).resolve()
    vendor_pkg = repo_root / 'vendor' / 'pyHygroThermFEM-Fairyfly' / 'pyhygrothermfem_fairyfly'
    if not vendor_pkg.is_dir():
        raise RuntimeError(
            f'Missing vendored pyHygroThermFEM-Fairyfly Python package at {vendor_pkg}. '
            'Run `git submodule update --init --recursive`.'
        )
    expected: dict[str, bytes] = {}
    for path in sorted(vendor_pkg.rglob('*.py')):
        if not path.is_file():
            continue
        rel = path.relative_to(vendor_pkg).as_posix()
        raw = path.read_bytes()
        expected[rel] = apply_bundled_run_py_patch(raw) if rel == 'run.py' else raw
    if not {'run.py', '_build_source.py', '__init__.py'}.issubset(expected):
        raise RuntimeError(
            f'Incomplete vendored pyhygrothermfem_fairyfly Python sources in {vendor_pkg}'
        )
    return expected


def verify_vendor_sync(repo_root: Path, *, strict: bool = True) -> dict[str, Any]:
    """Verify src/pyhygrothermfem_fairyfly/*.py matches vendor + codified run.py patch."""
    repo_root = Path(repo_root).resolve()
    vendor_root = repo_root / 'vendor' / 'pyHygroThermFEM-Fairyfly'
    package_root = repo_root / 'src' / 'pyhygrothermfem_fairyfly'
    expected = expected_bundled_python_sources(repo_root)
    actual: dict[str, bytes] = {}
    if package_root.is_dir():
        for path in sorted(package_root.rglob('*.py')):
            if path.is_file():
                actual[path.relative_to(package_root).as_posix()] = path.read_bytes()

    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    drifted = sorted(
        rel for rel in set(expected) & set(actual)
        if actual[rel] != expected[rel]
    )
    in_sync = not (missing or extra or drifted)
    source_commit, kernel_commit = _resolve_commits(vendor_root)
    report: dict[str, Any] = {
        'in_sync': in_sync,
        'file_count': len(expected),
        'patched_files': ['run.py'],
        'missing': missing,
        'extra': extra,
        'drifted': drifted,
        'source_commit': source_commit,
        'kernel_commit': kernel_commit,
    }
    if strict and not in_sync:
        details: list[str] = []
        if missing:
            details.append(f'missing={missing}')
        if extra:
            details.append(f'extra={extra}')
        if drifted:
            details.append(f'drifted={drifted}')
        raise RuntimeError(
            'Bundled src/pyhygrothermfem_fairyfly Python sources drifted from pinned '
            f'vendor/pyHygroThermFEM-Fairyfly ({"; ".join(details)}). '
            'Run `python src/pyhygrothermfem_native/build_identity.py sync --root .` '
            'and rebuild _native if sources changed.'
        )
    return report


def sync_from_vendor(repo_root: Path, *, check_only: bool = False) -> dict[str, Any]:
    """Synchronize src/pyhygrothermfem_fairyfly/*.py from vendor + codified run.py patch."""
    repo_root = Path(repo_root).resolve()
    package_root = repo_root / 'src' / 'pyhygrothermfem_fairyfly'
    expected = expected_bundled_python_sources(repo_root)
    before = verify_vendor_sync(repo_root, strict=False)
    if check_only:
        return {**before, 'updated': [], 'removed': []}

    updated: list[str] = []
    removed: list[str] = []
    for rel, content in expected.items():
        dest = package_root / rel
        if not dest.is_file() or dest.read_bytes() != content:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            updated.append(rel)
    for rel in before['extra']:
        extra_path = package_root / rel
        if extra_path.is_file():
            extra_path.unlink()
            removed.append(rel)
    after = verify_vendor_sync(repo_root, strict=True)
    return {**after, 'updated': sorted(updated), 'removed': sorted(removed)}


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=True).encode('utf-8')


def _git_stdout(repo: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ['git', '-C', str(repo), *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
        )
        return proc.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _iter_source_files(root: Path):
    for path in sorted(root.rglob('*')):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in _NON_INPUT_NAMES for part in rel.parts):
            continue
        if path.suffix in ('.pyc', '.pyo', '.pyd', '.so'):
            continue
        yield rel.as_posix(), path


def _tree_sha1(root: Path) -> str:
    digest = sha1()
    for rel_posix, path in _iter_source_files(root):
        digest.update(rel_posix.encode('utf-8'))
        digest.update(b'\0')
        digest.update(sha256(path.read_bytes()).digest())
    value = digest.hexdigest()
    return value if value != '0' * 40 else '1' + '0' * 39


def _resolve_commits(vendor_root: Path) -> tuple[str, str]:
    source_commit = _git_stdout(vendor_root, 'rev-parse', '--verify', 'HEAD')
    if not source_commit or len(source_commit) != 40:
        source_commit = _tree_sha1(vendor_root)

    kernel_commit = None
    ls_tree = _git_stdout(vendor_root, 'ls-tree', 'HEAD', 'vendor/HygroThermFEM')
    if ls_tree:
        parts = ls_tree.split()
        if len(parts) >= 3 and len(parts[2]) == 40:
            kernel_commit = parts[2]
    if not kernel_commit:
        kernel_commit = _tree_sha1(vendor_root / 'vendor' / 'HygroThermFEM')
    return source_commit, kernel_commit


def python_source_manifest(package_root: Path) -> dict[str, str]:
    """Return sorted relative POSIX paths -> SHA-256 digests for package .py files."""
    manifest: dict[str, str] = {}
    for path in sorted(package_root.rglob('*.py')):
        if path.is_file():
            rel = path.relative_to(package_root).as_posix()
            manifest[rel] = sha256(path.read_bytes()).hexdigest()
    if not {'run.py', '_build_source.py', '__init__.py'}.issubset(manifest):
        raise RuntimeError(
            f'Incomplete pyhygrothermfem_fairyfly Python sources in {package_root}'
        )
    return manifest


def prepare_identity(repo_root: Path) -> dict[str, object]:
    """Build canonical build identity matching pyhygrothermfem_fairyfly._build_source."""
    repo_root = Path(repo_root).resolve()
    vendor_root = repo_root / 'vendor' / 'pyHygroThermFEM-Fairyfly'
    native_cmake_root = repo_root / 'src' / 'pyhygrothermfem_native'
    package_root = repo_root / 'src' / 'pyhygrothermfem_fairyfly'

    if not vendor_root.is_dir():
        raise RuntimeError(
            f'Missing vendored pyHygroThermFEM-Fairyfly submodule at {vendor_root}. '
            'Run `git submodule update --init --recursive`.'
        )

    verify_vendor_sync(repo_root, strict=True)
    python_sha256 = python_source_manifest(package_root)
    source_commit, kernel_commit = _resolve_commits(vendor_root)

    closure_inputs: list[tuple[str, str]] = []
    for rel_posix, path in _iter_source_files(vendor_root / 'bindings'):
        closure_inputs.append((f'bindings/{rel_posix}', sha256(path.read_bytes()).hexdigest()))
    for sub in ('HygroThermFEM', 'KeffCavity', 'LBNLCPPCommon', 'Windows-CalcEngine', 'eigen'):
        subdir = vendor_root / 'vendor' / sub
        if not subdir.is_dir():
            raise RuntimeError(
                f'Missing vendored C++ dependency {subdir}. '
                'Run `git submodule update --init --recursive`.'
            )
        for rel_posix, path in _iter_source_files(subdir):
            closure_inputs.append((f'vendor/{sub}/{rel_posix}', sha256(path.read_bytes()).hexdigest()))
    for name in ('CMakeLists.txt', 'build_identity.py'):
        p = native_cmake_root / name
        closure_inputs.append((f'native/{name}', sha256(p.read_bytes()).hexdigest()))
    for rel_posix, digest in sorted(python_sha256.items()):
        closure_inputs.append((f'python/{rel_posix}', digest))

    source_closure_sha256 = sha256(_canonical(sorted(closure_inputs))).hexdigest()
    return {
        'schema_version': 1,
        'source_commit': source_commit,
        'kernel_commit': kernel_commit,
        'source_closure_sha256': source_closure_sha256,
        'python_sha256': python_sha256,
    }


def configure_header(repo_root: Path, header_path: Path, identity_path: Path) -> None:
    """Write build_source.hxx and build-source-identity.json for CMake compilation."""
    identity = prepare_identity(repo_root)
    encoded = _canonical(identity)
    literal = json.dumps(encoded.decode('utf-8'), ensure_ascii=True)
    header_text = (
        '// Generated by build_identity.py; do not edit.\n'
        '#pragma once\n\n'
        'namespace pyhygrotherm\n'
        '{\n'
        f'inline constexpr char kBuildSourceIdentity[] =\n    {literal};\n'
        '}\n'
    )
    header_path.parent.mkdir(parents=True, exist_ok=True)
    header_path.write_text(header_text, encoding='utf-8')
    identity_path.parent.mkdir(parents=True, exist_ok=True)
    identity_path.write_bytes(encoded + b'\n')


def finalize_package(output_dir: Path, identity_path: Path, native_path: Path) -> dict[str, object]:
    """Write _build_source.json beside the compiled _native extension."""
    output_dir = Path(output_dir).resolve()
    native_path = Path(native_path).resolve()
    if (
        native_path.parent != output_dir
        or not native_path.is_file()
        or not native_path.name.startswith('_native')
        or native_path.suffix not in ('.pyd', '.so')
    ):
        raise RuntimeError(f'Missing or misplaced compiled native extension: {native_path}')
    identity = json.loads(Path(identity_path).read_text(encoding='utf-8'))
    metadata = {
        'schema_version': 1,
        'identity': identity,
        'native_sha256': sha256(native_path.read_bytes()).hexdigest(),
    }
    (output_dir / '_build_source.json').write_bytes(_canonical(metadata) + b'\n')
    return metadata


def main() -> None:
    """CLI entrypoint invoked by CMake during configure or for vendor sync checks."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    cfg = sub.add_parser('configure')
    cfg.add_argument('--root', type=Path, required=True)
    cfg.add_argument('--header', type=Path, required=True)
    cfg.add_argument('--identity-file', type=Path, required=True)

    ver = sub.add_parser('verify-sync')
    ver.add_argument('--root', type=Path, default=Path('.'))

    syn = sub.add_parser('sync')
    syn.add_argument('--root', type=Path, default=Path('.'))
    syn.add_argument('--check', action='store_true')

    args = parser.parse_args()
    if args.command == 'configure':
        configure_header(args.root, args.header, args.identity_file)
    elif args.command == 'verify-sync':
        report = verify_vendor_sync(args.root, strict=True)
        print(json.dumps(report, indent=2, sort_keys=True))
    elif args.command == 'sync':
        report = sync_from_vendor(args.root, check_only=bool(args.check))
        print(json.dumps(report, indent=2, sort_keys=True))
        if args.check and not report['in_sync']:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
