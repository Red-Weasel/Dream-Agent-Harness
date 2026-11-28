"""Build real offline archives and check the private skill-example boundary."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
PRIVATE = Path('skills/thinking-out-loud/references/example.md')
GENERIC = Path('packaging/skills/thinking-out-loud-example.md')
INSTALLED = 'dream/resources/skills/thinking-out-loud/references/example.md'
SKILL = 'dream/resources/skills/thinking-out-loud/SKILL.md'
AUDIT = ROOT / 'scripts/audit_distribution.py'


def digest(data):
    return hashlib.sha256(data).digest()


def build(source, destination, kind):
    destination.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ['uv', 'build', '--offline', f'--{kind}', '--out-dir', str(destination), str(source)],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, 'UV_OFFLINE': '1'},
    )
    assert result.returncode == 0, result.stderr
    return next(destination.glob('*.whl' if kind == 'wheel' else '*.tar.gz'))


@pytest.fixture(scope='module')
def releases(tmp_path_factory):
    directory = tmp_path_factory.mktemp('distribution-privacy')
    before = digest((ROOT / PRIVATE).read_bytes()) if (ROOT / PRIVATE).exists() else None
    wheel = build(ROOT, directory / 'wheel', 'wheel')
    sdist = build(ROOT, directory / 'sdist', 'sdist')
    with tarfile.open(sdist) as archive:
        archive.extractall(directory / 'source', filter='data')
    source = next((directory / 'source').iterdir())
    rebuilt = build(source, directory / 'rebuilt', 'wheel')
    if before is not None:
        assert digest((ROOT / PRIVATE).read_bytes()) == before, 'Private source was modified'
    return wheel, sdist, rebuilt, before


def test_direct_and_rebuilt_wheels_replace_private_example(releases):
    wheel, _, rebuilt, private_digest = releases
    expected = (ROOT / GENERIC).read_bytes()
    assert b'fictional' in expected.lower()
    for artifact in (wheel, rebuilt):
        with zipfile.ZipFile(artifact) as archive:
            assert archive.namelist().count(INSTALLED) == 1
            assert archive.read(INSTALLED) == expected
            assert b'references/example.md' in archive.read(SKILL)
            assert PRIVATE.as_posix() not in archive.namelist()
            if private_digest is not None:
                assert all(digest(archive.read(info)) != private_digest
                           for info in archive.infolist() if not info.is_dir()), 'Private source in wheel'
        result = subprocess.run([sys.executable, str(AUDIT), str(artifact.parent)],
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr


def test_sdist_excludes_private_source_and_keeps_rebuild_input(releases):
    _, sdist, _, private_digest = releases
    expected = (ROOT / GENERIC).read_bytes()
    with tarfile.open(sdist) as archive:
        members = archive.getmembers()
        assert len({member.name for member in members}) == len(members)
        relative = {Path(member.name).relative_to(Path(member.name).parts[0]).as_posix(): member
                    for member in members}
        assert PRIVATE.as_posix() not in relative
        assert archive.extractfile(relative[GENERIC.as_posix()]).read() == expected
        assert 'pyproject.toml' in relative
        if private_digest is not None:
            assert all(digest(archive.extractfile(member).read()) != private_digest
                       for member in members if member.isfile()), 'Private source in sdist'


def test_audit_rejects_missing_or_changed_example(releases, tmp_path):
    wheel = releases[0]
    for replacement in (None, b'A different unreviewed example'):
        destination = tmp_path / ('missing' if replacement is None else 'changed')
        destination.mkdir()
        altered = destination / wheel.name
        with zipfile.ZipFile(wheel) as original, zipfile.ZipFile(altered, 'w') as archive:
            for info in original.infolist():
                if info.filename != INSTALLED:
                    archive.writestr(info, original.read(info))
                elif replacement is not None:
                    archive.writestr(info, replacement)
        result = subprocess.run([sys.executable, str(AUDIT), str(destination)],
                                capture_output=True, text=True, timeout=30)
        assert result.returncode != 0, 'Audit accepted an absent or unreviewed example'
        assert 'skill example' in result.stderr.lower()


def test_audit_rejects_private_example_copied_elsewhere(releases, tmp_path):
    if not (ROOT / PRIVATE).exists():
        pytest.skip('Private checkout example is intentionally absent from an sdist')
    wheel = releases[0]
    altered = tmp_path / wheel.name
    with zipfile.ZipFile(wheel) as original, zipfile.ZipFile(altered, 'w') as archive:
        for info in original.infolist():
            archive.writestr(info, original.read(info))
        archive.writestr('dream/resources/unreviewed-example.md', (ROOT / PRIVATE).read_bytes())
    result = subprocess.run([sys.executable, str(AUDIT), str(tmp_path)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode != 0, 'Audit accepted a renamed copy of the private example'
    assert 'private skill example' in result.stderr.lower()


@pytest.mark.parametrize('case', ['renamed', 'installed', 'both_missing', 'generic_only', 'no_pair'])
def test_missing_descriptor_cannot_bypass_example_audit(releases, tmp_path, case):
    if not (ROOT / PRIVATE).exists():
        pytest.skip('Private checkout example is intentionally absent from an sdist')
    wheel = releases[0]
    altered = tmp_path / wheel.name
    with zipfile.ZipFile(wheel) as original, zipfile.ZipFile(altered, 'w') as archive:
        for info in original.infolist():
            if info.filename == SKILL or (case in {'both_missing', 'no_pair'} and info.filename == INSTALLED):
                continue
            content = original.read(info)
            if case == 'installed' and info.filename == INSTALLED:
                content = (ROOT / PRIVATE).read_bytes()
            archive.writestr(info, content)
        if case in {'renamed', 'both_missing'}:
            archive.writestr('dream/resources/unreviewed-example.md', (ROOT / PRIVATE).read_bytes())
    result = subprocess.run([sys.executable, str(AUDIT), str(tmp_path)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode != 0, 'Missing descriptor bypassed the skill example audit'
    assert 'skill example' in result.stderr.lower()
