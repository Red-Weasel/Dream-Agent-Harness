"""Shared catalogs never infer account availability from CLI or bundled models."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from dream.core import account_model_catalog as module
from dream.core.backends.transports import base
from dream.core.signin.credentials import SignedOut


@pytest.fixture(autouse=True)
def isolated_protocol_metadata(tmp_path,monkeypatch):
    monkeypatch.setenv('CODEX_HOME',str(tmp_path/'codex-protocol'))


class Credentials:
    def __init__(self, provider):
        self.value = SimpleNamespace(provider=provider, access='fixture-access-secret', refresh='fixture-refresh-secret',
                                     account='fixture-account-secret', project=None, api_base=None)
        self.epoch = 'epoch-one'

    async def current(self):
        if self.value is None:
            raise SignedOut('private account detail')
        return self.value

    async def auth_epoch(self):
        return self.epoch

    async def check_auth_epoch(self, expected):
        if expected != self.epoch:
            raise SignedOut('private account detail')


def service(monkeypatch, provider, handler, **kwargs):
    credentials = Credentials(provider)
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(handler))
    return module.AccountModelCatalog(credentials_factory=lambda _: credentials, **kwargs), credentials


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['anthropic', 'grok', 'openai', 'xai'])
async def test_authenticated_list_never_invents_effort_or_tool_support(monkeypatch, provider):
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={'data': [{'id': 'fixture-new-model', 'display_name': 'New model'}]})
    catalog, _ = service(monkeypatch, provider, handler, api_key_resolver=lambda _: 'fixture-explicit-key')
    result = await catalog.discover(provider)
    assert result['state'] == 'ready' and result['transport'] == 'shared'
    assert result['models'][0]['efforts'] == []
    assert result['models'][0]['capability_status'] == 'unknown'
    assert result['models'][0]['availability_checked'] is True
    assert seen[0].method == 'GET' and seen[0].url.path == '/v1/models'
    expected = 'fixture-explicit-key' if provider in {'openai', 'xai'} else 'fixture-access-secret'
    assert seen[0].headers['authorization'] == 'Bearer ' + expected
    result['models'].clear()
    assert (await catalog.discover(provider))['models']
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_codex_uses_shared_identity_and_returned_reasoning_metadata(monkeypatch):
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={'models': [
            {'slug': 'fixture-codex', 'visibility': 'list', 'supported_reasoning_levels': [{'effort': 'high'}, {'effort': 'low'}]},
            {'slug': 'hidden-model', 'visibility': 'hide'},
            {'slug': 'new-model', 'visibility': 'list', 'supported_reasoning_levels': [{'effort': 'invented'}]},
        ]})
    catalog, _ = service(monkeypatch, 'codex', handler)
    result = await catalog.discover('codex')
    assert result['state'] == 'ready'
    assert [r['id'] for r in result['models']] == ['fixture-codex', 'new-model']
    assert result['models'][0]['efforts'] == ['low', 'high']
    assert result['models'][1]['efforts'] == []
    assert seen[0].url.path == '/backend-api/codex/models'
    assert seen[0].url.params['client_version'] == module.CODEX_CATALOG_PROTOCOL_VERSION
    assert seen[0].headers['originator'] == 'dream'
    assert seen[0].headers['chatgpt-account-id'] == 'fixture-account-secret'


def gemini_catalog(monkeypatch, listed, seen):
    """DREAM-833: a catalog whose Gemini list is `listed` (what Google's own program would print, or what it raises),
    with every request to a provider recorded in `seen` and any read of a sign-in a failure."""
    from dream.core.backends.transports import antigravity_cli

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={'models': {}})

    async def program(*, force=False):
        if isinstance(listed, Exception):
            raise listed
        return list(listed)
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(handler))
    monkeypatch.setattr(antigravity_cli, 'listed_models', program)
    return module.AccountModelCatalog(credentials_factory=lambda name: pytest.fail(f'a sign-in was read for {name}'))


# DREAM-833: this was test_antigravity_returns_wire_keys_and_only_exact_transport_efforts, which checked Dream's own
# POST to Google (/v1internal:fetchAvailableModels, the Antigravity app's User-Agent) and the efforts of Dream's Gemini
# transport. Gemini is no longer sent by Dream itself; the list is what Google's own program prints, and no effort
# is invented for it.
@pytest.mark.asyncio
async def test_antigravity_returns_the_programs_keys_and_invents_no_efforts(monkeypatch):
    seen = []
    catalog = gemini_catalog(monkeypatch, [('gemini-3.5-flash-lite', 'Flash'), ('claude-opus-5-5', 'Another maker'),
                                           ('gemini-3.8-flash-high', 'gemini-3.8-flash-high')], seen)
    for name in ('antigravity', 'gemini'):
        result = await catalog.discover(name)
        assert result['state'] == 'ready' and result['provider'] == name and result['transport'] == 'shared'
        assert [(r['id'], r['label']) for r in result['models']] == [
            ('gemini-3.5-flash-lite', 'Flash'), ('gemini-3.8-flash-high', 'gemini-3.8-flash-high')]
        assert all(r['efforts'] == [] and r['capability_status'] == 'unknown' for r in result['models'])
        assert all(r['availability_checked'] is True for r in result['models'])
    assert seen == []                                                        # Google is asked nothing by Dream


# DREAM-833: this was test_antigravity_model_list_falls_back_to_dreams_identity_when_the_apps_is_refused, which checked
# that a 403 for the Antigravity app's User-Agent on Dream's own request to Google was retried once as Dream. That
# request is no longer made. The fallback now: when Google's program cannot list its models, Dream's own table is shown.
@pytest.mark.asyncio
async def test_antigravity_model_list_falls_back_to_dreams_own_table_when_the_program_fails(monkeypatch):
    from dream.core.model_catalog import model_choices
    seen = []
    catalog = gemini_catalog(monkeypatch, RuntimeError('synthetic refusal private@example.test'), seen)
    result = await catalog.discover('antigravity')
    assert result['state'] == 'ready' and result['provider'] == 'antigravity'
    assert result['models'] and [r['id'] for r in result['models']] == [c['id'] for c in model_choices('antigravity')]
    assert all(r['availability_checked'] is False and r['catalog_source'] == 'table' for r in result['models'])
    assert 'synthetic refusal' not in json.dumps(result) and 'private@' not in json.dumps(result)
    assert seen == []


@pytest.mark.asyncio
async def test_anthropic_bounded_pagination(monkeypatch):
    seen = []
    def handler(request):
        seen.append(request)
        n = len(seen)
        return httpx.Response(200, json={'data': [{'id': f'fixture-{n}'}], 'last_id': f'fixture-{n}', 'has_more': n == 1})
    catalog, _ = service(monkeypatch, 'anthropic', handler)
    assert len((await catalog.discover('anthropic'))['models']) == 2
    assert seen[1].url.params['after_id'] == 'fixture-1'
    monkeypatch.setattr(module, 'MAX_PAGES', 1)
    seen.clear()
    result = await catalog.discover('anthropic', force=True)
    assert result['state'] == 'unavailable' and result['models'] == [] and len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('body', [b'not json', b'{"data":[],"data":[]}', b'{"data":NaN}',
    b'{"data":[{"id":"good"},{"id":"good"}]}', b'{"data":[null]}', b'{"data":{},"error":"private"}',
    b'{"data":[{"id":"https://evil.test/model"}]}', b'{"data":[],"has_more":"yes"}',
    b'{"data":[],"has_more":true,"last_id":"same"}'])
async def test_malformed_catalog_fails_closed(monkeypatch, body):
    catalog, _ = service(monkeypatch, 'grok', lambda _: httpx.Response(200, content=body))
    result = await catalog.discover('grok')
    assert result['state'] == 'unavailable' and result['models'] == []
    assert 'private' not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [302, 401, 403, 404, 429, 500])
async def test_failed_refresh_clears_prior_rows_without_leaking_or_retry(monkeypatch, status):
    count = 0
    def handler(request):
        nonlocal count
        count += 1
        return httpx.Response(200, json={'data': [{'id': 'old-model'}]}) if count == 1 else httpx.Response(
            status, text='fixture-access-secret private@example.test', headers={'Location': 'https://evil.test'})
    catalog, _ = service(monkeypatch, 'grok', handler)
    assert (await catalog.discover('grok'))['models']
    result = await catalog.discover('grok', force=True)
    assert result['models'] == [] and result['state'] == 'unavailable'
    assert 'secret' not in json.dumps(result) and 'private@' not in json.dumps(result)
    assert (await catalog.discover('grok'))['models'] == []
    assert count == 2


@pytest.mark.asyncio
async def test_limits_timeout_and_encoding(monkeypatch):
    catalog, _ = service(monkeypatch, 'grok', lambda _: httpx.Response(200, content=b'x' * 30))
    monkeypatch.setattr(module, 'MAX_BYTES', 20)
    assert (await catalog.discover('grok'))['state'] == 'unavailable'
    monkeypatch.setattr(module, 'REQUEST_TIMEOUT', .01)
    async def stalled(request):
        await asyncio.Event().wait()
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(stalled))
    assert (await catalog.discover('grok', force=True))['state'] == 'unavailable'
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(lambda _: httpx.Response(
        200, headers={'Content-Encoding': 'br'}, content=b'bad')))
    assert (await catalog.discover('grok', force=True))['state'] == 'unavailable'


@pytest.mark.asyncio
async def test_expiry_account_change_signout_and_no_fallback(monkeypatch):
    now, count = [0.0], [0]
    def handler(request):
        count[0] += 1
        return httpx.Response(200, json={'data': [{'id': f'fixture-{count[0]}'}]})
    catalog, credentials = service(monkeypatch, 'grok', handler, clock=lambda: now[0])
    assert (await catalog.discover('grok'))['models'][0]['id'] == 'fixture-1'
    now[0] += 61
    assert (await catalog.discover('grok'))['models'][0]['id'] == 'fixture-2'
    credentials.epoch = 'epoch-two'
    assert (await catalog.discover('grok'))['models'][0]['id'] == 'fixture-3'
    credentials.value = None
    monkeypatch.setenv('XAI_API_KEY', 'must-never-fallback')
    assert (await catalog.discover('grok'))['state'] == 'signed_out'
    assert count[0] == 3 and not catalog._cache


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['account', 'signout', 'epoch'])
async def test_account_race_cannot_publish_old_catalog(monkeypatch, change):
    entered, release = asyncio.Event(), asyncio.Event()
    async def handler(request):
        entered.set()
        await release.wait()
        return httpx.Response(200, json={'data': [{'id': 'old-model'}]})
    catalog, credentials = service(monkeypatch, 'grok', handler)
    task = asyncio.create_task(catalog.discover('grok'))
    await entered.wait()
    if change == 'account':
        credentials.value.account = 'replacement-account'
    elif change == 'epoch':
        credentials.epoch = 'replacement-epoch'
    else:
        credentials.value = None
    release.set()
    result = await task
    assert result['state'] == 'signed_out' and result['models'] == []


@pytest.mark.asyncio
async def test_concurrent_force_refreshes_coalesce_and_cancel_does_not_cache(monkeypatch):
    entered, release, count = asyncio.Event(), asyncio.Event(), [0]
    async def handler(request):
        count[0] += 1
        entered.set()
        await release.wait()
        return httpx.Response(200, json={'data': [{'id': 'fixture'}]})
    catalog, _ = service(monkeypatch, 'grok', handler)
    tasks = [asyncio.create_task(catalog.discover('grok', force=True)) for _ in range(3)]
    await entered.wait()
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks)
    assert all(r['state'] == 'ready' for r in results) and count[0] == 1
    entered.clear()
    release.clear()
    task = asyncio.create_task(catalog.discover('grok', force=True))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not catalog._cache
    release.set()
    assert (await catalog.discover('grok'))['state'] == 'ready' and count[0] == 3


@pytest.mark.asyncio
async def test_credential_or_private_account_echo_never_published(monkeypatch):
    catalog, _ = service(monkeypatch, 'grok', lambda _: httpx.Response(200, json={
        'data': [{'id': 'fixture-access-secret', 'name': 'fixture-account-secret'}]}))
    result = await catalog.discover('grok')
    assert result['models'] == [] and 'secret' not in json.dumps(result)


@pytest.mark.asyncio
async def test_copilot_reuses_admission_and_explicit_efforts(monkeypatch):
    class Copilot:
        async def refresh(self, credentials, *, force):
            assert (await credentials.current()).provider == 'copilot' and force is True
            return [{'id': 'copilot-fixture', 'label': 'Copilot fixture', 'efforts': ['high']}]
    catalog, _ = service(monkeypatch, 'copilot', lambda _: pytest.fail('duplicate HTTP client'), copilot_catalog=Copilot())
    result = await catalog.discover('copilot')
    assert result['state'] == 'ready' and result['custom_allowed'] is False
    assert result['models'][0]['efforts'] == ['high'] and result['models'][0]['capability_status'] == 'verified'


@pytest.mark.asyncio
async def test_input_validation_and_explicit_api_custom_origin_refusal(monkeypatch):
    catalog, _ = service(monkeypatch, 'openai', lambda _: pytest.fail('untrusted outbound request'),
                         api_key_resolver=lambda _: 'fixture-explicit-key')
    for provider in (None, [], 'unknown', 'xai\nsecret'):
        with pytest.raises(ValueError, match='Unknown shared model provider'):
            await catalog.discover(provider)
    with pytest.raises(ValueError, match='boolean'):
        await catalog.discover('openai', force=1)
    from dream.core.providers import get_provider
    monkeypatch.setattr(get_provider('openai'), 'base_url', 'https://untrusted.test/v1')
    assert (await catalog.discover('openai'))['state'] == 'unavailable'


@pytest.mark.asyncio
async def test_capability_cache_is_not_account_availability(monkeypatch):
    catalog, credentials = service(monkeypatch, 'codex', lambda _: httpx.Response(200, json={
        'models': [{'slug': 'fixture', 'visibility': 'list', 'supported_reasoning_levels': [{'effort': 'high'}]}]}))
    assert catalog.known_capabilities('codex') == []
    await catalog.discover('codex')
    facts = catalog.known_capabilities('codex')
    assert facts == [{'id': 'fixture', 'label': 'fixture', 'efforts': ['high'], 'capability_status': 'verified'}]
    facts[0]['efforts'].clear()
    credentials.value = None
    assert (await catalog.discover('codex'))['models'] == []
    # These transport capability facts explicitly carry no access claim.
    assert catalog.known_capabilities('codex')[0]['efforts'] == ['high']
    assert set(catalog.known_capabilities('codex')[0]) == {'id', 'label', 'efforts', 'capability_status'}


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['cursor_cycle', 'duplicate_page', 'total_bytes', 'total_models'])
async def test_pagination_bounds_apply_to_whole_catalog(monkeypatch, kind):
    count = [0]
    def handler(request):
        count[0] += 1
        n = count[0]
        identifier = 'fixture-1' if kind == 'duplicate_page' else f'fixture-{n}'
        cursor = 'fixture-1' if kind == 'cursor_cycle' else identifier
        return httpx.Response(200, json={'data': [{'id': identifier}], 'has_more': True, 'last_id': cursor})
    catalog, _ = service(monkeypatch, 'anthropic', handler)
    if kind == 'total_bytes':
        monkeypatch.setattr(module, 'MAX_BYTES', 120)
    if kind == 'total_models':
        monkeypatch.setattr(module, 'MAX_MODELS', 1)
    result = await catalog.discover('anthropic')
    assert result['state'] == 'unavailable' and result['models'] == [] and count[0] == 2


@pytest.mark.asyncio
async def test_auth_failure_is_private_and_does_not_request(monkeypatch):
    def fail(provider):
        raise RuntimeError('private@example.test fixture-private-token')
    catalog = module.AccountModelCatalog(credentials_factory=fail)
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(lambda _: pytest.fail('auth failed before request')))
    result = await catalog.discover('anthropic')
    assert result['state'] == 'unavailable' and result['models'] == []
    assert 'private' not in json.dumps(result)


def test_codex_advertised_ultra_is_preserved_without_generic_levels():
    rows=module.parse_models('codex',{'models':[{'slug':'new-model','visibility':'list',
        'supported_reasoning_levels':[{'effort':'high'},{'effort':'ultra'}]}]})
    assert rows[0]['efforts']==['high','ultra']


def test_codex_compatibility_version_tracks_installed_metadata_without_using_cache_models(tmp_path,monkeypatch):
    monkeypatch.setenv('CODEX_HOME',str(tmp_path))
    (tmp_path/'models_cache.json').write_text(json.dumps({'client_version':'0.177.2','models':[{'private':'not used'}]}))
    assert module.codex_catalog_protocol_version()=='0.177.2'
    (tmp_path/'models_cache.json').write_text(json.dumps({'client_version':'malicious?query=secret'}))
    assert module.codex_catalog_protocol_version()==module.CODEX_CATALOG_PROTOCOL_VERSION
