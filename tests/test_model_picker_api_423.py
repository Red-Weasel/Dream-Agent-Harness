"""Catalog identity/transport and auth fences are shared by both picker origins."""
import json
from types import SimpleNamespace
import pytest
from starlette.datastructures import QueryParams
from dream.core import model_picker

class Request:
    def __init__(self,method='GET',query='',body=None):
        self.method=method;self.query_params=QueryParams(query);self.body=body
    async def stream(self):
        yield json.dumps(self.body).encode()

@pytest.mark.parametrize('method',['GET','POST'])
async def test_exact_transport_and_explicit_refresh(monkeypatch,method):
    seen=[]
    async def discover(provider,transport,force=False):
        seen.append((provider,transport,force))
        return {'provider':provider,'transport':transport,'state':'ready','models':[]}
    monkeypatch.setattr(model_picker,'discover',discover)
    request=Request(method,'provider=antigravity&transport=native',{'provider':'antigravity','transport':'native'})
    response=await model_picker.respond(request)
    assert response.status_code==200
    assert seen==[('antigravity','native',method=='POST')]
    assert response.headers['cache-control']=='no-store'

@pytest.mark.parametrize('query',['provider=codex','provider=codex&provider=grok&transport=native',
    'provider=codex&transport=native&token=secret'])
async def test_ambiguous_or_extra_query_never_reaches_discovery(monkeypatch,query):
    async def unexpected(*a,**k):pytest.fail('No discovery on invalid identity')
    monkeypatch.setattr(model_picker,'discover',unexpected)
    assert (await model_picker.respond(Request(query=query))).status_code==400

@pytest.mark.parametrize('surface',['studio','bots'])
async def test_catalog_token_fence_precedes_discovery(monkeypatch,surface):
    async def unexpected(*a,**k):pytest.fail('No discovery without capability')
    monkeypatch.setattr(model_picker,'respond',unexpected)
    if surface=='studio':
        from dream.gui.server import StudioServer
        method=StudioServer._model_catalog;owner=SimpleNamespace(_authorized=lambda r:False)
    else:
        from dream.bots.server import BotsServer
        method=BotsServer._model_catalog;owner=SimpleNamespace(authorized=lambda r:False)
    assert (await method(owner,Request())).status_code==401

async def test_returned_identity_cannot_cross_transport(monkeypatch):
    from dream.core import native_model_catalog
    async def bad(*a,**k):return {'provider':'codex','transport':'shared','models':[]}
    monkeypatch.setattr(native_model_catalog,'discover_native_models',bad)
    with pytest.raises(ValueError,match='invalid model catalog'):
        await model_picker.discover('codex','native')


async def test_unusable_provider_list_carries_known_models_as_fallback(monkeypatch):
    # DREAM-439: the provider's observation stays as reported; Dream's known list rides along only when it is unusable.
    from dream.core import account_model_catalog, model_catalog, native_model_catalog
    from dream.core.backends import direct
    replies = {}
    async def shared(provider, *, force=False):
        return dict(replies['shared'])
    async def native(provider, *, force=False):
        return dict(replies['native'])
    monkeypatch.setattr(account_model_catalog, 'discover', shared)
    monkeypatch.setattr(native_model_catalog, 'discover_native_models', native)
    monkeypatch.setattr(direct, 'direct_model_choices', lambda provider: [
        {'id': provider + '-known', 'label': 'Known', 'efforts': ['low', 3]}, {'id': '__custom__'}, {'id': provider + '-known'}])
    monkeypatch.setattr(model_catalog, 'model_choices', lambda provider: [{'id': provider + '-native-known', 'efforts': []}])
    replies['shared'] = {'provider': 'openai', 'transport': 'shared', 'state': 'signed_out', 'models': [], 'error': 'Signed out.'}
    result = await model_picker.discover('openai', 'shared')
    assert (result['state'], result['models'], result['error']) == ('signed_out', [], 'Signed out.')
    assert result['fallback'] == [{'id': 'openai-known', 'label': 'Known', 'efforts': ['low'],
                                   'catalog_source': 'bundled', 'suggested': True}]
    replies['native'] = {'provider': 'codex', 'transport': 'native', 'state': 'ready', 'models': []}
    result = await model_picker.discover('codex', 'native')
    assert [row['id'] for row in result['fallback']] == ['codex-native-known']
    replies['shared'] = {'provider': 'openai', 'transport': 'shared', 'state': 'ready', 'models': [{'id': 'observed'}]}
    assert 'fallback' not in await model_picker.discover('openai', 'shared')


def test_worker_provider_default_effort_is_not_replaced_by_inherited_high(tmp_path, monkeypatch):
    from dream.mission_runs import MissionRunService
    from dream.core import profiles
    monkeypatch.setattr(profiles, 'read_settings', lambda: {})
    service = MissionRunService(tmp_path / 'runs')
    inherited = {'provider': 'anthropic', 'model': 'fixture-model', 'profile': 'balanced', 'effort': 'high'}
    assert service._worker_selection({}, inherited)['effort'] == 'high'
    assert service._worker_selection({'effort': None}, inherited)['effort'] is None
    assert service._worker_selection({'effort': ''}, inherited)['effort'] is None
