"""Audit Dream source archives against this checkout's reviewed build inputs.

This checks packaging boundaries and the known private example, not arbitrary
prose, images, secrets or repository history. No archive members are extracted.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path, PurePosixPath
import tarfile
import tomllib


GENERIC = 'packaging/skills/thinking-out-loud-example.md'
PRIVATE = 'skills/thinking-out-loud/references/example.md'
BUILD_INPUTS = {'pyproject.toml', 'uv.lock', '.gitignore', 'NOTICE', 'licenses', GENERIC}
MAX_FILES = 10_000
MAX_MEMBER_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024


def _load_wheel_audit():
    # Load shared policy/mapping without importing Dream or changing sys.path.
    spec = importlib.util.spec_from_file_location('dream_wheel_audit', Path(__file__).with_name('audit_distribution.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_WHEEL_AUDIT = _load_wheel_audit()
FORBIDDEN_PARTS = _WHEEL_AUDIT.FORBIDDEN_PARTS
FORBIDDEN_SUFFIXES = _WHEEL_AUDIT.FORBIDDEN_SUFFIXES


def required_runtime_assets(root):
    return _WHEEL_AUDIT.required_runtime_assets(root)


def audit(path: Path, root: Path) -> dict:
    config = tomllib.loads((root / 'pyproject.toml').read_text())
    targets = config['tool']['hatch']['build']['targets']
    allowed = set(targets['wheel']['only-include']) | BUILD_INPUTS
    if set(targets['sdist']['only-include']) != allowed:
        raise ValueError('Source selection differs from reviewed runtime/build inputs')
    prefix = f"{config['project']['name']}-{config['project']['version']}"
    licenses = {p.relative_to(root).as_posix() for pattern in config['project']['license-files']
                for p in root.glob(pattern) if p.is_file()}
    exact_inputs = (BUILD_INPUTS - {'licenses'}) | licenses
    expected = {p: hashlib.sha256((root / p).read_bytes()).digest() for p in exact_inputs}
    required = exact_inputs | {'dream/__init__.py', 'dream/__main__.py', 'PKG-INFO'}
    original = root / PRIVATE
    private_hash = hashlib.sha256(original.read_bytes()).digest() if original.is_file() else None
    seen, files, parents = set(), set(), set()
    total = 0
    with tarfile.open(path, 'r|gz') as archive:
        for member in archive:
            name = member.name
            if _WHEEL_AUDIT.private_raw_path(name):
                raise ValueError('Private raw capture or configuration path in source archive')
            item = PurePosixPath(name)
            if (not (member.isfile() or member.isdir()) or item.is_absolute()
                    or name not in {item.as_posix(), item.as_posix() + '/' if member.isdir() else ''}
                    or '..' in item.parts or '\\' in name or ':' in name
                    or any(ord(char) < 32 or ord(char) == 127 for char in name)
                    or not item.parts or item.parts[0] != prefix):
                raise ValueError('Unsafe source archive member path or type')
            relative = item.relative_to(prefix).as_posix()
            if relative == '.':
                if not member.isdir():
                    raise ValueError('Source archive root must be a directory')
            elif not any(relative == p or relative.startswith(p + '/')
                         or (member.isdir() and p.startswith(relative + '/'))
                         for p in allowed | {'PKG-INFO'}):
                raise ValueError('Unreviewed source archive path')
            if (relative == PRIVATE or any(p in FORBIDDEN_PARTS for p in item.parts[1:])
                    or item.suffix in FORBIDDEN_SUFFIXES or item.name.startswith('.env')):
                raise ValueError('Private/runtime path in source archive')
            canonical = item.as_posix()
            ancestors = {p.as_posix() for p in item.parents}
            if canonical in seen or ancestors & files or (member.isfile() and canonical in parents):
                raise ValueError('Duplicate or colliding source archive path')
            seen.add(canonical)
            parents.update(ancestors)
            if len(seen) > MAX_FILES or member.size < 0 or member.size > MAX_MEMBER_BYTES:
                raise ValueError('Source archive member budget exceeded')
            total += member.size
            if total > MAX_TOTAL_BYTES:
                raise ValueError('Source archive byte budget exceeded')
            if not member.isfile():
                continue
            files.add(canonical)
            stream = archive.extractfile(member)
            digest = hashlib.sha256()
            while chunk := stream.read(64 * 1024):
                digest.update(chunk)
            value = digest.digest()
            if private_hash is not None and value == private_hash:
                raise ValueError('Private original content in source archive')
            if relative in expected and value != expected[relative]:
                raise ValueError('Reviewed build input differs in source archive')
    relative_files = {str(PurePosixPath(p).relative_to(prefix)) for p in files}
    if required - relative_files:
        raise ValueError('Source archive is missing required build inputs')
    if set(required_runtime_assets(root)) - relative_files:
        raise ValueError('Source archive is missing required runtime assets')
    for selected in allowed:
        if not any(p == selected or p.startswith(selected + '/') for p in relative_files):
            raise ValueError('Source archive is missing a selected runtime input')
    with path.open('rb') as stream:
        archive_hash = hashlib.file_digest(stream, 'sha256').hexdigest()
    return {'archive': path.name, 'files': len(files), 'bytes': path.stat().st_size,
            'sha256': archive_hash, 'source_audit': 'passed'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.archive, Path(__file__).resolve().parents[1])))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
