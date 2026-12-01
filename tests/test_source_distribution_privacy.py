"""Exercise the source release boundary with real offline builds and hostile tar members."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tomllib
import zipfile

import pytest

# The archive root carries the package's version; read it so a version bump does not break these fixtures.
VERSION = tomllib.loads((Path(__file__).resolve().parents[1] / 'pyproject.toml').read_text())['project']['version']

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/audit_source_distribution.py'
PRIVATE = 'skills/thinking-out-loud/references/example.md'
GENERIC = 'packaging/skills/thinking-out-loud-example.md'
EXAMPLE = 'dream/resources/skills/thinking-out-loud/references/example.md'


def build_env():
    """Use installed or already cached build packages without installing anything."""
    cache = Path(os.environ.get('UV_CACHE_DIR', subprocess.check_output(
        ['uv', 'cache', 'dir'], text=True).strip()))
    sources = []
    for package in ('hatchling', 'packaging', 'pathspec', 'pluggy', 'trove_classifiers'):
        if importlib.util.find_spec(package) is None:
            choices = sorted((cache / 'archive-v0').glob(f'*/{package}/__init__.py'))
            assert choices, f'Offline source build requires an installed or cached {package}'
            sources.append(str(choices[-1].parents[1]))
    inherited = os.environ.get('PYTHONPATH')
    if inherited:
        sources.append(inherited)
    return {**os.environ, 'UV_OFFLINE': '1', 'PYTHONPATH': os.pathsep.join(sources)}


def build(source, destination, kind):
    destination.mkdir(parents=True)
    result = subprocess.run(
        ['uv', 'build', '--offline', '--no-build-isolation', '--python', sys.executable,
         f'--{kind}', '--out-dir', str(destination), str(source)],
        env=build_env(), capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return next(destination.glob('*.whl' if kind == 'wheel' else '*.tar.gz'))


@pytest.fixture(scope='module')
def archives(tmp_path_factory):
    directory = tmp_path_factory.mktemp('source-distribution-privacy')
    private_hash = hashlib.sha256((ROOT / PRIVATE).read_bytes()).digest()
    wheel = build(ROOT, directory / 'wheel', 'wheel')
    sdist = build(ROOT, directory / 'sdist', 'sdist')
    with tarfile.open(sdist) as archive:
        archive.extractall(directory / 'source', filter='data')
    source = next((directory / 'source').iterdir())
    rebuilt = build(source, directory / 'rebuilt', 'wheel')
    assert hashlib.sha256((ROOT / PRIVATE).read_bytes()).digest() == private_hash
    return wheel, sdist, rebuilt


def test_actual_source_archive_contains_only_reviewed_build_inputs(archives):
    config = tomllib.loads((ROOT / 'pyproject.toml').read_text())
    roots = config['tool']['hatch']['build']['targets']['wheel']['only-include']
    roots += ['pyproject.toml', 'uv.lock', '.gitignore', 'NOTICE', 'licenses', GENERIC, 'PKG-INFO']
    with tarfile.open(archives[1]) as archive:
        unexpected = [str(Path(member.name).relative_to(Path(member.name).parts[0]))
                      for member in archive if member.isfile()
                      and not any(str(Path(member.name).relative_to(Path(member.name).parts[0])) == path
                                  or str(Path(member.name).relative_to(Path(member.name).parts[0])).startswith(path + '/')
                                  for path in roots)]
    assert not unexpected, f'Source archive has {len(unexpected)} unreviewed inputs'
    result = subprocess.run([sys.executable, str(SCRIPT), str(archives[1])],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['source_audit'] == 'passed'


def test_source_rebuild_preserves_every_wheel_member(archives):
    def members(path):
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            assert len(names) == len(set(names))
            return {name: hashlib.sha256(archive.read(name)).digest() for name in names}
    assert members(archives[0]) == members(archives[2]), 'Direct and source-rebuilt wheel members differ'
    with zipfile.ZipFile(archives[2]) as archive:
        assert archive.read(EXAMPLE) == (ROOT / GENERIC).read_bytes()
        for required in ('dream/__main__.py', 'dream/bots/computer_image/Dockerfile',
                         'dream/gui/static/controls.js'):
            assert required in archive.namelist()
        notices = [name for name in archive.namelist() if '.dist-info/licenses/' in name]
        assert any(name.endswith('/NOTICE') for name in notices)
        assert any(name.endswith('/Rakazo-Apache-2.0.txt') for name in notices)
        assert any(name.endswith('/pi-ai-MIT.txt') for name in notices)


def auditor():
    spec = importlib.util.spec_from_file_location('source_audit', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture_members():
    config = tomllib.loads((ROOT / 'pyproject.toml').read_text())
    paths = ['pyproject.toml', 'uv.lock', '.gitignore', 'NOTICE', GENERIC, 'dream/__init__.py', 'dream/__main__.py']
    paths += [p.as_posix() for p in Path('licenses').glob('*.txt')]
    for selected in config['tool']['hatch']['build']['targets']['wheel']['only-include']:
        if selected.startswith('skills/'):
            paths.append(next((ROOT / selected).rglob('SKILL.md')).relative_to(ROOT).as_posix())
    paths += list(auditor().required_runtime_assets(ROOT))
    data = {p: (ROOT / p).read_bytes() for p in paths}
    data['PKG-INFO'] = f'Metadata-Version: 2.4\nName: dream\nVersion: {VERSION}\n'.encode()
    return data


def write_archive(path, members, extras=()):
    with tarfile.open(path, 'w:gz') as archive:
        for name, body in members.items():
            info = tarfile.TarInfo(f'dream-{VERSION}/' + name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
        for info, body in extras:
            archive.addfile(info, io.BytesIO(body))


def test_audit_accepts_required_source_inputs(tmp_path):
    archive = tmp_path / 'source.tar.gz'
    write_archive(archive, fixture_members())
    assert auditor().audit(archive, ROOT)['source_audit'] == 'passed'


@pytest.mark.parametrize('name', ['docs/project/updates/private.md', '.superpowers/capture.png',
                                  'dream/resources/.superpowers/canary.json',
                                  'tests/private.py', 'skills/unselected/SKILL.md',
                                  'dream/.env.local', 'dream/data/private.json', PRIVATE,
                                  'dream/private.pem', 'dream/private.key',
                                  '../escape', '/absolute', 'dream//double', 'dream/./dot',
                                  'dream/back\\slash', 'dream/control\nname'])
def test_audit_rejects_unreviewed_or_unsafe_paths(tmp_path, name):
    archive = tmp_path / 'source.tar.gz'
    members = fixture_members()
    members[name] = b'synthetic private canary'
    write_archive(archive, members)
    with pytest.raises(ValueError):
        auditor().audit(archive, ROOT)


@pytest.mark.parametrize('suffix', ['.crt', '.cer'])
def test_audit_allows_ordinary_certificate_assets(tmp_path, suffix):
    archive = tmp_path / 'source.tar.gz'
    members = fixture_members()
    members['dream/resources/synthetic-public' + suffix] = b'public fixture, no key material'
    write_archive(archive, members)
    assert auditor().audit(archive, ROOT)['source_audit'] == 'passed'


def test_explicit_build_rules_exclude_private_canaries_without_gitignore(archives, tmp_path):
    with tarfile.open(archives[1]) as archive:
        archive.extractall(tmp_path / 'source', filter='data')
    source = next((tmp_path / 'source').iterdir())
    # A standalone source build must not depend on the operator's Git rules.
    (source / '.gitignore').write_text('# No ignore rules in this disposable fixture.\n')
    canaries = [f'{base}/{name}'
                for base in ('dream/resources', 'skills/coding')
                for name in ('synthetic-private.pem', 'synthetic-private.key',
                             '.superpowers/canary.json')]
    for name in canaries:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('Synthetic build canary, no credentials.\n')
    wheel = build(source, tmp_path / 'canary-wheel', 'wheel')
    sdist = build(source, tmp_path / 'canary-sdist', 'sdist')
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        expected = {('dream/resources/' + name) if name.startswith('skills/') else name
                    for name in canaries}
        assert names.isdisjoint(expected), 'Private canary shipped in a direct wheel'
        assert 'dream/__main__.py' in names
        assert 'dream/resources/skills/coding/SKILL.md' in names
    with tarfile.open(sdist) as archive:
        names = {str(Path(member.name).relative_to(Path(member.name).parts[0]))
                 for member in archive if member.isfile()}
        assert names.isdisjoint(canaries), 'Private canary shipped in a source archive'
        assert 'dream/__main__.py' in names and '.gitignore' in names
        assert 'skills/coding/SKILL.md' in names


@pytest.mark.parametrize('kind', [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE])
def test_audit_rejects_nonregular_members(tmp_path, kind):
    archive = tmp_path / 'source.tar.gz'
    member = tarfile.TarInfo(f'dream-{VERSION}/dream/linked')
    member.type = kind
    member.linkname = 'dream/__init__.py'
    write_archive(archive, fixture_members(), [(member, b'')])
    with pytest.raises(ValueError):
        auditor().audit(archive, ROOT)


@pytest.mark.parametrize('missing', ['pyproject.toml', 'uv.lock', 'NOTICE', GENERIC, 'dream/__main__.py'])
def test_audit_requires_build_inputs(tmp_path, missing):
    archive = tmp_path / 'source.tar.gz'
    members = fixture_members()
    del members[missing]
    write_archive(archive, members)
    with pytest.raises(ValueError):
        auditor().audit(archive, ROOT)


def test_audit_rejects_duplicate_member(tmp_path):
    archive = tmp_path / 'source.tar.gz'
    member = tarfile.TarInfo(f'dream-{VERSION}/dream/__init__.py')
    write_archive(archive, fixture_members(), [(member, b'')])
    with pytest.raises(ValueError):
        auditor().audit(archive, ROOT)


@pytest.mark.parametrize('changed', ['pyproject.toml', 'uv.lock', '.gitignore', GENERIC,
                                   'NOTICE', 'licenses/pi-ai-MIT.txt'])
def test_audit_rejects_changed_reviewed_inputs(tmp_path, changed):
    archive = tmp_path / 'source.tar.gz'
    members = fixture_members()
    members[changed] += b'\nchanged\n'
    write_archive(archive, members)
    with pytest.raises(ValueError):
        auditor().audit(archive, ROOT)


def test_audit_rejects_renamed_private_original(tmp_path):
    archive = tmp_path / 'source.tar.gz'
    members = fixture_members()
    members['dream/renamed.md'] = (ROOT / PRIVATE).read_bytes()
    write_archive(archive, members)
    with pytest.raises(ValueError, match='Private original'):
        auditor().audit(archive, ROOT)


@pytest.mark.parametrize('reverse', [False, True])
def test_audit_rejects_file_directory_collisions(tmp_path, reverse):
    archive = tmp_path / 'source.tar.gz'
    members = fixture_members()
    additions = [('dream/collision', b'file'), ('dream/collision/child', b'child')]
    members.update(reversed(additions) if reverse else additions)
    write_archive(archive, members)
    with pytest.raises(ValueError, match='colliding'):
        auditor().audit(archive, ROOT)


def test_audit_rejects_member_byte_budget_before_reading(tmp_path):
    archive = tmp_path / 'source.tar.gz'
    module = auditor()
    with tarfile.open(archive, 'w:gz') as stream:
        member = tarfile.TarInfo(f'dream-{VERSION}/dream/huge')
        member.size = module.MAX_MEMBER_BYTES + 1
        stream.addfile(member)  # A malicious header, without allocating its claimed body.
    with pytest.raises(ValueError, match='budget'):
        module.audit(archive, ROOT)


@pytest.mark.parametrize('limit', ['MAX_FILES', 'MAX_TOTAL_BYTES'])
def test_audit_rejects_aggregate_budgets(tmp_path, monkeypatch, limit):
    archive = tmp_path / 'source.tar.gz'
    write_archive(archive, fixture_members())
    module = auditor()
    monkeypatch.setattr(module, limit, 1)
    with pytest.raises(ValueError, match='budget'):
        module.audit(archive, ROOT)


def repack_without(source, destination, missing):
    with tarfile.open(source) as original, tarfile.open(destination, 'w:gz') as output:
        for member in original:
            relative = str(Path(member.name).relative_to(Path(member.name).parts[0]))
            if relative != missing:
                output.addfile(member, original.extractfile(member) if member.isfile() else None)


@pytest.mark.parametrize('missing', ['dream/bots/computer_image/Dockerfile',
                                   'dream/bots/computer_image/gateway.py',
                                   'dream/bots/computer_image/page_browser.py',
                                   'dream/bots/computer_image/start.sh',
                                   'dream/bots/computer_image/RAKAZO-LICENSE',
                                   'dream/gui/static/controls.js',
                                   'skills/understand/references/schema.md',
                                   'skills/thinking-out-loud/SKILL.md'])
def test_actual_source_missing_runtime_asset_is_rejected(archives, tmp_path, missing):
    altered = tmp_path / 'incomplete.tar.gz'
    repack_without(archives[1], altered, missing)
    with pytest.raises(ValueError, match='runtime assets'):
        auditor().audit(altered, ROOT)


def test_dockerless_source_rebuild_cannot_pass_wheel_audit(archives, tmp_path):
    altered = tmp_path / 'incomplete.tar.gz'
    repack_without(archives[1], altered, 'dream/bots/computer_image/Dockerfile')
    with tarfile.open(altered) as archive:
        archive.extractall(tmp_path / 'source', filter='data')
    source = next((tmp_path / 'source').iterdir())
    wheel = build(source, tmp_path / 'rebuilt', 'wheel')
    with zipfile.ZipFile(wheel) as archive:
        assert 'dream/bots/computer_image/Dockerfile' not in archive.namelist()
    result = subprocess.run([sys.executable, str(ROOT / 'scripts/audit_distribution.py'),
                             str(wheel.parent)], capture_output=True, text=True, timeout=30)
    assert result.returncode != 0, 'Wheel auditor accepted a source rebuild missing the Dockerfile'
    assert 'missing runtime assets' in result.stderr.lower()
