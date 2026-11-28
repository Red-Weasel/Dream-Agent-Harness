"""Explicit discovery binds real temporary managed sources; no live OAuth."""
import json
import pytest

from dream import config, plugins
from dream.mcp_client import load_config
from dream.core.app_oauth_discovery import discover_connection, parse_bearer_challenges, decode_metadata
from dream.core.app_oauth_http import HTTPResult, OAuthDiscoveryError


RESOURCE = 'https://resource.example/mcp/'
ISSUER = 'https://auth.example/tenant/'
PRM = 'https://resource.example/.well-known/oauth-protected-resource/mcp/'
ASM = 'https://auth.example/.well-known/oauth-authorization-server/tenant/'


@pytest.fixture
def managed(tmp_path, monkeypatch):
    path = tmp_path / 'mcp.json'
    monkeypatch.setattr(config, 'MCP_CONFIG_PATH', path)
    monkeypatch.setattr(config, 'PLUGINS_DIR', tmp_path / 'plugins')
    plugins.load()
    spec = {'name': 'example', 'transport': 'http', 'url': RESOURCE,
            'connection_id': 'a' * 32, 'revision': 'b' * 32,
            'headers': {'Authorization': 'private-existing-secret'}}
    path.write_text(json.dumps({'servers': [spec]}))
    return path, load_config(path)[0][0]['revision']


def metadata(**changes):
    value = {'issuer': ISSUER, 'authorization_endpoint': 'https://auth.example/authorize',
             'token_endpoint': 'https://auth.example/token', 'response_types_supported': ['code'],
             'token_endpoint_auth_methods_supported': ['none'],
             'code_challenge_methods_supported': ['S256']}
    value.update(changes)
    return value


def reply(data, status=200):
    return HTTPResult(status, (('content-type', 'application/json'),), json.dumps(data).encode())


class Client:
    def __init__(self, mapping):
        self.mapping, self.calls = mapping, []
    async def get(self, url, **kwargs):
        await kwargs['authorize']()
        assert 'headers' not in kwargs
        self.calls.append((url, kwargs['role'], kwargs['headers_only']))
        return self.mapping[url]


def client_for(as_metadata=None, prm=None, challenge=None):
    return Client({RESOURCE: HTTPResult(401, tuple(challenge or [])),
        PRM: reply(prm or {'resource': RESOURCE, 'authorization_servers': [ISSUER], 'scopes_supported': ['read']}),
        ASM: reply(metadata() if as_metadata is None else as_metadata)})


@pytest.mark.asyncio
async def test_managed_discovery_preserves_path_and_hides_private_descriptor(managed):
    client = client_for()
    result = await discover_connection('example', managed[1], client=client)
    assert result.descriptor is not None
    assert result.descriptor.resource == RESOURCE and result.descriptor.issuer == ISSUER
    public = result.public()
    assert public['resource_host'] == 'resource.example' and public['scopes'] == ['read']
    assert public['registration'] == {'client_id_entry': True, 'dynamic_advertised': False, 'cimd_configured': False}
    assert not public['requires_issuer_choice']
    assert '/tenant' not in str(public) and 'private' not in str(public)
    assert RESOURCE not in repr(result) and ISSUER not in repr(result.descriptor)
    assert [row[0] for row in client.calls] == [RESOURCE, PRM, ASM]
    assert client.calls[0][2] is True


@pytest.mark.parametrize('value', [False, True])
async def test_callback_issuer_capability_is_preserved(managed, value):
    client = client_for(metadata(authorization_response_iss_parameter_supported=value))
    result = await discover_connection('example', managed[1], client=client)
    assert result.descriptor.authorization_response_iss_parameter_supported is value


@pytest.mark.parametrize('value', ['true', 1, None, [], {}])
async def test_callback_issuer_capability_cannot_use_truthiness(managed, value):
    client = client_for(metadata(authorization_response_iss_parameter_supported=value))
    with pytest.raises(OAuthDiscoveryError):
        await discover_connection('example', managed[1], client=client)


@pytest.mark.parametrize('changes', [
    {'issuer': ISSUER.rstrip('/')}, {'response_types_supported': None},
    {'token_endpoint_auth_methods_supported': None}, {'code_challenge_methods_supported': ['plain']},
    {'grant_types_supported': ['client_credentials']}, {'token_endpoint': 'https://127.0.0.1/token'},
])
@pytest.mark.asyncio
async def test_no_metadata_defaults_or_unsafe_endpoint_fallback(managed, changes):
    value = metadata(**changes)
    value = {k: v for k, v in value.items() if v is not None}
    client = client_for(value)
    with pytest.raises(OAuthDiscoveryError):
        await discover_connection('example', managed[1], client=client)
    assert len(client.calls) == 3


def test_challenge_quotes_escapes_multiple_headers_and_scope_priority():
    got = parse_bearer_challenges((('www-authenticate', 'Basic realm="a,b", Bearer realm="a\\\"b", resource_metadata="https://r.example/meta", scope="read write"'),
                                  ('www-authenticate', 'Negotiate abc==')))
    assert got == {'resource_metadata': 'https://r.example/meta', 'scope': 'read write'}


@pytest.mark.parametrize('value', [
    'Bearer resource_metadata="https://a.example/x", resource_metadata="https://b.example/x"',
    'Bearer scope="read", Bearer scope="write"', 'Bearer scope="unfinished',
    'Bearer resource_metadata=', 'Bearer resource_metadata="https://a.example/x" junk',
])
def test_ambiguous_or_malformed_challenge_refused(value):
    with pytest.raises(OAuthDiscoveryError):
        parse_bearer_challenges((('www-authenticate', value),))


@pytest.mark.asyncio
async def test_authoritative_challenge_never_falls_back_even_on_404(managed):
    client = Client({RESOURCE: HTTPResult(401, (('www-authenticate', 'Bearer resource_metadata="https://metadata.example/private"'),)),
                     'https://metadata.example/private': HTTPResult(404, (), b'private-body')})
    with pytest.raises(OAuthDiscoveryError) as error:
        await discover_connection('example', managed[1], client=client)
    assert len(client.calls) == 2 and 'private' not in str(error.value)


@pytest.mark.asyncio
async def test_multiple_issuers_require_opaque_explicit_choice(managed):
    second = 'https://second.example/secret-path'
    client = client_for(prm={'resource': RESOURCE, 'authorization_servers': [ISSUER, second]})
    result = await discover_connection('example', managed[1], client=client)
    assert result.descriptor is None and len(client.calls) == 2
    public = result.public()
    assert public['requires_issuer_choice'] and len(public['issuer_choices']) == 2
    selected = public['issuer_choices'][0]['id']
    assert ISSUER not in selected and '/secret-path' not in str(public)
    result = await discover_connection('example', managed[1], issuer_id=selected, client=client)
    assert result.descriptor.issuer == ISSUER


@pytest.mark.asyncio
async def test_root_fallback_has_distinct_exact_resource_identity(managed):
    root = 'https://resource.example'
    client = client_for()
    client.mapping[PRM] = HTTPResult(404, ())
    client.mapping[root + '/.well-known/oauth-protected-resource'] = reply({'resource': root, 'authorization_servers': [ISSUER]})
    result = await discover_connection('example', managed[1], client=client)
    assert result.descriptor.resource == root
    client.mapping[root + '/.well-known/oauth-protected-resource'] = reply({'resource': root + '/', 'authorization_servers': [ISSUER]})
    with pytest.raises(OAuthDiscoveryError, match='resource'):
        await discover_connection('example', managed[1], client=client)


@pytest.mark.asyncio
async def test_source_mutation_during_injected_request_revokes(managed):
    client = client_for()
    original = client.get
    async def mutated(*args, **kwargs):
        result = await original(*args, **kwargs)
        managed[0].write_bytes(managed[0].read_bytes())
        return result
    client.get = mutated
    with pytest.raises(OAuthDiscoveryError, match='changed'):
        await discover_connection('example', managed[1], client=client)
    assert len(client.calls) == 1


@pytest.mark.parametrize('raw', [b'{"x":1,"x":2}', b'{"x":NaN}', b'[' * 17 + b']' * 17,
                               b'{"x":[' + b'0,' * 4096 + b'0]}', b'x' * 65537])
def test_metadata_json_is_bounded_and_unambiguous(raw):
    with pytest.raises(OAuthDiscoveryError):
        decode_metadata(raw)


@pytest.mark.parametrize('encoding', ['utf-16', 'utf-32'])
@pytest.mark.parametrize('shape', ['depth', 'nodes'])
def test_non_utf8_metadata_cannot_bypass_lexical_budgets(encoding, shape):
    value = []
    if shape == 'depth':
        for _ in range(17):
            value = [value]
    else:
        value = [0] * 4100
    raw = json.dumps({'escaped': '\\"', 'value': value}).encode(encoding)
    with pytest.raises(OAuthDiscoveryError):
        decode_metadata(raw)


@pytest.mark.asyncio
async def test_prescribed_oidc_fallback_order_only_on_missing_metadata(managed):
    client = client_for()
    client.mapping[ASM] = HTTPResult(404, ())
    inserted = 'https://auth.example/.well-known/openid-configuration/tenant/'
    appended = 'https://auth.example/tenant/.well-known/openid-configuration'
    client.mapping[inserted] = HTTPResult(410, ())
    client.mapping[appended] = reply(metadata())
    result = await discover_connection('example', managed[1], client=client)
    assert result.descriptor.issuer == ISSUER
    assert [call[0] for call in client.calls][-3:] == [ASM, inserted, appended]


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['prm', 'as'])
@pytest.mark.parametrize('status', [301, 401, 403, 429, 500])
async def test_failed_metadata_never_falls_through(managed, stage, status):
    client = client_for()
    url = PRM if stage == 'prm' else ASM
    client.mapping[url] = HTTPResult(status, (), b'private remote reason')
    with pytest.raises(OAuthDiscoveryError) as error:
        await discover_connection('example', managed[1], client=client)
    assert client.calls[-1][0] == url and 'private' not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['prm', 'as'])
async def test_successful_status_with_malformed_json_never_falls_through(managed, stage):
    client = client_for()
    url = PRM if stage == 'prm' else ASM
    client.mapping[url] = HTTPResult(200, (), b'private non-json')
    with pytest.raises(OAuthDiscoveryError):
        await discover_connection('example', managed[1], client=client)
    assert client.calls[-1][0] == url


@pytest.mark.asyncio
async def test_challenge_scope_overrides_prm_and_never_uses_issuer_catalog(managed):
    client = client_for(metadata(scopes_supported=['admin', 'all']),
        challenge=[('www-authenticate', 'Bearer scope="minimal"')])
    result = await discover_connection('example', managed[1], client=client)
    assert result.descriptor.scopes == ('minimal',) and not result.descriptor.supports_refresh
    client.mapping[RESOURCE] = HTTPResult(405, ())
    client.mapping[PRM] = reply({'resource': RESOURCE, 'authorization_servers': [ISSUER]})
    result = await discover_connection('example', managed[1], client=client)
    assert result.descriptor.scopes == ()


@pytest.mark.asyncio
@pytest.mark.parametrize('scopes', [['x'] * 129, ['x' * 257], ['bad scope'], ['bad\\scope'], 'read'])
async def test_scope_bounds_are_enforced(managed, scopes):
    client = client_for(prm={'resource': RESOURCE, 'authorization_servers': [ISSUER], 'scopes_supported': scopes})
    with pytest.raises(OAuthDiscoveryError, match='scopes'):
        await discover_connection('example', managed[1], client=client)
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_registration_is_only_advertised_and_refresh_requires_explicit_grant(managed):
    client = client_for(metadata(registration_endpoint='https://auth.example/register',
                                grant_types_supported=['authorization_code', 'refresh_token']))
    result = await discover_connection('example', managed[1], client=client)
    assert result.descriptor.supports_refresh
    assert result.public()['registration'] == {'client_id_entry': True, 'dynamic_advertised': True, 'cimd_configured': False}
    assert all(url != 'https://auth.example/register' for url, _, _ in client.calls)


@pytest.mark.asyncio
async def test_bounded_overall_discovery_and_request_budget(managed, monkeypatch):
    import asyncio
    from dream.core import app_oauth_discovery as discovery
    monkeypatch.setattr(discovery, 'MAX_REQUESTS', 2)
    client = client_for()
    with pytest.raises(OAuthDiscoveryError, match='request limit'):
        await discover_connection('example', managed[1], client=client)
    assert len(client.calls) == 2
    monkeypatch.setattr(discovery, 'DISCOVERY_TIMEOUT', .05)
    async def blocked(*args, **kwargs): await asyncio.Event().wait()
    client.get = blocked
    with pytest.raises(OAuthDiscoveryError, match='timed out'):
        await asyncio.wait_for(discover_connection('example', managed[1], client=client), .5)


def test_conflicting_bearer_realms_cannot_combine_scope_and_metadata():
    with pytest.raises(OAuthDiscoveryError):
        parse_bearer_challenges((('www-authenticate', 'Bearer realm="first", scope="read", Bearer realm="second", resource_metadata="https://r.example/meta"'),))


def test_same_realm_alternatives_across_headers_do_not_combine_authority():
    with pytest.raises(OAuthDiscoveryError):
        parse_bearer_challenges((('www-authenticate', 'Bearer realm="same", scope="admin"'),
                                ('www-authenticate', 'Bearer realm="same", resource_metadata="https://r.example/meta"')))


@pytest.mark.asyncio
async def test_public_disclosure_uses_actual_browser_destination(managed):
    client = client_for(metadata(authorization_endpoint='https://login.example/private/authorize'))
    result = await discover_connection('example', managed[1], client=client)
    assert result.public()['authorization_host'] == 'login.example'
    assert '/private' not in str(result.public())


@pytest.mark.asyncio
async def test_root_configuration_pointer_change_revokes_discovery(managed, monkeypatch):
    other = managed[0].with_name('replacement.json')
    other.write_bytes(managed[0].read_bytes())
    client = client_for()
    original = client.get
    async def mutated(*args, **kwargs):
        result = await original(*args, **kwargs)
        monkeypatch.setattr(config, 'MCP_CONFIG_PATH', other)
        return result
    client.get = mutated
    with pytest.raises(OAuthDiscoveryError, match='changed'):
        await discover_connection('example', managed[1], client=client)
    assert len(client.calls) == 1


@pytest.mark.parametrize('issuer', ['https://auth.example', 'https://auth.example/'])
async def test_root_issuer_metadata_has_no_spurious_trailing_slash(managed, issuer):
    client = client_for(prm={'resource': RESOURCE, 'authorization_servers': [issuer]},
                        as_metadata=metadata(issuer=issuer,
                            authorization_endpoint='https://auth.example/authorize',
                            token_endpoint='https://auth.example/token'))
    client.mapping['https://auth.example/.well-known/oauth-authorization-server'] = reply(metadata(issuer=issuer))
    result = await discover_connection('example', managed[1], client=client)
    assert result.descriptor.issuer == issuer
    assert client.calls[-1][0] == 'https://auth.example/.well-known/oauth-authorization-server'
