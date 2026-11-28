"""Preferences change actual host authorization and durable transcript behavior."""
import json

import pytest

from dream.bots import settings
from dream.bots.events import Mapper
from dream.bots.host import BotHost
from dream.bots.policy import preference_requirement
from test_bots_host import setup, action, eventually


def test_stream_state_finishes_on_final_interrupt_error_and_narration():
    for ending, payload in [('assistant_done', 'Final'), ('turn_end', {}), ('error', 'Failed'),
                            ('tool_use', {'id': 't', 'name': 'read_file', 'input': {}})]:
        mapper = Mapper('Worker', lambda: False)
        mapper.feed('turn_start', {})
        row = mapper.feed('text_delta', 'Partial')[0]
        assert row.get('streaming') is True
        out = mapper.feed(ending, payload)
        assert not row.get('streaming'), ending
        assert row in out, ending
        assert row['text'] == ('Final' if ending == 'assistant_done' else 'Partial')


def test_failed_tool_marker_survives_hiding_normal_activity():
    mapper = Mapper('Worker', lambda: False)
    mapper.feed('turn_start', {})
    row = mapper.feed('tool_use', {'id': 't', 'name': 'app__run', 'input': {}})[0]
    assert row.get('failed') is False
    mapper.feed('tool_result', {'id': 't', 'is_error': True, 'content': 'Refused'})
    assert row.get('failed') is True


async def test_preferences_api_and_model_limits_reach_new_engine(setup):
    await action(setup, None, 'preferences', patch={'theme': 'light', 'stream_replies': False})
    assert setup.host.snapshot()['preferences']['theme'] == 'light'
    await action(setup, None, 'default-limits', engine='grok', context_window=32768, max_output_tokens=2048)
    bot = setup.store.create('Worker', '', 'grok')
    await setup.host.send(bot.id, 'Question')
    await eventually(lambda: setup.fleet and setup.fleet[0].started)
    assert setup.fleet[0]._bot_limits == {'context_window': 32768, 'max_output_tokens': 2048}
    persisted = settings.read()
    assert persisted['preferences']['stream_replies'] is False
    assert persisted['engines']['grok']['context_window'] == 32768


async def test_damaged_preferences_are_visible_and_cannot_be_overwritten(setup):
    from dream.bots.paths import runner_settings
    path = runner_settings()
    path.write_bytes(b'{"version": 999, "future_setting": "preserve"}')
    before = path.read_bytes()
    assert setup.host.snapshot()['settings_problems']
    with pytest.raises(ValueError, match='repair or restore'):
        await action(setup, None, 'preferences', patch={'theme': 'light'})
    assert path.read_bytes() == before


async def test_appearance_preserves_approvals_but_safety_change_revokes_them(setup):
    bot = setup.store.create('Worker', '', 'grok')
    proc = setup.host._proc(bot)
    proc.always.add('existing approval')
    await action(setup, None, 'preferences', patch={'theme': 'light'})
    assert proc.always == {'existing approval'}
    await action(setup, None, 'preferences', patch={'ask_before_purchases': False})
    assert not proc.always
    await action(setup, None, 'default-limits', engine='grok', context_window=32768, max_output_tokens=2048)
    assert not proc.reload  # a dormant engine will read fresh settings on start


async def test_restarted_host_exposes_interrupted_reply_without_replaying_it(setup):
    bot = setup.store.create('Worker', '', 'claude')
    row = setup.host._log_new(bot.id, {'t': 'msg', 'who': 'bot', 'text': 'Interrupted', 'streaming': True})
    fresh = BotHost(setup.store, setup.server, engines=setup.engines, apps=lambda: {})
    try:
        restored = next(r for r in fresh.messages(bot.id) if r['id'] == row['id'])
        assert restored['text'] == 'Interrupted' and not restored.get('streaming')
        assert not fresh.procs
    finally:
        await fresh.stop()


@pytest.mark.parametrize('name', ['gmail__send_email', 'outlook__sendMail', 'shop__complete_purchase', 'checkout'])
async def test_safety_confirmation_never_reuses_always_permission(setup, monkeypatch, name):
    bot = setup.store.create('Worker', '', 'claude')
    bot.permission = 'auto'
    setup.store.save_settings(bot)
    proc = setup.host._proc(bot)
    args = {'to': 'recipient@example.invalid'}
    proc.always.add(json.dumps([name, args], sort_keys=True))
    calls = []

    async def request(*a, **kw):
        calls.append((a, kw))
        return 'y'

    monkeypatch.setattr(setup.host, 'request_permission', request)
    assert await setup.host._authorize(bot.id, name, args)
    assert len(calls) == 1
    assert 'a' not in calls[0][1]['choices']


async def test_preferences_cannot_override_readonly_or_file_denial(setup, monkeypatch):
    bot = setup.store.create('Worker', '', 'claude')
    proc = setup.host._proc(bot)
    bot.permission = 'plan'
    setup.store.save_settings(bot)
    async def forbidden(*a, **kw):
        pytest.fail('Denied action must not become an approval')
    monkeypatch.setattr(setup.host, 'request_permission', forbidden)
    assert not await setup.host._authorize(bot.id, 'gmail__send_email', {})
    assert not await setup.host._authorize(bot.id, 'write_file', {'path': str(bot.home() / 'BOT.md')})


@pytest.mark.parametrize(('name', 'enabled'), [
    ('gmail__send_email', 'ask_before_external_email'),
    ('outlook__sendMail', 'ask_before_external_email'),
    ('gmail__messages_send', 'ask_before_external_email'),
    ('shop__complete_purchase', 'ask_before_purchases'),
    ('checkout', 'ask_before_purchases'),
    ('remote__unknown', 'flag_unexpected_actions'),
])
def test_each_safety_preference_adds_only_its_stated_restriction(name, enabled):
    preferences = dict.fromkeys(('ask_before_external_email', 'ask_before_purchases', 'flag_unexpected_actions'), False)
    assert preference_requirement(name, {}, preferences) is None
    preferences[enabled] = True
    assert preference_requirement(name, {}, preferences)
    assert preference_requirement('read_file', {}, preferences) is None


@pytest.mark.parametrize('name', [
    'computer_open', 'computer_close', 'computer_action', 'computer_browser',
    'computer_shell', 'computer_files', 'mcp__dream__computer_action',
])
def test_known_computer_confirmation_explains_control_without_unknown_label(name):
    reason = preference_requirement(name, {}, {'flag_unexpected_actions': True})
    assert reason and 'unclassified' not in reason.lower()
    assert 'confirm' in reason.lower()
    assert preference_requirement(name, {}, {'flag_unexpected_actions': False}) is None
    # A remote tool cannot inherit this explanation from a matching tail.
    assert 'Unclassified' in preference_requirement('remote__' + name, {}, {})


async def test_limits_changed_during_turn_apply_before_next_request(setup):
    bot = setup.store.create('Worker', '', 'grok')
    await setup.host.send(bot.id, 'First')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    first = setup.fleet[0]
    await action(setup, None, 'default-limits', engine='grok', context_window=32768, max_output_tokens=2048)
    await setup.host.send(bot.id, 'Second')
    assert not first.closed and first._bot_limits['context_window'] is None
    first.finish()
    await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[1].prompts)
    assert first.closed and setup.fleet[1]._bot_limits['max_output_tokens'] == 2048
    setup.fleet[1].finish()
