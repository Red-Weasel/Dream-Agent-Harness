"""Transport-aligned Agent choices and honest offline catalog provenance."""
from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest

from dream.core.backends.direct import direct_model_choices, _transport_model_card
from dream.core.backends.transports.anthropic import AnthropicMessagesTransport
from dream.core.bench_calls import agent_choices
from dream.core.model_catalog import model_choices
from dream.core.providers import get_provider
from dream.gui.bus import EventBus
from dream.gui.dream_agents import AgentRuntime, DefinitionStore, DEFAULTS, validate_definition

# An agent pinned to a provider, as every ready-made one was before DREAM-780 (they now run on the main
# conversation's model unless the owner pins one). These tests are about a pinned model's efforts.
ON_CLAUDE = {**next(d for d in DEFAULTS if d['id'] == 'researcher'), 'provider': 'anthropic'}


@pytest.fixture(autouse=True)
def isolated_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    return tmp_path / 'models_cache.json'


@pytest.mark.asyncio
@pytest.mark.parametrize('shared', [False, True])
async def test_agent_picker_uses_bot_catalog_independent_of_parent(shared, tmp_path):
    runtime = AgentRuntime(EventBus(), session=lambda: {'session_id': 'test', 'shared_signin': shared},
                           dispatch=None, store=DefinitionStore(tmp_path / 'definitions.json'))
    state = await runtime.status(reconcile=False)
    choices = {row['key']: row for row in state['choices']}
    for provider in ('anthropic', 'codex', 'grok', 'antigravity'):
        assert choices[provider]['models'] == direct_model_choices(provider)
        assert choices[provider]['readiness'] == 'unchecked'
        assert 'CLI installed' not in choices[provider]['note']
    await runtime.close()


def test_alias_has_shared_model_ids_and_efforts_but_native_retains_cli_ids():
    assert direct_model_choices('antigravity') == direct_model_choices('gemini')
    assert model_choices('antigravity')[0]['id'].endswith('-high')
    shared = next(row for row in agent_choices(shared_signin=True) if row['key'] == 'antigravity')
    assert shared['models'] == direct_model_choices('gemini')
    assert shared['efforts'] == []  # no generic CLI levels leak into provider defaults


def test_saved_agents_validate_the_same_efforts_the_picker_offers():
    for provider in ('anthropic', 'codex', 'antigravity', 'grok'):
        for choice in direct_model_choices(provider):
            definition = {**ON_CLAUDE, 'provider': provider, 'model': choice['id']}
            assert validate_definition({**definition, 'effort': None})['effort'] is None
            for effort in choice['efforts']:
                assert validate_definition({**definition, 'effort': effort})['effort'] == effort
            with pytest.raises(ValueError, match='does not support'):
                validate_definition({**definition, 'effort': 'invented-level'})


@pytest.mark.parametrize('effort', [12, [], '', 'x' * 33, 'bad\nlevel'])
def test_custom_model_malformed_effort_rejected(effort):
    with pytest.raises(ValueError, match='does not support'):
        validate_definition({**ON_CLAUDE, 'model': 'custom-unlisted', 'effort': effort})


def test_unknown_claude_suggestion_is_selectable_without_invented_wire_controls(monkeypatch):
    import httpx
    from dream.core.backends import direct
    # DREAM-743: every Claude model Dream lists has a verified card now (claude-sonnet-5-5 since DREAM-711), so the
    # model Dream knows nothing about is a made-up one, listed with efforts it must not take on trust.
    listed = direct.model_choices
    monkeypatch.setattr(direct, 'model_choices', lambda provider: listed(provider) + (
        [{**listed(provider)[0], 'id': 'claude-next-9', 'label': 'Claude Next 9', 'efforts': ['low', 'high']}]
        if provider == 'anthropic' else []))
    choice = next(row for row in direct_model_choices('anthropic') if row['id'] == 'claude-next-9')
    assert choice['efforts'] == [] and choice['capability_status'] == 'unknown'
    card = _transport_model_card(get_provider('anthropic'), choice['id'])
    assert card['thinking'] is None and 'max_output' not in card
    transport = AnthropicMessagesTransport(model_card=card, timeout=httpx.Timeout(2))
    body = transport.build({'model': choice['id'], 'messages': [{'role': 'user', 'content': 'Hello'}],
                            'max_tokens': 100, 'temperature': .2})
    assert body['model'] == choice['id'] and body['max_tokens'] == 100
    assert not {'thinking', 'output_config', 'temperature'}.intersection(body)
    assert transport.output_token_limit(choice['id']) is None


@pytest.mark.parametrize('hours,expected', [(1, 'recent'), (48, 'stale'), (-1, 'unknown')])
def test_cache_freshness_is_snapshot_only_and_reread(isolated_catalog, hours, expected):
    fetched = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    isolated_catalog.write_text(json.dumps({'fetched_at': fetched, 'models': [
        {'slug': 'gpt-6-astra', 'visibility': 'list', 'supported_reasoning_levels': [{'effort': 'high'}]},
        {'slug': 'account-new', 'visibility': 'list'}]}))
    choices = {row['id']: row for row in direct_model_choices('codex')}
    for slug in ('gpt-6-astra', 'account-new'):
        assert choices[slug]['catalog_source'] == 'installed_codex_cache'
        assert choices[slug]['catalog_freshness'] == expected
        assert choices[slug]['availability_checked'] is False
        assert 'Not a live Dream account check' in choices[slug]['catalog_note']
    assert choices['gpt-6.1-sol']['catalog_source'] == 'bundled'
    isolated_catalog.write_text('{broken')
    refreshed = {row['id']: row for row in direct_model_choices('codex')}
    assert 'account-new' not in refreshed
    assert refreshed['gpt-6-astra']['catalog_source'] == 'bundled'


@pytest.mark.parametrize('fetched', [None, 42, 'bad', '2026-01-01T00:00:00', '9999-99-99',
                                   '0001-01-01T00:00:00+23:59'])
def test_unknown_cache_age_never_claims_current(isolated_catalog, fetched):
    isolated_catalog.write_text(json.dumps({'fetched_at': fetched, 'models': [
        {'slug': 'new', 'visibility': 'list'}]}))
    choice = model_choices('codex')[-1]
    assert choice['catalog_freshness'] == 'unknown'
    assert choice['availability_checked'] is False
    assert 'catalog_fetched_at' not in choice


def test_unknown_provider_and_model_remain_unknown():
    assert direct_model_choices('unknown-provider') == []
    card = _transport_model_card(get_provider('anthropic'), 'custom-unlisted-model')
    assert card['thinking'] is None and 'max_output' not in card


# DREAM-743: claude-sonnet-5-5 at high was the first example; Dream has known that model's efforts since DREAM-711.
@pytest.fixture(params=[('claude-sonnet-4-6', 'xhigh'), ('claude-opus-4-6', 'xhigh')])
def legacy_store(tmp_path, request):
    model, effort = request.param
    old = {**ON_CLAUDE, 'id': 'legacy-role', 'model': model, 'effort': effort}
    good = {**ON_CLAUDE, 'id': 'valid-role', 'name': 'Valid role', 'model': 'claude-opus-5-5', 'effort': 'high'}
    store = DefinitionStore(tmp_path / 'legacy.json')
    store.path.write_text(json.dumps({'version': 1, 'revision': 4, 'definitions': [old, good]}))
    return store, model, effort


def test_legacy_unsupported_selection_does_not_block_read_or_edit(legacy_store):
    store, model, effort = legacy_store
    original = store.path.read_bytes()
    data = store.read()
    assert store.path.read_bytes() == original
    assert data['definitions'][0]['model'] == model and data['definitions'][0]['effort'] == effort
    with pytest.raises(ValueError, match='does not support'):
        store.change({'action': 'save', 'revision': 4, 'definition': data['definitions'][0]})
    assert store.path.read_bytes() == original
    renamed = {**data['definitions'][1], 'name': 'Updated valid role'}
    store.change({'action': 'save', 'revision': 4, 'definition': renamed})
    assert store.read()['definitions'][0]['effort'] == effort
    # DREAM-780: the file also gains the ready-made agents it was written before; the owner's two stay first
    assert [row['id'] for row in store.read()['definitions']][:2] == ['legacy-role', 'valid-role']
    assert [row['id'] for row in store.read()['definitions'] if not row['builtin']] == ['legacy-role', 'valid-role']
    fixed = {**data['definitions'][0], 'effort': None}
    store.change({'action': 'save', 'revision': 5, 'definition': fixed})
    assert next(row for row in store.read()['definitions'] if row['id'] == 'legacy-role')['effort'] is None


@pytest.mark.asyncio
async def test_legacy_status_diagnoses_and_rejects_launch_but_allows_delete(legacy_store):
    store, model, effort = legacy_store
    calls = []
    async def dispatch(payload):
        calls.append(payload)
        return {'main_available': True}
    runtime = AgentRuntime(EventBus(), session=lambda: {'session_id': 'test'}, dispatch=dispatch, store=store)
    state = await runtime.status(reconcile=False)
    assert set(state['definition_problems']) == {'legacy-role'}
    assert 'provider default' in state['definition_problems']['legacy-role']
    assert [row['id'] for row in state['definitions'] if not row['builtin']] == ['legacy-role', 'valid-role']
    assert state['definitions'][0]['model'] == model and state['definitions'][0]['effort'] == effort
    with pytest.raises(ValueError, match='does not support'):
        await runtime.control({'action': 'run', 'revision': 4, 'id': 'legacy-role',
                               'session_id': 'test', 'request_id': uuid4().hex})
    assert calls == [] and runtime.runs == {}
    state = await runtime.control({'action': 'delete', 'revision': 4, 'id': 'legacy-role'})
    assert state['definition_problems'] == {}
    assert [row['id'] for row in state['definitions'] if not row['builtin']] == ['valid-role']
    assert calls == []
    await runtime.close()


def test_structural_read_still_rejects_malformed_effort(legacy_store):
    store, _, _ = legacy_store
    data = json.loads(store.path.read_text())
    data['definitions'][0]['effort'] = {'unexpected': 'object'}
    store.path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='definitions are invalid'):
        store.read()
