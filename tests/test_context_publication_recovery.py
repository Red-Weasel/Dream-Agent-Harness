"""Publication failures preserve authority and recover exact pending bytes."""
from copy import deepcopy
from pathlib import Path
import os
import stat

import pytest

from dream.core.context_file import ContextFile


def messages():
    return [{'role': 'system', 'content': 'Rules'},
            {'role': 'user', 'content': 'Owner request'},
            {'role': 'assistant', 'content': 'Original response'}]


def fail_fsync(monkeypatch, predicate, *, persistent=False, before=None):
    real = os.fsync
    calls = []

    def fsync(fd):
        if predicate(fd) and (persistent or not calls):
            calls.append(fd)
            if before:
                before()
            raise OSError('Injected storage failure')
        return real(fd)

    monkeypatch.setattr(os, 'fsync', fsync)
    return calls


def active_directory(mirror, fd):
    return (stat.S_ISDIR(os.fstat(fd).st_mode)
            and os.readlink(f'/proc/self/fd/{fd}') == str(mirror.path.parent))


def test_publish_post_rename_failure_retains_projection_and_retries(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    prior = mirror.path.read_bytes()
    replacement = deepcopy(original)
    replacement[-1]['content'] = 'Replacement'
    calls = fail_fsync(monkeypatch, lambda fd: active_directory(mirror, fd))
    with pytest.raises(OSError):
        mirror.publish(replacement)
    assert calls
    assert mirror.path.read_bytes() == prior
    assert mirror._canonical == prior
    assert mirror.reconcile(original).messages == original
    assert mirror.publish(replacement)


def test_log_failure_restores_pending_edit_and_rolls_back_record(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    accepted = mirror.path.read_bytes()
    pending = accepted.replace(b'Original response', b'Pending owner edit')
    mirror.path.write_bytes(pending)
    calls = fail_fsync(monkeypatch, lambda fd: os.readlink(f'/proc/self/fd/{fd}') == str(mirror.log_path))
    with pytest.raises(OSError):
        mirror.reconcile(original)
    assert calls
    assert mirror.path.read_bytes() == pending
    assert mirror._canonical == accepted and mirror.revision == 0 and not mirror.events
    assert not mirror.log_path.exists() or mirror.log_path.read_bytes() == b''
    result = mirror.reconcile(original)
    assert result.messages[-1]['content'] == 'Pending owner edit'
    assert result.record['revision'] == 1
    assert len(mirror.log_path.read_text().splitlines()) == 1


def authority(mirror):
    return deepcopy((mirror._canonical, mirror._records, mirror._headers,
                     mirror._history, mirror.revision, mirror.events))


def test_initial_publication_failure_restores_absence(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    fail_fsync(monkeypatch, lambda fd: active_directory(mirror, fd))
    before = authority(mirror)
    with pytest.raises(OSError):
        mirror.publish(messages())
    assert not mirror.path.exists() and authority(mirror) == before
    assert mirror.publish(messages())
    assert mirror.path.exists()


def test_failure_before_rename_never_replaces_projection(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    before = authority(mirror)
    real_replace = os.replace

    def replace(source, destination, **kwargs):
        if destination == mirror.path.name:
            raise OSError('Injected pre-rename failure')
        return real_replace(source, destination, **kwargs)

    monkeypatch.setattr(os, 'replace', replace)
    with pytest.raises(OSError):
        mirror.publish(deepcopy(original))
    assert authority(mirror) == before and mirror.path.read_bytes() == before[0]
    assert not list(mirror.path.parent.glob('.tmp-*'))


def test_rebase_failure_preserves_pending_accepted_and_retry(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    before = authority(mirror)
    pending = mirror.path.read_bytes().replace(b'Original response', b'Paused pending edit')
    mirror.path.write_bytes(pending)
    replacement = deepcopy(original[:2])
    fail_fsync(monkeypatch, lambda fd: active_directory(mirror, fd))
    with pytest.raises(OSError):
        mirror.rebase(replacement)
    assert authority(mirror) == before and mirror.path.read_bytes() == pending
    versions = [path.read_bytes() for path in mirror.versions_path.iterdir()]
    assert pending in versions and before[0] in versions
    assert mirror.rebase(replacement).messages == replacement
    assert not mirror._history
    assert mirror.reconcile(replacement).messages == replacement


def test_persistent_durability_failure_keeps_fence_until_storage_recovers(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    before = authority(mirror)
    replacement = deepcopy(original)
    replacement[-1]['content'] = 'Candidate cannot become authority'
    with monkeypatch.context() as patch:
        fail_fsync(patch, lambda fd: active_directory(mirror, fd), persistent=True)
        with pytest.raises(OSError, match='recovery is incomplete'):
            mirror.publish(replacement)
        assert mirror._publication is not None and authority(mirror) == before
        with pytest.raises(OSError, match='recovery is incomplete'):
            mirror.reconcile(original)
        assert authority(mirror) == before
    assert mirror.reconcile(original).messages == original
    assert mirror._publication is None and mirror.path.read_bytes() == before[0]
    assert mirror.publish(replacement)


def test_failed_rollback_does_not_parse_candidate_ids_on_retry(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    before = authority(mirror)
    replacement = deepcopy(original)
    replacement.append({'role': 'assistant', 'content': 'UNACCEPTED CANDIDATE'})
    write = mirror._write
    with monkeypatch.context() as patch:
        fail_fsync(patch, lambda fd: active_directory(mirror, fd))

        def fail_rollback(fd, name, data, **kwargs):
            if kwargs.get('expected') is not None and data == before[0]:
                raise OSError('Rollback unavailable')
            return write(fd, name, data, **kwargs)

        patch.setattr(mirror, '_write', fail_rollback)
        with pytest.raises(OSError, match='recovery is incomplete'):
            mirror.publish(replacement)
        assert b'UNACCEPTED CANDIDATE' in mirror.path.read_bytes()
        with pytest.raises(OSError, match='recovery is incomplete'):
            mirror.reconcile(original)
        assert authority(mirror) == before
    assert mirror.reconcile(original).messages == original
    assert mirror.path.read_bytes() == before[0]
    assert mirror._publication is None


@pytest.mark.parametrize('replace_inode', [False, True])
def test_external_edit_after_install_is_preserved_and_blocks_candidate_authority(tmp_path, monkeypatch, replace_inode):
    from dream.core.context_file import ContextFileError
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    before = authority(mirror)
    external = before[0].replace(b'Original response', b'External edit must survive')

    def edit():
        if replace_inode:
            alternate = mirror.path.with_name('external.md')
            alternate.write_bytes(external)
            alternate.replace(mirror.path)
        else:
            mirror.path.write_bytes(external)

    fail_fsync(monkeypatch, lambda fd: active_directory(mirror, fd), before=edit)
    with pytest.raises(ContextFileError, match='changed externally'):
        mirror.publish(deepcopy(original))
    assert mirror.path.read_bytes() == external and authority(mirror) == before
    with pytest.raises(ContextFileError, match='changed externally'):
        mirror.reconcile(original)
    assert mirror.path.read_bytes() == external
    # Explicitly restoring the saved pending checkpoint resolves the fence.
    mirror.path.write_bytes((mirror.versions_path / 'publication-pending.md').read_bytes())
    assert mirror.reconcile(original).messages == original
    assert mirror._publication is None


def test_external_replacement_with_identical_candidate_bytes_is_not_owned(tmp_path, monkeypatch):
    from dream.core.context_file import ContextFileError
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    original_inode = None

    def replace():
        nonlocal original_inode
        original_inode = mirror.path.stat().st_ino
        alternate = mirror.path.with_name('external.md')
        alternate.write_bytes(mirror.path.read_bytes())
        alternate.replace(mirror.path)

    fail_fsync(monkeypatch, lambda fd: active_directory(mirror, fd), before=replace)
    with pytest.raises(ContextFileError, match='changed externally'):
        mirror.publish(deepcopy(original))
    assert mirror.path.stat().st_ino != original_inode
    assert mirror._publication is not None


def test_external_edit_during_rollback_staging_is_not_overwritten(tmp_path, monkeypatch):
    from dream.core.context_file import ContextFileError
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    external = mirror.path.read_bytes().replace(b'Original response', b'Concurrent rollback edit')
    real_fsync = os.fsync
    failed = False
    edited = False

    def fsync(fd):
        nonlocal failed, edited
        if active_directory(mirror, fd) and not failed:
            failed = True
            raise OSError('Post-install failure')
        if failed and not edited and stat.S_ISREG(os.fstat(fd).st_mode):
            mirror.path.write_bytes(external)
            edited = True
        return real_fsync(fd)

    monkeypatch.setattr(os, 'fsync', fsync)
    with pytest.raises(ContextFileError, match='changed externally'):
        mirror.publish(deepcopy(original))
    assert edited and mirror.path.read_bytes() == external


def test_partial_log_append_is_removed_before_retry(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    pending = mirror.path.read_bytes().replace(b'Original response', b'Edit after partial log')
    mirror.path.write_bytes(pending)
    real_write = os.write
    failed = []

    def write(fd, data):
        if os.readlink(f'/proc/self/fd/{fd}') == str(mirror.log_path) and not failed:
            failed.append(True)
            real_write(fd, data[:len(data) // 2])
            raise OSError('Partial append')
        return real_write(fd, data)

    monkeypatch.setattr(os, 'write', write)
    with pytest.raises(OSError):
        mirror.reconcile(original)
    assert mirror.log_path.read_bytes() == b'' and mirror.path.read_bytes() == pending
    assert mirror.reconcile(original).record['revision'] == 1
    assert len(mirror.log_path.read_text().splitlines()) == 1


def test_external_log_suffix_is_not_truncated_and_requires_recovery(tmp_path, monkeypatch):
    from dream.core.context_file import ContextFileError
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    pending = mirror.path.read_bytes().replace(b'Original response', b'Owner edit')
    mirror.path.write_bytes(pending)

    def append_external():
        with mirror.log_path.open('ab') as stream:
            stream.write(b'EXTERNAL LOG RECORD\n')

    fail_fsync(monkeypatch, lambda fd: os.readlink(f'/proc/self/fd/{fd}') == str(mirror.log_path),
               before=append_external)
    with pytest.raises(ContextFileError, match='log changed externally'):
        mirror.reconcile(original)
    assert mirror.path.read_bytes() == pending
    assert mirror.log_path.read_bytes().endswith(b'EXTERNAL LOG RECORD\n')
    assert mirror.revision == 0 and not mirror.events and mirror._publication is not None
    with pytest.raises(ContextFileError, match='log changed externally'):
        mirror.reconcile(original)
    # Manual recovery retains the existing inode; no external log is auto-erased.
    mirror.log_path.write_bytes((mirror.versions_path / 'publication-log.jsonl').read_bytes())
    assert mirror.reconcile(original).record['revision'] == 1
    assert len(mirror.log_path.read_text().splitlines()) == 1


def test_reconcile_projection_failure_retains_exact_pending_and_pins(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    before = authority(mirror)
    pending = mirror.path.read_bytes().replace(b'Owner request', b'Invalid pin edit').replace(
        b'Original response', b'Pending assistant edit')
    mirror.path.write_bytes(pending)
    fail_fsync(monkeypatch, lambda fd: active_directory(mirror, fd))
    with pytest.raises(OSError):
        mirror.reconcile(original)
    assert mirror.path.read_bytes() == pending and authority(mirror) == before
    assert mirror.log_path.read_bytes() == b''
    result = mirror.reconcile(original)
    assert result.messages[1] == original[1]
    assert result.messages[-1]['content'] == 'Pending assistant edit'
    assert result.record['revision'] == 1


@pytest.mark.asyncio
async def test_rewind_apply_and_undo_retry_without_changing_live_authority(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from dream.core.backends.openai_compat import OpenAICompatBackend
    from dream.core.conversation_rewind import ConversationRewind, RewindError

    backend = OpenAICompatBackend.__new__(OpenAICompatBackend)
    backend.messages = messages()
    backend.model = 'fixture'
    backend._context_policy = {}
    backend._workers = {}
    backend._interrupts = SimpleNamespace(active=set())
    backend.context_file_owner = 's'
    mirror = backend._context_file = ContextFile(tmp_path, 's')
    mirror.publish(backend.messages)
    engine = SimpleNamespace(backend=backend, session_id='s', model='fixture',
                             workspace=tmp_path, provider=SimpleNamespace(key='fixture'))
    rewind = ConversationRewind(engine)
    plan = await rewind.preview(rewind.points()['points'][0]['id'],
                                summarize=AsyncMock(return_value='A safe local summary'))
    original = deepcopy(backend.messages)
    before = authority(mirror)
    with monkeypatch.context() as patch:
        fail_fsync(patch, lambda fd: active_directory(mirror, fd))
        with pytest.raises(RewindError, match='retained'):
            rewind.apply(plan['plan_id'])
    assert backend.messages == original and authority(mirror) == before
    assert rewind.apply(plan['plan_id'])['applied']
    applied = deepcopy(backend.messages)
    before_undo = authority(mirror)
    with monkeypatch.context() as patch:
        fail_fsync(patch, lambda fd: active_directory(mirror, fd))
        with pytest.raises(RewindError, match='retained'):
            rewind.undo()
    assert backend.messages == applied and authority(mirror) == before_undo
    assert rewind.undo()['undone'] and backend.messages == original
    assert mirror.reconcile(backend.messages).messages == original


def test_successive_publications_keep_recovery_checkpoint_count_bounded(tmp_path):
    mirror = ContextFile(tmp_path, 's')
    for index in range(12):
        current = messages()
        current[-1]['content'] = f'Response {index}'
        mirror.publish(current)
    assert len(list(mirror.versions_path.glob('publication-*'))) == 2
    assert mirror._publication is None


def test_checkpoint_durability_is_retried_even_when_bytes_already_match(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    before = authority(mirror)
    replacement = deepcopy(original)
    with monkeypatch.context() as patch:
        fail_fsync(patch, lambda fd: stat.S_ISDIR(os.fstat(fd).st_mode)
                   and os.readlink(f'/proc/self/fd/{fd}') == str(mirror.versions_path), persistent=True)
        for _ in range(3):
            with pytest.raises(OSError):
                mirror.publish(replacement)
            assert authority(mirror) == before and mirror.path.read_bytes() == before[0]
    assert mirror.publish(replacement)


def test_failed_log_rollback_remains_pending_in_view_and_never_claims_applied(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    pending = mirror.path.read_bytes().replace(b'Original response', b'Pending after log failure')
    mirror.path.write_bytes(pending)
    with monkeypatch.context() as patch:
        fail_fsync(patch, lambda fd: os.readlink(f'/proc/self/fd/{fd}') == str(mirror.log_path), persistent=True)
        with pytest.raises(OSError, match='recovery is incomplete'):
            mirror.reconcile(original)
        assert mirror.view()['pending'] and mirror.view()['history'] == []
        assert mirror.revision == 0 and mirror._publication is not None
        with pytest.raises(OSError, match='recovery is incomplete'):
            mirror.reconcile(original)
    assert mirror.reconcile(original).record['revision'] == 1
    assert len(mirror.log_path.read_text().splitlines()) == 1


def test_primary_publication_checks_external_edit_after_staging(tmp_path, monkeypatch):
    from dream.core.context_file import ContextFileError
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    before = authority(mirror)
    external = before[0].replace(b'Original response', b'External edit during primary staging')
    real_fsync = os.fsync
    edited = []

    def fsync(fd):
        path = Path(os.readlink(f'/proc/self/fd/{fd}'))
        if path.parent == mirror.path.parent and path.name.startswith('.tmp-') and not edited:
            mirror.path.write_bytes(external)
            edited.append(True)
        return real_fsync(fd)

    monkeypatch.setattr(os, 'fsync', fsync)
    with pytest.raises(ContextFileError, match='changed externally'):
        mirror.publish(deepcopy(original))
    assert edited and mirror.path.read_bytes() == external
    assert authority(mirror) == before



@pytest.mark.parametrize('failure', ['cleanup', 'keyboard', 'exit', 'keyboard_cleanup', 'exit_cleanup'])
def test_all_post_rename_exceptions_recover_owned_projection(tmp_path, monkeypatch, failure):
    import errno
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    before = authority(mirror)
    replacement = deepcopy(original)
    replacement[-1]['content'] = 'Interrupted candidate'
    raised = (OSError(errno.EIO, 'Temporary cleanup failed') if failure == 'cleanup'
              else KeyboardInterrupt('Owner interrupted') if failure.startswith('keyboard')
              else SystemExit(23))
    triggered = []
    real_unlink, real_fsync = os.unlink, os.fsync
    cleanup_failed = []

    def unlink(path, *, dir_fd=None):
        if (failure.endswith('cleanup') and str(path).startswith('.tmp-') and dir_fd is not None
                and active_directory(mirror, dir_fd) and mirror.path.read_bytes() != before[0]
                and not cleanup_failed):
            cleanup_failed.append(True)
            if failure == 'cleanup':
                triggered.append(True)
                raise raised
            raise OSError(errno.EIO, 'Cleanup failed during cancellation')
        return real_unlink(path, dir_fd=dir_fd)

    def fsync(fd):
        if failure != 'cleanup' and active_directory(mirror, fd) and not triggered:
            triggered.append(True)
            raise raised
        return real_fsync(fd)

    monkeypatch.setattr(os, 'unlink', unlink)
    monkeypatch.setattr(os, 'fsync', fsync)
    with pytest.raises(type(raised)) as caught:
        mirror.publish(replacement)
    assert caught.value is raised and triggered
    assert authority(mirror) == before
    assert mirror.path.read_bytes() == before[0]
    assert mirror._publication is None
    assert mirror.reconcile(original).messages == original
    assert mirror.publish(replacement)


@pytest.mark.parametrize('raised', [KeyboardInterrupt('Owner interrupted'), SystemExit(29)])
def test_cancellation_kind_survives_failed_rollback_and_retry(tmp_path, monkeypatch, raised):
    mirror = ContextFile(tmp_path, 's')
    original = messages()
    mirror.publish(original)
    before = authority(mirror)
    replacement = deepcopy(original)
    real_fsync, real_write = os.fsync, mirror._write
    triggered = []

    def fsync(fd):
        if active_directory(mirror, fd) and not triggered:
            triggered.append(True)
            raise raised
        return real_fsync(fd)

    def write(fd, name, data, **kwargs):
        if name == mirror.path.name and data == before[0] and kwargs.get('expected'):
            raise OSError('Rollback unavailable')
        return real_write(fd, name, data, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', fsync)
        patch.setattr(mirror, '_write', write)
        with pytest.raises(type(raised)) as caught:
            mirror.publish(replacement)
        assert caught.value is raised and triggered
        assert authority(mirror) == before
        assert mirror._publication is not None
    assert mirror.reconcile(original).messages == original
    assert mirror.path.read_bytes() == before[0]
    assert mirror._publication is None
    assert mirror.publish(replacement)
