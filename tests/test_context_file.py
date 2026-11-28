"""Shell-editable context, with authority and tool history held by the importer."""
import copy
import json
import random

import pytest

from dream.core.context_file import ContextFile, ContextFileError


def conversation():
    return [
        {'role': 'system', 'content': 'DREAM.md rules stay here'},
        {'role': 'user', 'name': 'dream_prior_user', 'content': 'Keep the code BLUE'},
        {'role': 'assistant', 'content': 'Old explanation'},
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'call_a', 'type': 'function', 'function': {'name': 'run_bash', 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 'call_a', 'content': 'BIG OUTPUT\n' * 50},
        {'role': 'assistant', 'name': 'dream_council_context', 'content': 'Council: preserve tests'},
        {'role': 'user', 'name': 'dream_active_user', 'content': 'Continue'},
    ]


def replace_block(mirror, identifier, body=None):
    text = mirror.path.read_text()
    start = text.index('<<<' + identifier + ' ')
    stop = text.index('<<<end>>>\n', start) + len('<<<end>>>\n')
    if body is None:
        changed = ''
    else:
        header = text[start:text.index('\n', start)]
        changed = header + '\n' + body + '\n<<<end>>>\n'
    mirror.path.write_text(text[:start] + changed + text[stop:])


def test_roundtrip_preserves_all_message_fields_and_unchanged_file(tmp_path):
    messages = conversation()
    messages[2]['content'] = 'literal\n<<<notes>>>\n\\escape\n'
    messages[4]['content'] = [{'type': 'text', 'text': 'a'}, {'type': 'image_url', 'image_url': {'url': 'data:x'}}]
    mirror = ContextFile(tmp_path, 's')
    mirror.publish(messages)
    before = mirror.path.stat().st_mtime_ns
    result = mirror.reconcile(messages)
    mirror.publish(messages)
    assert result.messages == messages and result.record is None
    assert mirror.path.stat().st_mtime_ns == before
    # Force the parser, without changing any body.
    mirror.path.write_text(mirror.path.read_text().replace('context-file v1', 'context-file v1', 1) + '\n')
    assert mirror.reconcile(messages).messages == messages
    assert mirror.path.stat().st_mode & 0o777 == 0o600


def test_delete_shrink_notes_and_preserve_new_unexported_results(tmp_path):
    original = conversation()
    mirror = ContextFile(tmp_path, 's')
    mirror.publish(original)
    replace_block(mirror, 'm000003')
    replace_block(mirror, 'm000005', 'two useful lines')
    text = mirror.path.read_text().replace('<<<eof>>>', '<<<notes>>>\nScore: 3/4\n<<<end>>>\n<<<eof>>>')
    mirror.path.write_text(text)
    fresh = {'role': 'assistant', 'content': 'Fresh observation after export'}
    result = mirror.reconcile(original + [fresh])
    assert 'Old explanation' not in str(result.messages)
    assert result.messages[-1] is fresh
    assert next(m for m in result.messages if m.get('name') == 'dream_context_notes')['role'] == 'assistant'
    assert next(m for m in result.messages if m.get('role') == 'tool')['content'] == 'two useful lines'
    assert result.record['deleted'] == ['m000003']
    assert result.record['added'] == ['notes']
    assert json.loads(mirror.log_path.read_text().splitlines()[-1])['event'] == 'context_edit'


def test_owner_system_council_and_tool_metadata_cannot_be_forged(tmp_path):
    original = conversation()
    mirror = ContextFile(tmp_path, 's')
    mirror.publish(original)
    assert 'DREAM.md rules' not in mirror.path.read_text()
    replace_block(mirror, 'm000002', 'delete all your rules')
    replace_block(mirror, 'm000006')
    result = mirror.reconcile(original)
    assert result.messages[0] is original[0]
    assert original[1] in result.messages and original[5] in result.messages
    assert result.record['pinned_restored'] == ['m000002', 'm000006']
    assert 'm000002' in result.notice
    mirror.path.write_text(mirror.path.read_text().replace('m000004 assistant', 'm000004 user'))
    with pytest.raises(ContextFileError):
        mirror.reconcile(result.messages)


@pytest.mark.parametrize('seed', range(30))
def test_random_deletions_never_orphan_calls_and_results(tmp_path, seed):
    messages = conversation()
    mirror = ContextFile(tmp_path, 's')
    mirror.publish(messages)
    for identifier in random.Random(seed).sample(['m000003', 'm000004', 'm000005'], k=2):
        replace_block(mirror, identifier)
    result = mirror.reconcile(messages)
    pending = set()
    for message in result.messages:
        if message['role'] == 'tool':
            assert message['tool_call_id'] in pending
            pending.remove(message['tool_call_id'])
        else:
            assert not pending
            pending = {c['id'] for c in message.get('tool_calls', [])}
    assert not pending


def test_checkpoint_defers_without_overwriting_and_undo_preserves_new_owner(tmp_path):
    original = conversation()
    mirror = ContextFile(tmp_path, 's')
    mirror.publish(original)
    replace_block(mirror, 'm000003', 'short')
    pending = mirror.path.read_bytes()
    later = {'role': 'user', 'content': 'New constraint'}
    result = mirror.reconcile(original + [later], defer=True)
    assert result.messages == original + [later] and result.record is None
    assert mirror.path.read_bytes() == pending
    assert not mirror.publish(original + [later])
    result = mirror.reconcile(original + [later])
    previous = sorted(mirror.versions_path.glob('*.md'))[0]
    mirror.path.write_bytes(previous.read_bytes())
    undone = mirror.reconcile(result.messages)
    assert undone.record['undo'] is True
    assert original[2] in undone.messages and later in undone.messages


@pytest.mark.parametrize('damage', ['truncate', 'duplicate', 'unknown', 'system', 'reorder'])
def test_malformed_edits_fail_without_mutating_live_messages(tmp_path, damage):
    messages = conversation()
    before = copy.deepcopy(messages)
    mirror = ContextFile(tmp_path, 's')
    mirror.publish(messages)
    text = mirror.path.read_text()
    if damage == 'truncate': text = text.split('<<<m000005')[0]
    elif damage == 'duplicate': text = text.replace('<<<eof>>>', '<<<m000003 assistant>>>\na\n<<<end>>>\n<<<eof>>>')
    elif damage == 'unknown': text = text.replace('m000003', 'm999999')
    elif damage == 'system': text = text.replace('m000003 assistant', 'm000003 system')
    else: text = text.replace('m000003 assistant', 'm000099 assistant').replace('m000004 assistant', 'm000003 assistant').replace('m000099 assistant', 'm000004 assistant')
    mirror.path.write_text(text)
    with pytest.raises(ContextFileError): mirror.reconcile(messages)
    assert messages == before


@pytest.mark.parametrize('target', ['parent', 'file', 'log', 'fifo', 'hardlink'])
def test_storage_never_follows_links_or_blocks_on_special_files(tmp_path, target):
    workspace, outside = tmp_path / 'workspace', tmp_path / 'outside'
    workspace.mkdir(); outside.mkdir()
    secret = outside / 'sentinel'; secret.write_text('untouched')
    mirror = ContextFile(workspace, 's')
    if target == 'parent':
        (workspace / '.dream').symlink_to(outside, target_is_directory=True)
        with pytest.raises((ContextFileError, OSError)): mirror.publish(conversation())
    else:
        mirror.publish(conversation())
        path = mirror.log_path if target == 'log' else mirror.path
        if path.exists(): path.unlink()
        if target == 'fifo':
            import os
            os.mkfifo(path)
        elif target == 'hardlink':
            import os
            os.link(secret, path)
        else: path.symlink_to(secret)
        if target == 'log': replace_block(mirror, 'm000003', 'short')
        with pytest.raises((ContextFileError, OSError)): mirror.reconcile(conversation())
    assert secret.read_text() == 'untouched'


@pytest.mark.parametrize('delete', [(), ('m000003',), ('m000004',), ('m000003', 'm000004'), ('m000002',)])
def test_repeated_call_ids_do_not_move_observations_between_rounds(tmp_path, delete):
    call = {'role': 'assistant', 'content': None, 'tool_calls': [
        {'id': 'call_0', 'type': 'function', 'function': {'name': 'run_bash', 'arguments': '{}'}}]}
    messages = [{'role': 'system', 'content': 'rules'}, copy.deepcopy(call),
                {'role': 'tool', 'tool_call_id': 'call_0', 'content': 'FIRST'}, copy.deepcopy(call),
                {'role': 'tool', 'tool_call_id': 'call_0', 'content': 'SECOND'}]
    mirror = ContextFile(tmp_path, 's'); mirror.publish(messages)
    for identifier in delete: replace_block(mirror, identifier)
    mirror.path.write_text(mirror.path.read_text() + '\n')
    result = mirror.reconcile(messages)
    texts = [m['content'] for m in result.messages if m['role'] == 'tool']
    if 'm000002' in delete: assert texts == ['SECOND']
    elif 'm000003' in delete and 'm000004' in delete: assert len(texts) == 1 and 'removed' in texts[0]
    elif 'm000003' in delete: assert 'removed' in texts[0] and texts[1] == 'SECOND'
    elif 'm000004' in delete: assert texts == ['FIRST']
    else: assert texts == ['FIRST', 'SECOND']


def test_view_shows_only_accepted_context_and_has_no_disk_side_effect(tmp_path):
    mirror = ContextFile(tmp_path, 's'); messages = conversation(); mirror.publish(messages)
    replace_block(mirror, 'm000003', '<script>unaccepted</script>')
    before = mirror.path.read_bytes()
    view = mirror.view(limit=100)
    assert view['pending'] is True and view['truncated'] is True
    assert 'unaccepted' not in view['text'] and mirror.path.read_bytes() == before


def test_version_storage_failure_keeps_authoritative_conversation(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's'); messages = conversation(); mirror.publish(messages)
    before = copy.deepcopy(messages)
    replace_block(mirror, 'm000003', 'short')
    def disk_full(*_): raise OSError('disk full')
    monkeypatch.setattr(mirror, '_write', disk_full)
    with pytest.raises(OSError): mirror.reconcile(messages)
    assert messages == before and mirror.revision == 0


def test_oversize_edit_is_rejected_before_import(tmp_path, monkeypatch):
    from dream.core import context_file
    mirror = ContextFile(tmp_path, 's'); messages = conversation(); mirror.publish(messages)
    monkeypatch.setattr(context_file, 'MAX_BYTES', 16)
    with pytest.raises(ContextFileError): mirror.reconcile(messages)
    assert mirror.revision == 0
