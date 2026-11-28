"""Owner-reviewed source mapping cannot escape the workspace or overwrite drift."""
import hashlib

import pytest

from dream import config
from dream.gui.design_board import BoardError, DesignBoardStore


def invoke(store, action, **payload):
    from dream.gui.design_board_source import source_action
    return source_action(store, action, {'expected_revision': store.state()['board']['revision'],
                                        'node_id': 'agent-1-title', **payload})


@pytest.fixture
def linked(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    store = DesignBoardStore(workspace)
    store.create('lucid', 0)
    source = workspace / 'card.js'
    source.write_text('export const title = "Builder";\n')
    return store, source


def bind(store, **extra):
    return invoke(store, 'source_bind', binding={
        'path': 'card.js', 'component': 'AgentCard', 'property': 'text',
        'match': '"Builder"', 'format': 'js-string', **extra})


def title(store, value):
    state = store.state()['board']
    return store.patch([{'op': 'set_text', 'id': 'agent-1-title', 'text': value}], state['revision'])


def test_mapping_proposal_is_read_only_and_exact_current_design(linked):
    store, source = linked
    state = bind(store)
    assert state['board']['artboards'][0]['children'][0]['children'][1]['source_binding']['path'] == 'card.js'
    title(store, 'Working "now" </script>')
    before = source.read_bytes()
    result = invoke(store, 'source_proposal')['source_proposal']
    assert result['source_sha256'] == hashlib.sha256(before).hexdigest()
    assert result['changed'] is True and 'Working' in result['diff']
    assert result['path'] == 'card.js' and result['component'] == 'AgentCard'
    assert '\\u003c/script\\u003e' in result['after_value']
    assert source.read_bytes() == before


def test_explicit_source_apply_and_restore_are_backed_up_and_leave_board_undo_alone(linked):
    store, source = linked
    bind(store)
    title(store, 'Working')
    before = source.read_bytes()
    board_before = store.path.read_bytes()
    proposal = invoke(store, 'source_proposal')['source_proposal']
    applied = invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=True)['source_result']
    assert applied['applied'] is True and source.read_text() == 'export const title = "Working";\n'
    assert applied['backup_sha256'] == hashlib.sha256(before).hexdigest()
    assert store.path.read_bytes() == board_before
    restored = invoke(store, 'source_restore', backup_sha256=applied['backup_sha256'],
                      source_sha256=applied['source_sha256'], confirmed=True)['source_result']
    assert restored['applied'] is True and source.read_bytes() == before


def test_context_binding_can_follow_repeated_reviewed_updates_without_rebinding(linked):
    store, source = linked
    bind(store)
    for text in ['Working', 'Waiting', 'Done']:
        title(store, text)
        result = invoke(store, 'source_proposal')['source_proposal']
        invoke(store, 'source_apply', source_sha256=result['source_sha256'], confirmed=True)
        assert f'"{text}"' in source.read_text()


@pytest.mark.parametrize('value', [False, None, 0, 1, 'true'])
def test_source_apply_requires_strict_explicit_confirmation(linked, value):
    store, source = linked
    bind(store)
    title(store, 'Working')
    original = source.read_bytes()
    proposal = invoke(store, 'source_proposal')['source_proposal']
    with pytest.raises(BoardError):
        invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=value)
    assert source.read_bytes() == original


def test_source_and_board_revision_drift_refuse_without_overwriting(linked):
    store, source = linked
    bind(store)
    title(store, 'Working')
    proposal = invoke(store, 'source_proposal')['source_proposal']
    revision = store.state()['board']['revision']
    source.write_text('// An external editor changed this file.\n' + source.read_text())
    external = source.read_bytes()
    with pytest.raises(BoardError):
        invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=True)
    assert source.read_bytes() == external
    title(store, 'Newer board text')
    with pytest.raises(BoardError):
        invoke(store, 'source_proposal', expected_revision=revision)


@pytest.mark.parametrize('path', ['../outside.js', '/tmp/outside.js', '.git/config', '.env',
                                   'folder/../../outside.js', 'card.py', 'folder\\card.js'])
def test_binding_refuses_unsafe_or_unsupported_source_paths(linked, path):
    store, source = linked
    before = store.path.read_bytes()
    with pytest.raises(BoardError):
        bind(store, path=path)
    assert store.path.read_bytes() == before
    assert source.read_text() == 'export const title = "Builder";\n'


def test_source_symlink_and_hardlink_are_refused(linked):
    store, source = linked
    outside = source.parent.parent / 'outside.js'
    outside.write_text('export const title = "Builder";\n')
    source.unlink()
    source.symlink_to(outside)
    with pytest.raises(BoardError):
        bind(store)
    source.unlink()
    source.hardlink_to(outside)
    with pytest.raises(BoardError):
        bind(store)
    assert outside.read_text() == 'export const title = "Builder";\n'


def test_ambiguous_anchor_and_locked_design_are_refused(linked):
    store, source = linked
    source.write_text('export const a="Builder", b="Builder";\n')
    with pytest.raises(BoardError, match='unique'):
        bind(store)
    source.write_text('export const title = "Builder";\n')
    board = store.state()['board']
    board['artboards'][0]['children'][0]['locked'] = True
    store.save(board, board['revision'])
    with pytest.raises(BoardError, match='locked'):
        bind(store)


def test_css_and_html_formats_escape_values_and_preserve_unrelated_source(linked):
    store, source = linked
    css = source.with_name('card.css')
    css.write_text('.card { color: #eeeeF4; padding: 12px; }\n')
    bind(store, path='card.css', property='color', match='#eeeeF4', format='css-value')
    current = store.state()['board']
    store.patch([{'op': 'set_style', 'id': 'agent-1-title', 'style': {'color': '#ff88aa'}}], current['revision'])
    proposal = invoke(store, 'source_proposal')['source_proposal']
    invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=True)
    assert css.read_text() == '.card { color: #ff88aa; padding: 12px; }\n'
    html = source.with_name('card.html')
    html.write_text('<h1>Builder</h1><p>Unchanged</p>')
    bind(store, path='card.html', match='Builder', format='html-text')
    title(store, '<img src=x onerror=example>')
    proposal = invoke(store, 'source_proposal')['source_proposal']
    invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=True)
    assert html.read_text() == '<h1>&lt;img src=x onerror=example&gt;</h1><p>Unchanged</p>'


def test_unsupported_source_code_cannot_be_patched_as_raw_text(linked):
    store, source = linked
    with pytest.raises(BoardError):
        bind(store, match='Builder', format='raw')
    assert source.read_text() == 'export const title = "Builder";\n'


def test_old_path_only_binding_remains_a_hint_not_implicit_source_access(linked):
    store, source = linked
    invoke(store, 'source_bind', binding={'path': 'card.js', 'component': 'AgentCard'})
    with pytest.raises(BoardError, match='mapping'):
        invoke(store, 'source_proposal')
    assert source.read_text() == 'export const title = "Builder";\n'


@pytest.mark.parametrize('source_text', [
    'const title = `"Builder"`;\n',
    'const title = /"Builder"/;\n',
    '// "Builder"\nexport const title = "Other";\n',
    '/* "Builder" */\nexport const title = "Other";\n',
    '<Card title="Builder" />',
    'const title = \'quoted "Builder" inside\';',
])
def test_source_string_mapping_refuses_non_string_literal_contexts(linked, source_text):
    store, source = linked
    source.write_text(source_text)
    title(store, '${globalThis.example()} " ; example() //')
    with pytest.raises(BoardError, match='literal|context|markup|template|comment|expression'):
        bind(store)
    assert source.read_text() == source_text


@pytest.mark.parametrize('source_text', [
    '<script>const label="<b>Builder</b>";</script>',
    '<script/>const label="<b>Builder</b>";</script>',
    '<div><script/>const label="</div><b>Builder</b>";</script>',
    '<style/>.label::after {content:"<b>Builder</b>"}</style>',
    '<svg:script>const label="<b>Builder</b>";</svg:script>',
    '<style>.label::after {content:"<b>Builder</b>"}</style>',
    '<div title=">Builder<">Unchanged</div>',
    '<!-- <b>Builder</b> -->',
])
def test_html_mapping_refuses_attributes_comments_and_raw_script_style_contexts(linked, source_text):
    store, source = linked
    html_source = source.with_name('card.html')
    html_source.write_text(source_text)
    title(store, '";globalThis.example();//')
    with pytest.raises(BoardError, match='text|context|script|style'):
        bind(store, path='card.html', match='Builder', format='html-text')
    assert html_source.read_text() == source_text


def test_source_mapping_preserves_crlf_and_encodes_quoted_values(linked):
    store, source = linked
    source.write_bytes(b'// Windows line endings\r\nexport const title = "Builder";\r\n')
    bind(store)
    value = "Backslash \\ apostrophe ' quote \" Unicode \u2028 next"
    title(store, value)
    proposal = invoke(store, 'source_proposal')['source_proposal']
    invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=True)
    assert source.read_bytes().startswith(b'// Windows line endings\r\n')
    assert source.read_bytes().endswith(b';\r\n')
    import json
    assert json.loads(proposal['after_value']) == value


@pytest.mark.parametrize('value', [{}, [], 1, None])
def test_malformed_source_mapping_types_are_controlled_errors(linked, value):
    store, source = linked
    original = source.read_bytes()
    with pytest.raises(BoardError):
        bind(store, property=value)
    assert source.read_bytes() == original


def test_source_backup_quota_refuses_before_source_replacement(linked, monkeypatch):
    from dream.gui import design_board_source as module
    store, source = linked
    bind(store)
    original = source.read_bytes()
    title(store, 'Working')
    proposal = invoke(store, 'source_proposal')['source_proposal']
    monkeypatch.setattr(module, 'MAX_BACKUPS', 0)
    with pytest.raises(BoardError, match='128-file limit'):
        invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=True)
    assert source.read_bytes() == original
    assert list(module._backup_directory(store).iterdir()) == []


def test_source_recovery_requires_private_untampered_copies(linked):
    from dream.gui import design_board_source as module
    store, source = linked
    bind(store)
    original = source.read_bytes()
    title(store, 'Working')
    proposal = invoke(store, 'source_proposal')['source_proposal']
    result = invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=True)['source_result']
    directory = module._backup_directory(store)
    backup = directory / module._backup_name('card.js', result['backup_sha256'])
    assert backup.stat().st_mode & 0o777 == 0o600
    directory.chmod(0o755)
    with pytest.raises(BoardError, match='private'):
        invoke(store, 'source_restore', backup_sha256=result['backup_sha256'],
               source_sha256=result['source_sha256'], confirmed=True)
    directory.chmod(0o700)
    backup.write_bytes(original + b'// Tampered backup\n')
    with pytest.raises(BoardError, match='digest'):
        invoke(store, 'source_restore', backup_sha256=result['backup_sha256'],
               source_sha256=result['source_sha256'], confirmed=True)
    assert source.read_text() == 'export const title = "Working";\n'


def test_external_edit_during_backup_is_preserved(linked, monkeypatch):
    from dream.gui import design_board_source as module
    store, source = linked
    bind(store)
    title(store, 'Working')
    proposal = invoke(store, 'source_proposal')['source_proposal']
    backup = module._backup
    external = b'// Another editor saved while Dream prepared its backup.\n'
    def race(*args):
        result = backup(*args)
        source.write_bytes(external)
        return result
    monkeypatch.setattr(module, '_backup', race)
    with pytest.raises(BoardError, match='changed while preparing'):
        invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=True)
    assert source.read_bytes() == external
    assert list(source.parent.glob('.dream-source-*.tmp')) == []


def test_saved_source_backups_are_discoverable_and_reviewable_after_reopening(linked):
    store, source = linked
    bind(store)
    original = source.read_bytes()
    assert invoke(store, 'source_history')['source_history']['backups'] == []
    title(store, 'Working')
    proposal = invoke(store, 'source_proposal')['source_proposal']
    result = invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=True)['source_result']
    reopened = DesignBoardStore(store.workspace, root=store.root)
    before = store.path.read_bytes()
    history = invoke(reopened, 'source_history')['source_history']
    assert history['path'] == 'card.js' and history['source_sha256'] == result['source_sha256']
    assert history['backups'] == [{'backup_sha256': hashlib.sha256(original).hexdigest(),
                                  'created_at': history['backups'][0]['created_at'], 'size': len(original)}]
    reviewed = invoke(reopened, 'source_restore_proposal', backup_sha256=history['backups'][0]['backup_sha256'])['source_proposal']
    assert reviewed['changed'] and '-export const title = "Working"' in reviewed['diff']
    assert '+export const title = "Builder"' in reviewed['diff']
    assert store.path.read_bytes() == before
    assert source.read_bytes() != original
    invoke(reopened, 'source_restore', backup_sha256=reviewed['backup_sha256'],
           source_sha256=reviewed['source_sha256'], confirmed=True)
    assert source.read_bytes() == original


def test_backup_discovery_does_not_cross_mapped_paths(linked):
    store, source = linked
    bind(store)
    title(store, 'Working')
    proposal = invoke(store, 'source_proposal')['source_proposal']
    applied = invoke(store, 'source_apply', source_sha256=proposal['source_sha256'], confirmed=True)['source_result']
    other = source.with_name('other.js')
    other.write_text('export const title = "Builder";\n')
    bind(store, path='other.js')
    assert invoke(store, 'source_history')['source_history']['backups'] == []
    with pytest.raises(BoardError):
        invoke(store, 'source_restore_proposal', backup_sha256=applied['backup_sha256'])
    assert other.read_text() == 'export const title = "Builder";\n'
