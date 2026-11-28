"""A bot has one kind of computer (DREAM-731). Its saved choice is still read strictly, and fails closed."""
import json

import pytest

from dream.bots.computer_policy import ComputerPolicy, protected_tool_allowed

TOOLS = ['run_bash', 'read_file', 'computer_shell', 'computer_files', 'computer_action', 'computer_observe',
         'computer_browser', 'ask_user_input', 'message_bot', 'app__read', 'task', 'browse', 'unknown']


def save(tmp_path, bot, value):
    """Put a saved choice on disk as an earlier Dream (or a fault) left it."""
    folder = tmp_path / '.computer-modes'
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / (bot + '.json')
    path.write_text(value if isinstance(value, str) else json.dumps(value))
    return path


def test_a_missing_file_is_the_ordinary_computer_at_revision_zero(tmp_path):
    policy = ComputerPolicy(tmp_path)
    assert policy.read('alpha') == {'mode': 'normal', 'revision': 0}
    # Choosing what it already is writes nothing; the revision is still checked.
    assert policy.write('alpha', 'normal', expected_revision=0) == {'mode': 'normal', 'revision': 0}
    assert not (tmp_path / '.computer-modes' / 'alpha.json').exists()
    with pytest.raises(ValueError, match='changed'):
        policy.write('alpha', 'normal', expected_revision=1)
    assert ComputerPolicy(tmp_path).read('alpha') == {'mode': 'normal', 'revision': 0}


def test_saved_protected_reads_as_normal_with_its_revision_and_survives_reopen(tmp_path):
    path = save(tmp_path, 'alpha', {'mode': 'protected', 'revision': 4})
    assert ComputerPolicy(tmp_path).read('alpha') == {'mode': 'normal', 'revision': 4}
    assert ComputerPolicy(tmp_path).read('alpha') == {'mode': 'normal', 'revision': 4}
    assert json.loads(path.read_text()) == {'mode': 'protected', 'revision': 4}     # reading rewrites nothing
    policy = ComputerPolicy(tmp_path)
    with pytest.raises(ValueError, match='changed'):
        policy.write('alpha', 'normal', expected_revision=0)
    assert policy.write('alpha', 'normal', expected_revision=4) == {'mode': 'normal', 'revision': 4}
    save(tmp_path, 'beta', {'mode': 'normal', 'revision': 2})
    assert ComputerPolicy(tmp_path).read('beta') == {'mode': 'normal', 'revision': 2}


@pytest.mark.parametrize('mode', ['protected', 'Protected', 'sandbox', '', None, []])
def test_write_accepts_only_the_ordinary_computer(tmp_path, mode):
    policy = ComputerPolicy(tmp_path)
    with pytest.raises(ValueError, match='A bot has one kind of computer'):
        policy.write('alpha', mode, expected_revision=0)
    assert not (tmp_path / '.computer-modes').exists()
    for revision in ('0', None, 0.0, True):
        with pytest.raises(ValueError, match='A bot has one kind of computer'):
            policy.write('alpha', 'normal', expected_revision=revision)
    assert policy.read('alpha') == {'mode': 'normal', 'revision': 0}


@pytest.mark.parametrize('bot', ['../escape', '', 'alpha/other', None])
def test_invalid_identity_is_not_a_policy_path(tmp_path, bot):
    with pytest.raises(ValueError):
        ComputerPolicy(tmp_path).read(bot)


@pytest.mark.parametrize('value', [
    {'mode': 'anything', 'revision': 2}, {'mode': [], 'revision': 2}, {'mode': 'normal', 'revision': 0},
    {'mode': 'protected', 'revision': 0}, {'mode': 'normal', 'revision': '2'}, {'mode': 'normal', 'revision': True},
    {'mode': 'protected', 'revision': 2**53}, {'mode': 'normal'}, {'mode': 'normal', 'revision': 2, 'extra': 1},
    ['normal', 2], '{not json', ''])
def test_damaged_policy_fails_closed(tmp_path, value):
    policy = ComputerPolicy(tmp_path)
    path = save(tmp_path, 'alpha', value)
    before = path.read_text()
    with pytest.raises(ValueError, match='damaged'):
        policy.read('alpha')
    with pytest.raises(ValueError, match='damaged'):
        policy.write('alpha', 'normal', expected_revision=0)
    assert path.read_text() == before


def test_linked_policy_fails_closed(tmp_path):
    policy = ComputerPolicy(tmp_path)
    path = save(tmp_path, 'alpha', {'mode': 'normal', 'revision': 2})
    path.unlink()
    path.symlink_to(tmp_path / 'elsewhere')
    with pytest.raises((ValueError, OSError)):
        policy.read('alpha')
    (tmp_path / 'elsewhere').write_text(json.dumps({'mode': 'normal', 'revision': 2}))
    with pytest.raises((ValueError, OSError)):          # a readable target changes nothing: the link is refused
        policy.read('alpha')
    other = tmp_path / 'other'
    other.mkdir()
    (other / '.computer-modes').symlink_to(tmp_path / '.computer-modes')
    with pytest.raises(ValueError, match='symbolic link'):
        ComputerPolicy(other).read('beta')


def test_tools_follow_the_saved_choice_and_a_changed_or_damaged_one_fails_closed(tmp_path):
    from types import SimpleNamespace
    policy = ComputerPolicy(tmp_path)
    bot = SimpleNamespace(root=tmp_path, home=tmp_path / 'alpha')
    engine = SimpleNamespace(bot=bot, _bot_computer_policy=policy.read('alpha'))
    for name in TOOLS:
        assert protected_tool_allowed(engine, name), name
    # The saved choice changes under a running engine (revision 0 -> 1): its cached tools stop until it restarts.
    path = save(tmp_path, 'alpha', {'mode': 'protected', 'revision': 1})
    for name in TOOLS:
        assert not protected_tool_allowed(engine, name), name
    # An engine started on a bot saved as "protected" has every tool, not page controls only.
    engine._bot_computer_policy = policy.read('alpha')
    assert engine._bot_computer_policy == {'mode': 'normal', 'revision': 1}
    for name in TOOLS:
        assert protected_tool_allowed(engine, name), name
    path.write_text('{damaged')
    for name in TOOLS:
        assert not protected_tool_allowed(engine, name), name
