"""Copilot readiness and model settings use account discovery, without credentials or HTTP."""
from copy import deepcopy

import pytest

from dream.bots import engines, settings
from dream.bots.store import BotStore
from test_bots_host import setup, eventually


CARD = {'id': 'fixture-copilot', 'label': 'Account model', 'efforts': ['low', 'high'],
        'context_window': 16384, 'max_output': 2048, 'images': False, 'endpoint': '/responses'}


class Catalog:
    def __init__(self):
        self.rows = []
        self.problem = 'Copilot models have not been loaded.'
        self.fetches = 0
        self.available = True

    async def refresh(self, credentials, **kwargs):
        self.fetches += 1
        self.rows = [deepcopy(CARD)] if self.available else []
        self.problem = '' if self.available else 'Copilot models could not be loaded. Try Refresh.'
        return self.choices()

    def choices(self):
        return deepcopy(self.rows)

    def card(self, model, credential=None):
        if model != CARD['id'] or not self.rows:
            raise ValueError('This model is unavailable. Refresh Copilot models.')
        return deepcopy(CARD)

    def clear(self, reason='Copilot is signed out.'):
        self.rows = []
        self.problem = reason


def test_copilot_bot_registration_preserves_permission_boundary(tmp_path):
    from dream.core.providers import get_provider
    from dream.core.signin import resolve_provider
    assert resolve_provider('GitHub Copilot') == 'copilot'
    assert get_provider('copilot').api_key() == ''
    bot = BotStore(tmp_path / 'bots').create('Copilot worker', '', 'copilot')
    assert bot.engine == 'copilot' and bot.permission == 'accept-edits'
    assert engines.PROVIDER['copilot'] == 'copilot'
    assert [p[0] for p in engines.PERMISSIONS['copilot']] == ['accept-edits', 'auto', 'plan']


async def test_signed_copilot_requires_eligible_catalog_and_clears_on_signout():
    catalog, state = Catalog(), {'signed': True, 'account': 'Signed in'}
    probe = engines.Engines(sign_in=lambda _: dict(state), serving=lambda: False,
        loaded=lambda: False, served=lambda: None, copilot_catalog=catalog,
        copilot_credentials=lambda: object())
    assert probe.ready('copilot')[0] is False
    await probe.refresh(max_age=0, include_copilot=True)
    assert probe.ready('copilot') == (True, '')
    assert probe.models(settings.DEFAULT['engines'])['copilot']['choices'] == [
        [CARD['id'], CARD['label'], CARD['efforts']]]
    catalog.available = False
    previous_fetches = catalog.fetches
    await probe.refresh_copilot()
    assert catalog.fetches == previous_fetches + 1
    row = probe.models(settings.DEFAULT['engines'])['copilot']
    assert row['signed'] is True and row['choices'] == []
    assert 'could not' in row['catalog_problem']
    assert probe.ready('copilot')[0] is False
    state['signed'] = False
    await probe.refresh(max_age=0)
    assert not catalog.rows and not probe.ready('copilot')[0]


async def test_local_probe_never_fetches_copilot_models():
    catalog = Catalog()
    probe = engines.Engines(sign_in=lambda _: {'signed': True, 'account': 'Signed in'},
        serving=lambda: True, loaded=lambda: True, served=lambda: 'fixture-local',
        copilot_catalog=catalog, copilot_credentials=lambda: object())
    await probe.refresh(max_age=0)
    assert probe.ready('local') == (True, '')
    assert catalog.fetches == 0
    assert probe.models(settings.DEFAULT['engines'])['local']['model'] == 'fixture-local'


def test_dynamic_limits_do_not_damage_saved_preferences_when_catalog_unavailable(monkeypatch):
    from dream.core import copilot_catalog
    catalog = Catalog()
    monkeypatch.setattr(copilot_catalog, 'catalog', catalog)
    # No catalog yet: retain safely shaped saved settings, but do not invent
    # eligible choices or discard unrelated preferences during a passive read.
    settings.save({'preferences': {'accent': 'black'}})
    path = settings.paths.runner_settings()
    import json
    raw = json.loads(path.read_text())
    raw['engines']['copilot'] = {'model': CARD['id'], 'effort': 'high',
        'context_window': 8192, 'max_output_tokens': 1024}
    path.write_text(json.dumps(raw))
    assert settings.read()['preferences']['accent'] == 'black'
    assert settings.read()['engines']['copilot']['model'] == CARD['id']
    assert 'problems' not in settings.read()
    catalog.rows = [deepcopy(CARD)]
    caps = settings.limit_capabilities('copilot', CARD['id'])
    assert caps['context_max'] == CARD['context_window']
    assert caps['output_max'] == CARD['max_output']
    before = path.read_bytes()
    with pytest.raises(ValueError):
        settings.save({'engines': {'copilot': {'max_output_tokens': 4096}}})
    assert path.read_bytes() == before
    catalog.rows[0]['efforts'] = ['low']
    assert settings.read()['engines']['copilot']['effort'] == 'high'
    settings.save({'preferences': {'theme': 'light'}})
    assert settings.read()['engines']['copilot']['effort'] == 'high'


def test_copilot_unknown_effort_is_never_sent_as_provider_default(monkeypatch):
    from dream.core import copilot_catalog
    catalog = Catalog()
    catalog.rows = [deepcopy(CARD)]
    monkeypatch.setattr(copilot_catalog, 'catalog', catalog)
    settings.save({'engines': {'copilot': {'model': CARD['id'], 'effort': 'high'}}})
    with pytest.raises(ValueError):
        settings.save({'engines': {'copilot': {'effort': 'xhigh'}}})


def test_copilot_default_profile_respects_account_limits_without_global_changes(monkeypatch):
    from types import SimpleNamespace
    from dream.bots.engine import configure_bot_limits
    from dream.core import copilot_catalog
    from dream.core.profiles import PROFILES
    from dream.core.providers import get_provider
    catalog = Catalog()
    catalog.rows = [deepcopy(CARD)]
    monkeypatch.setattr(copilot_catalog, 'catalog', catalog)
    original = PROFILES['frontier']
    engine = SimpleNamespace(provider=get_provider('copilot'), model=CARD['id'], effort='high', profile=original)
    configure_bot_limits(engine)
    assert engine.profile.output_tokens <= CARD['max_output']
    assert engine.profile.context_limit <= CARD['context_window']
    assert PROFILES['frontier'] is original and engine.profile is not original
    engine.effort = 'xhigh'
    with pytest.raises(ValueError, match='thinking'):
        configure_bot_limits(engine)


async def test_fresh_cached_copilot_registers_inner_github_secret(tmp_path):
    import json
    from dream.core.signin.credentials import Credentials
    from dream.core.signin.copilot import CopilotFlow
    from dream.core.signin.store import Credential, MemoryStore
    from dream.core.signin import scrub
    private = 'synthetic-github-private-credential'
    credential = Credential('copilot', 'synthetic-service-token',
        json.dumps({'v': 1, 'github_access': private}), 5000,
        api_base='https://api.individual.githubcopilot.com')
    store = MemoryStore()
    store.write(credential)
    runtime = Credentials('copilot', store, CopilotFlow(), clock=lambda: 1000, lock_dir=tmp_path)
    assert await runtime.current() == credential
    assert private not in scrub.scrub('Provider failure: ' + private)


async def test_host_refresh_select_and_dispatch_use_eligible_model(setup, monkeypatch):
    from dream.core import copilot_catalog
    catalog = Catalog()
    monkeypatch.setattr(copilot_catalog, 'catalog', catalog)
    setup.engines._copilot_catalog = catalog
    setup.engines._copilot_credentials = lambda: object()
    await setup.host.act({'type': 'model-catalog-refresh', 'p': {'engine': 'copilot'}})
    assert catalog.fetches == 1
    await setup.host.act({'type': 'default-model', 'p': {'engine': 'copilot', 'model': CARD['id']}})
    bot = setup.store.create('Account worker', '', 'copilot')
    await setup.host.send(bot.id, 'Synthetic task')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    engine = setup.fleet[0]
    assert engine.kwargs['provider'].key == 'copilot'
    assert engine.kwargs['provider'].multimodal == CARD['images']
    assert engine.kwargs['model'] == CARD['id']
    assert bot.permission == 'accept-edits'
    engine.finish()
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    with pytest.raises(ValueError):
        await setup.host.act({'type': 'default-model', 'p': {'engine': 'copilot', 'model': 'not-eligible'}})


async def test_shared_loop_keeps_refused_copilot_effort_without_replaying(monkeypatch):
    import httpx
    from dream.core.backends.openai_compat import OpenAICompatBackend, _RequestFailed
    from dream.core.backends.transports import base
    from dream.core.backends.transports.chat import ChatCompletionsTransport
    from dream.core.providers import get_provider
    requests = []
    def refuse(request):
        requests.append(request)
        return httpx.Response(400, json={'error': {'message': 'reasoning_effort is not supported'}})
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(refuse))
    transport = ChatCompletionsTransport(base_url='https://provider.invalid', api_key='fixture-only',
                                         timeout=httpx.Timeout(2))
    backend = OpenAICompatBackend(provider=get_provider('copilot'), model=CARD['id'],
        system_prompt='Fixture', tools=[], permission_cb=None, transport=transport)
    await transport.open()
    try:
        with pytest.raises(_RequestFailed):
            async with backend._stream_with_retry({'model': CARD['id'], 'reasoning_effort': 'high',
                    'messages': [{'role': 'user', 'content': 'Fixture'}], 'max_tokens': 512}):
                pass
        assert len(requests) == 1
        assert not backend._effort_refused_models
    finally:
        await transport.aclose()


async def test_setup_draft_uses_copilot_output_cap(monkeypatch):
    import json
    from contextlib import asynccontextmanager
    from dream.bots import setup as drafting
    from dream.core import copilot_catalog
    from dream.core.providers import get_provider
    catalog = Catalog()
    catalog.rows = [deepcopy(CARD)]
    monkeypatch.setattr(copilot_catalog, 'catalog', catalog)
    sent = []
    class Reply:
        status_code = 200
        async def aiter_lines(self):
            yield 'data: ' + json.dumps({'choices': [{'delta': {'content': '{}'}, 'finish_reason': 'stop'}]})
            yield 'data: [DONE]'
    class Transport:
        async def open(self): pass
        async def aclose(self): pass
        @asynccontextmanager
        async def stream(self, payload):
            sent.append(payload)
            yield Reply()
    monkeypatch.setattr(drafting, 'make_transport', lambda *a, **k: Transport())
    assert await drafting._complete('Fixture rules', 'Fixture task', provider=get_provider('copilot'),
                                     model=CARD['id'], effort=None) == '{}'
    assert sent[0]['max_tokens'] == CARD['max_output']
