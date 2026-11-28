"""Independent Bots CLM preference and turn-boundary updates; no live model or transport."""
import copy
import json

import pytest
import test_bots_host as host_tests

from dream.bots import paths, settings
from dream.core import settings as chat_settings
from dream.core.engine import Engine
from dream.tools.context import ToolContext, bind_context
from test_bots_host import FakeEngine, eventually

setup = host_tests.setup


def test_old_runner_settings_gain_default_off_without_rewrite():
    path = paths.runner_settings()
    path.parent.mkdir(parents=True, exist_ok=True)
    old = {'version': 1, 'style': 'rings', 'preferences': {'theme': 'light'}, 'engines': {}}
    path.write_text(json.dumps(old))
    before = path.read_bytes()
    result = settings.read()
    assert result['preferences']['context_self_edit'] is False
    assert result['preferences']['theme'] == 'light' and result['style'] == 'rings'
    assert path.read_bytes() == before


@pytest.mark.parametrize('value', [0, 1, None, 'true', 'false', [], {}])
def test_bot_clm_setting_strict_boolean_preserves_saved_file(value):
    settings.save({'preferences': {'context_self_edit': True, 'theme': 'light'}})
    path = paths.runner_settings()
    before = path.read_bytes()
    with pytest.raises(ValueError, match='context_self_edit'):
        settings.save({'preferences': {'context_self_edit': value}})
    assert path.read_bytes() == before


def test_bot_clm_preference_save_does_not_change_other_settings():
    before = settings.save({'style': 'rings', 'preferences': {'theme': 'light'}})
    after = settings.save({'preferences': {'context_self_edit': True}})
    expected = copy.deepcopy(before)
    expected['preferences']['context_self_edit'] = True
    assert after == expected
    assert settings.read()['preferences']['context_self_edit'] is True


class ContextEngine(FakeEngine):
    """Real Engine backend factory, with fake startup and controllable turn completion."""
    async def start(self):
        real = Engine(**self.kwargs)
        real.context_self_edit_override = self.context_self_edit_override
        real._built_tools = {'tools': []}
        real._system_prompt = lambda: 'Bot instructions stay authoritative.'
        real._bot_transport = lambda: None
        self.backend = await real._create_backend()
        self.backend.apply_context_policy()
        self.provider, self.session_id = real.provider, real.session_id
        await super().start()

    async def ask(self, prompt):
        self.backend.messages.append({'role': 'user', 'content': prompt})
        context = ToolContext(None, None, None, self.session_id,
                              workspace=self.kwargs['workspace'], bot=self.kwargs['bot'])
        with bind_context(context):
            self.backend._context_file_sync()
            async for event in super().ask(prompt):
                if event.kind == 'assistant_done':
                    self.backend.messages.append({'role': 'assistant', 'content': event.data})
                yield event


@pytest.fixture
def context_factory(setup, monkeypatch):
    from dream.local import settings as local_settings
    monkeypatch.setattr(local_settings, 'read_session_options', lambda _: {})
    monkeypatch.setattr(local_settings, 'read_session_capabilities', lambda _: {})
    monkeypatch.setattr(chat_settings, 'context_policy', lambda: {
        **chat_settings.CONTEXT_DEFAULTS, 'context_self_edit': True, 'context_trigger': 74})

    def factory(**kwargs):
        engine = ContextEngine(**kwargs)
        setup.fleet.append(engine)
        return engine

    setup.host._engine_factory = factory
    return setup


async def test_host_default_does_not_inherit_chat_clm(context_factory):
    env = context_factory
    bot = env.store.create('Scout', '', 'local')
    await env.host.send(bot.id, 'First task')
    await eventually(lambda: env.fleet and env.fleet[0].prompts)
    engine = env.fleet[0]
    assert engine.context_self_edit_override is False
    assert engine.backend.context_file_status(engine.session_id)['enabled'] is False
    assert not (bot.work() / '.dream' / 'context').exists()
    engine.finish()


async def test_host_updates_clm_between_turns_without_restart_or_history_loss(context_factory):
    env = context_factory
    settings.save({'preferences': {'context_self_edit': True}})
    bot = env.store.create('Scout', '', 'local')
    await env.host.send(bot.id, 'First task')
    await eventually(lambda: env.fleet and env.fleet[0].prompts)
    engine = env.fleet[0]
    backend = engine.backend
    assert backend.context_file_status(engine.session_id)['enabled'] is True
    assert 'Live context file' in backend.messages[0]['content']
    settings.save({'preferences': {'context_self_edit': False}})
    await env.host.send(bot.id, 'Second task')
    assert backend.context_file_status(engine.session_id)['enabled'] is True  # active turn unchanged
    engine.finish('First answer')
    await eventually(lambda: len(engine.prompts) == 2)
    assert len(env.fleet) == 1 and engine.backend is backend
    assert backend.context_file_status(engine.session_id)['enabled'] is False
    assert 'Live context file' not in backend.messages[0]['content']
    assert {'role': 'assistant', 'content': 'First answer'} in backend.messages
    assert backend._context_policy['context_trigger'] == 74 and backend._context_overflow == 'compact'
    settings.save({'preferences': {'context_self_edit': True}})
    await env.host.send(bot.id, 'Third task')
    assert backend.context_file_status(engine.session_id)['enabled'] is False
    engine.finish('Second answer')
    await eventually(lambda: len(engine.prompts) == 3)
    assert backend.context_file_status(engine.session_id)['enabled'] is True
    assert backend.context_file_owner == engine.session_id and len(env.fleet) == 1
    assert {'role': 'assistant', 'content': 'Second answer'} in backend.messages
    engine.finish()


async def test_local_dm_group_and_routine_use_bot_owned_session_files(context_factory):
    env = context_factory
    settings.save({'preferences': {'context_self_edit': True}})
    bot = env.store.create('Scout', '', 'local')
    second = env.store.create('Writer', '', 'local')
    await env.host.send(bot.id, 'Direct task')
    await eventually(lambda: env.fleet and env.fleet[0].prompts)
    direct = env.fleet[0]
    direct_path = direct.backend._context_file.path
    direct.finish()
    await eventually(lambda: not env.host.procs[bot.id].turn_active)
    group = env.host.create_group('Team', [bot.id, second.id])
    await env.host.send_group(group, 'Group task')
    await eventually(lambda: len(env.fleet) == 3 and all(e.prompts for e in env.fleet))
    active = [p.instance for p in env.host.procs.values()]
    for engine in active:
        assert engine.backend.context_file_owner == engine.session_id
        assert engine.kwargs['bot'].group_context['id'] == group
    assert len({str(e.backend._context_file.path) for e in [direct, *active]}) == 3
    assert direct_path.exists()
    for engine in active:
        engine.finish()
    await eventually(lambda: all(not p.turn_active for p in env.host.procs.values()))
    await env.host.send(bot.id, 'Routine task', origin='routine', routine_id='fixture-routine')
    await eventually(lambda: len(env.fleet) == 4 and env.fleet[-1].prompts)
    routine = env.fleet[-1]
    assert routine.backend.context_file_owner == routine.session_id
    assert routine.backend.context_file_status(routine.session_id)['enabled'] is True
    routine.finish()


async def test_hosted_bot_uses_its_independent_context_preference(context_factory):
    env = context_factory
    settings.save({'preferences': {'context_self_edit': True}})
    bot = env.store.create('Hosted', '', 'claude')
    await env.host.send(bot.id, 'Hosted task')
    await eventually(lambda: env.fleet and env.fleet[0].prompts)
    engine = env.fleet[0]
    status = engine.backend.context_file_status(engine.session_id)
    assert status['supported'] is True and status['enabled'] is True
    assert engine.backend.context_file_owner == engine.session_id
    mirror = engine.backend._context_file.path
    assert mirror.is_relative_to(bot.work()) and 'Hosted task' in mirror.read_text()
    engine.finish()
    await eventually(lambda: not env.host.procs[bot.id].turn_active)
    settings.save({'preferences': {'context_self_edit': False}})
    await env.host.send(bot.id, 'Next hosted task')
    await eventually(lambda: len(engine.prompts) == 2)
    assert engine.backend.context_file_status(engine.session_id)['enabled'] is False
    assert chat_settings.context_policy()['context_self_edit'] is True
    engine.finish()
    engine.finish()


async def test_damaged_bot_preferences_fail_closed_at_next_turn_and_report_problem(context_factory):
    env = context_factory
    settings.save({'preferences': {'context_self_edit': True}})
    bot = env.store.create('Scout', '', 'local')
    await env.host.send(bot.id, 'First task')
    await eventually(lambda: env.fleet and env.fleet[0].prompts)
    engine = env.fleet[0]
    backend = engine.backend
    path = paths.runner_settings()
    path.write_text('{damaged fixture')
    await env.host.send(bot.id, 'Second task')
    assert backend.context_file_status(engine.session_id)['enabled'] is True
    engine.finish('First answer')
    await eventually(lambda: len(engine.prompts) == 2)
    assert backend.context_file_status(engine.session_id)['enabled'] is False
    assert backend._context_policy['context_trigger'] == 74
    assert {'role': 'assistant', 'content': 'First answer'} in backend.messages
    assert env.host.snapshot()['settings_problems']
    assert path.read_text() == '{damaged fixture' and len(env.fleet) == 1
    engine.finish()
