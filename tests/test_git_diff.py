"""Real local repositories. No model, shell helper or owner workspace changes."""
import os
import subprocess

import pytest

from dream.gui import git_diff


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    git(root, 'init', '-q')
    git(root, 'config', 'user.name', 'Fixture')
    git(root, 'config', 'user.email', 'fixture@example.invalid')
    (root / 'a.txt').write_text('original\n')
    git(root, 'add', '.')
    git(root, 'commit', '-qm', 'fixture')
    return root


async def test_staged_unstaged_untracked_and_clean(repo):
    assert (await git_diff.snapshot(repo))['files'] == []
    (repo / 'a.txt').write_text('staged\n')
    git(repo, 'add', 'a.txt')
    (repo / 'a.txt').write_text('working\n')
    (repo / 'new.txt').write_text('not read\n')
    data = await git_diff.snapshot(repo)
    assert data['counts'] == {'staged': 1, 'unstaged': 1, 'untracked': 1}
    staged, working, new = data['files']
    assert '-original' in staged['patch'] and '+staged' in staged['patch']
    assert '-staged' in working['patch'] and '+working' in working['patch']
    assert new['patch'] == ''


async def test_no_filters_textconv_external_diff_or_fsmonitor(repo):
    marker = repo / 'executed'
    command = f'touch "{marker}"'
    (repo / '.gitattributes').write_text('*.txt filter=bad diff=bad\n')
    for key in ('filter.bad.clean', 'filter.bad.process', 'diff.bad.textconv', 'diff.external', 'core.fsmonitor'):
        git(repo, 'config', key, command)
    (repo / 'a.txt').write_text('changed\n')
    data = await git_diff.snapshot(repo)
    assert data['files'][0]['patch'].endswith('+changed\n')
    assert not marker.exists()


async def test_symlink_and_parent_link_never_read(repo, tmp_path):
    outside = tmp_path / 'secret'
    outside.write_text('secret-data-must-not-appear')
    (repo / 'a.txt').unlink()
    (repo / 'a.txt').symlink_to(outside)
    data = await git_diff.snapshot(repo)
    assert data['files'][0]['change'] == 'uninspected'
    assert 'secret-data' not in str(data)
    fd = os.open(repo, os.O_RDONLY | os.O_DIRECTORY)
    try:
        (repo / 'escape').symlink_to(tmp_path, target_is_directory=True)
        assert git_diff._regular(fd, 'escape/secret')[0] is None
        assert git_diff._regular(fd, '../secret')[0] is None
    finally:
        os.close(fd)


async def test_deleted_binary_large_unborn_and_notgit(repo, tmp_path):
    (repo / 'a.txt').unlink()
    assert (await git_diff.snapshot(repo))['files'][0]['change'] == 'deleted'
    (repo / 'a.txt').write_bytes(b'\0binary')
    assert 'Binary' in (await git_diff.snapshot(repo))['files'][0]['note']
    (repo / 'a.txt').write_bytes(b'x' * (git_diff.MAX_FILE + 1))
    assert (await git_diff.snapshot(repo))['files'][0]['change'] == 'uninspected'
    empty = tmp_path / 'empty'
    empty.mkdir()
    assert (await git_diff.snapshot(empty))['is_git'] is False
    git(empty, 'init', '-q')
    (empty / 'first').write_text('first\n')
    git(empty, 'add', '.')
    assert (await git_diff.snapshot(empty))['files'][0]['change'] == 'added'


async def test_weird_filename_is_literal_and_output_is_bounded(repo, monkeypatch):
    name = '-x\n<img src=x>.txt'
    (repo / name).write_text('hello\n')
    data = await git_diff.snapshot(repo)
    assert data['files'][0]['path'] == name
    monkeypatch.setattr(git_diff, 'MAX_OUTPUT', 40)
    (repo / 'a.txt').write_text('changed\n' * 20)
    data = await git_diff.snapshot(repo)
    assert sum(len(f['patch']) for f in data['files']) <= 40
    assert data['truncated']


async def test_environment_repo_redirection_is_ignored(repo, tmp_path, monkeypatch):
    monkeypatch.setenv('GIT_DIR', str(tmp_path / 'missing'))
    monkeypatch.setenv('GIT_CONFIG_COUNT', '1')
    monkeypatch.setenv('GIT_CONFIG_KEY_0', 'core.fsmonitor')
    monkeypatch.setenv('GIT_CONFIG_VALUE_0', 'false')
    assert (await git_diff.snapshot(repo))['is_git']


async def test_fifo_does_not_block_and_mode_change_is_visible(repo):
    (repo / 'a.txt').chmod(0o755)
    row = (await git_diff.snapshot(repo))['files'][0]
    assert row['note'] == 'File mode changed.'
    (repo / 'a.txt').unlink()
    os.mkfifo(repo / 'a.txt')
    row = (await git_diff.snapshot(repo))['files'][0]
    assert row['change'] == 'uninspected'
    assert 'Special file' in row['note']


async def test_unicode_response_budget_and_tracked_scan_limit(repo, monkeypatch):
    monkeypatch.setattr(git_diff, 'MAX_OUTPUT', 80)
    (repo / 'a.txt').write_text('💫' * 100 + '\n')
    data = await git_diff.snapshot(repo)
    assert sum(len(f['patch'].encode()) for f in data['files']) <= 80
    assert data['truncated']
    monkeypatch.setattr(git_diff, 'MAX_FILES', 0)
    assert (await git_diff.snapshot(repo))['truncated']


async def test_corrupt_head_is_an_error_not_an_unborn_branch(repo):
    ref = git(repo, 'symbolic-ref', 'HEAD').decode().strip()
    (repo / '.git' / ref).write_text('invalid-ref\n')
    with pytest.raises(git_diff.GitReadError):
        await git_diff.snapshot(repo)
