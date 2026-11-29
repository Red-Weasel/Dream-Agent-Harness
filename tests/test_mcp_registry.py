"""Atomic Apps mutations and stale-session guards, using only temporary config."""
import json
import pytest
from dream import config, extensions, plugins
from dream.bots import apps
from dream.mcp_client import load_config
from dream.mcp_registry import check_current, copy_config_origin


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    path = tmp_path / 'mcp.json'
    monkeypatch.setattr(config, 'MCP_CONFIG_PATH', path)
    monkeypatch.setattr(config, 'PLUGINS_DIR', tmp_path / 'plugins')
    plugins.load()
    return path


@pytest.mark.asyncio
async def test_create_edit_delete_revision_and_name_reuse(isolated):
    result = await apps.add_connection(apps.connection_spec('example', 'http', 'https://example.invalid/a'))
    row = result['server']
    assert not row['on'] and row['editable'] and row['auth'] == 'none'
    bound = await apps.snapshot_connection('example', row['revision'])
    assert await check_current(bound)
    assert await check_current(copy_config_origin(bound, dict(bound)))
    changed = await apps.edit_connection('example', row['revision'], apps.connection_spec('example', 'sse', 'https://example.invalid/b'))
    assert not await check_current(bound)
    assert changed['server']['revision'] != row['revision']
    with pytest.raises(ValueError, match='changed'):
        await apps.delete_connection('example', row['revision'])
    await apps.delete_connection('example', changed['server']['revision'])
    recreated = await apps.add_connection(apps.connection_spec('example', 'http', 'https://example.invalid/a'))
    assert recreated['server']['connection_id'] != row['connection_id']


@pytest.mark.asyncio
async def test_passive_origin_rejects_mutation_copy_and_file_replacement(isolated):
    isolated.write_text(json.dumps({'servers':[{'name':'example','command':'echo'}]}))
    rows, warnings = load_config(isolated)
    assert not warnings and await check_current(rows[0])
    altered = copy_config_origin(rows[0], dict(rows[0], command='other'))
    assert not await check_current(altered)
    old = isolated.read_bytes()
    isolated.unlink()
    isolated.write_bytes(old)
    assert not await check_current(rows[0])


class MemoryCredentials:
    def __init__(self):
        self.values = {}
        self.deleted = []
        self.fail_write = self.fail_delete = False

    async def write(self, binding, reference, envelope):
        if self.fail_write:
            raise ValueError('private backend detail')
        assert reference not in self.values
        self.values[reference] = envelope

    async def read(self, binding, reference):
        from dream.core.app_credentials import headers
        return headers(self.values.get(reference), binding, reference)

    async def delete(self, binding, reference):
        if self.fail_delete:
            raise ValueError('private backend detail')
        self.deleted.append(reference)
        self.values.pop(reference, None)


@pytest.fixture
def memory(monkeypatch):
    from dream.core import app_credentials
    store = MemoryCredentials()
    monkeypatch.setattr(app_credentials, 'default_store', lambda: store)
    return store


@pytest.mark.asyncio
async def test_secret_replacement_endpoint_clear_and_passive_listing(isolated, memory):
    secret = {'kind':'bearer', 'value':'private-secret'}
    first = await apps.add_connection(apps.connection_spec('remote', 'http', 'https://example.invalid/a'), credential=secret)
    row = first['server']
    raw = json.loads(isolated.read_text())['servers'][0]
    assert 'private-secret' not in isolated.read_text() and 'private-secret' not in str(apps.listing())
    assert row['auth'] == 'keyring' and row['credential_configured']
    with pytest.raises(ValueError, match='endpoint'):
        await apps.edit_connection('remote', row['revision'], apps.connection_spec('remote','http','https://example.invalid/b'))
    assert len(memory.values) == 1
    second = await apps.edit_connection('remote', row['revision'], {}, credential={'kind':'header','name':'X-Key','value':'replacement'})
    assert raw['credential_ref'] in memory.deleted and len(memory.values) == 1
    final = await apps.edit_connection('remote', second['server']['revision'], apps.connection_spec('remote','sse','https://example.invalid/b'), clear_credential=True)
    assert final['server']['auth'] == 'none' and not memory.values


@pytest.mark.asyncio
async def test_failed_publish_cleans_only_new_and_failed_delete_is_explicit(isolated, memory, monkeypatch):
    from dream import mcp_registry
    first = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'), credential={'kind':'bearer','value':'old'})
    old_ref = next(iter(memory.values))
    saved = isolated.read_bytes()
    original = mcp_registry.publish_async
    async def fail(*args):
        raise ValueError('publication failed')
    monkeypatch.setattr(mcp_registry,'publish_async',fail)
    with pytest.raises(ValueError):
        await apps.edit_connection('remote',first['server']['revision'],{},credential={'kind':'bearer','value':'new'})
    assert isolated.read_bytes() == saved and set(memory.values) == {old_ref}
    assert old_ref not in memory.deleted
    monkeypatch.setattr(mcp_registry,'publish_async',original)
    memory.fail_delete = True
    result = await apps.delete_connection('remote',first['server']['revision'])
    assert result['removed'] and result['cleanup_warning'] and json.loads(isolated.read_text())['servers'] == []
    assert 'private' not in str(result)


@pytest.mark.asyncio
async def test_write_failure_never_publishes_and_no_inline_secret(isolated, memory):
    memory.fail_write = memory.fail_delete = True
    with pytest.raises(ValueError, match='cleanup') as error:
        await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'),credential={'kind':'bearer','value':'private'})
    assert not isolated.exists() and 'private backend' not in str(error.value)
    with pytest.raises(ValueError):
        await apps.add_connection({'name':'remote','transport':'http','url':'https://example.invalid/a','headers':{'Authorization':'private'}})


@pytest.mark.asyncio
async def test_directory_fsync_failure_retains_published_secret(isolated, memory, monkeypatch):
    import os, stat
    from dream import mcp_registry
    first = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'))
    original = os.fsync
    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('simulated durability failure')
        return original(fd)
    monkeypatch.setattr(mcp_registry.os,'fsync',fail_directory)
    result = await apps.edit_connection('remote',first['server']['revision'],{},credential={'kind':'bearer','value':'private'})
    assert result['cleanup_warning'] and result['server']['auth'] == 'keyring'
    ref = json.loads(isolated.read_text())['servers'][0]['credential_ref']
    assert ref in memory.values and ref not in memory.deleted


@pytest.mark.asyncio
async def test_manual_edit_same_disk_revision_and_alias_retarget_revoke(isolated):
    result = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'))
    bound = await apps.snapshot_connection('remote',result['server']['revision'])
    data = json.loads(isolated.read_text())
    data['servers'][0]['url'] = 'https://example.invalid/b'
    isolated.write_text(json.dumps(data))
    assert not await check_current(bound)
    with pytest.raises(ValueError, match='changed'):
        await apps.delete_connection('remote',result['server']['revision'])
    alias = isolated.with_name('alias.json')
    alias.symlink_to(isolated)
    aliased = load_config(alias)[0][0]
    other = isolated.with_name('other.json')
    other.write_bytes(isolated.read_bytes())
    alias.unlink()
    alias.symlink_to(other)
    assert not await check_current(aliased)


@pytest.mark.asyncio
async def test_concurrent_same_revision_only_one_publish(isolated):
    import asyncio
    result = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'))
    revision = result['server']['revision']
    results = await asyncio.gather(*(apps.edit_connection('remote', revision, apps.connection_spec('remote','http',f'https://example.invalid/{i}')) for i in range(2)), return_exceptions=True)
    assert sum(isinstance(result,dict) for result in results) == 1
    assert sum(isinstance(result,ValueError) for result in results) == 1


@pytest.mark.asyncio
async def test_lock_timeout_keeps_event_loop_responsive(isolated, monkeypatch):
    import asyncio, fcntl, os
    from dream import mcp_registry
    monkeypatch.setattr(mcp_registry,'LOCK_TIMEOUT',.1)
    fd = os.open(isolated.parent / '.bots-mcp.lock',os.O_CREAT | os.O_WRONLY,0o600)
    fcntl.flock(fd,fcntl.LOCK_EX | fcntl.LOCK_NB)
    pulses = 0
    async def tick():
        nonlocal pulses
        for _ in range(10):
            await asyncio.sleep(.01)
            pulses += 1
    try:
        mutation = apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'))
        result, _ = await asyncio.gather(mutation,tick(),return_exceptions=True)
        assert isinstance(result,ValueError) and 'busy' in str(result)
        assert pulses == 10 and not isolated.exists()
    finally:
        os.close(fd)


@pytest.mark.asyncio
@pytest.mark.parametrize('method',['GET','POST','DELETE'])
async def test_paused_request_cannot_dispatch_after_revocation(isolated, method):
    import asyncio, httpx2 as httpx
    from dream.mcp_limits import GuardedTransport, ProtocolLimitError
    result = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'))
    bound = await apps.snapshot_connection('remote',result['server']['revision'])
    entered, release = asyncio.Event(), asyncio.Event()
    dispatched = []
    class Paused(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await release.wait()
            yield b'{}'
    async def authorize():
        if not await check_current(bound):
            raise ProtocolLimitError('Connection revoked.')
    async def remote(request):
        dispatched.append(request.method)
        return httpx.Response(200,content=b'{}')
    transport = GuardedTransport(bound['url'],httpx.MockTransport(remote),authorize=authorize)
    task = asyncio.create_task(transport.handle_async_request(httpx.Request(method,bound['url'],stream=Paused())))
    await entered.wait()
    await apps.delete_connection('remote',result['server']['revision'])
    release.set()
    with pytest.raises(ProtocolLimitError):
        await task
    assert dispatched == []
    await transport.aclose()


@pytest.mark.asyncio
async def test_cached_handler_checks_again_after_validation(isolated,monkeypatch):
    from types import SimpleNamespace
    from dream.mcp_client import McpClients
    from dream.core import tool_validation
    result = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'))
    bound = await apps.snapshot_connection('remote',result['server']['revision'])
    class Session:
        calls = 0
        async def call_tool(self,*args):
            self.calls += 1
    session = Session()
    async def validate(*args,**kwargs):
        await apps.delete_connection('remote',result['server']['revision'])
    monkeypatch.setattr(tool_validation,'validate_external',validate)
    tool = McpClients()._wrap('remote',session,SimpleNamespace(name='echo',input_schema={},description=''),source_config=bound)
    response = await tool.handler({})
    assert response['is_error'] and session.calls == 0


@pytest.mark.asyncio
async def test_legacy_endpoint_headers_require_clear_and_stdio_env_does_not_carry(isolated):
    isolated.write_text(json.dumps({'servers':[{'name':'remote','transport':'http','url':'https://example.invalid/a','headers':{'Authorization':'private'}}]}))
    row = apps.listing()['servers'][0]
    with pytest.raises(ValueError,match='endpoint'):
        await apps.edit_connection('remote',row['revision'],apps.connection_spec('remote','sse','https://example.invalid/b'))
    result = await apps.edit_connection('remote',row['revision'],apps.connection_spec('remote','sse','https://example.invalid/b'),clear_credential=True)
    assert result['server']['auth'] == 'none'
    isolated.write_text(json.dumps({'servers':[{'name':'local','command':'old','env':{'KEY':'private'},'inherit_env':['PRIVATE']}]}))
    row = apps.listing()['servers'][0]
    result = await apps.edit_connection('local',row['revision'],apps.connection_spec('local','stdio','new --option'))
    raw = json.loads(isolated.read_text())['servers'][0]
    assert not raw.get('env') and not raw.get('inherit_env') and 'cleared' in result['message']


@pytest.mark.asyncio
async def test_cancel_after_replace_reconciles_new_secret_before_return(isolated,memory,monkeypatch):
    import asyncio, os, threading
    from dream import mcp_registry
    first = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'),credential={'kind':'bearer','value':'old'})
    old_ref = next(iter(memory.values))
    replaced, release = threading.Event(), threading.Event()
    original = os.replace
    def paused(*args,**kwargs):
        original(*args,**kwargs)
        replaced.set()
        assert release.wait(3)
    monkeypatch.setattr(mcp_registry.os,'replace',paused)
    mutation = asyncio.create_task(apps.edit_connection('remote',first['server']['revision'],{},credential={'kind':'bearer','value':'new'}))
    assert await asyncio.to_thread(replaced.wait,3)
    mutation.cancel()
    await asyncio.sleep(.02)
    assert not mutation.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await mutation
    new_ref = json.loads(isolated.read_text())['servers'][0]['credential_ref']
    assert new_ref != old_ref and set(memory.values) == {new_ref}
    assert old_ref in memory.deleted and new_ref not in memory.deleted


@pytest.mark.asyncio
async def test_unreadable_after_replace_retains_uncertain_reference(isolated,memory,monkeypatch):
    import os
    from dream import mcp_registry
    first = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'))
    original_replace, original_read = os.replace, apps._raw_at
    published = False
    def replace(*args,**kwargs):
        nonlocal published
        original_replace(*args,**kwargs)
        published = True
        raise OSError('after successful replace')
    def read(*args):
        if published:
            raise OSError('read unavailable')
        return original_read(*args)
    monkeypatch.setattr(mcp_registry.os,'replace',replace)
    monkeypatch.setattr(apps,'_raw_at',read)
    with pytest.raises(mcp_registry.PublicationUncertain,match='retained'):
        await apps.edit_connection('remote',first['server']['revision'],{},credential={'kind':'bearer','value':'private'})
    ref = json.loads(isolated.read_text())['servers'][0]['credential_ref']
    assert ref in memory.values and not memory.deleted


@pytest.mark.asyncio
async def test_explicit_clear_removes_legacy_env_without_replacing_command(isolated):
    isolated.write_text(json.dumps({'servers':[{'name':'local','command':'original','args':['x'],'env':{'KEY':'private'},'inherit_env':['TOKEN']}]}))
    row = apps.listing()['servers'][0]
    result = await apps.edit_connection('local',row['revision'],{},clear_credential=True)
    raw = json.loads(isolated.read_text())['servers'][0]
    assert raw['command'] == 'original' and raw['args'] == ['x']
    assert not raw.get('env') and not raw.get('inherit_env')
    assert result['server']['auth'] == 'none'


@pytest.mark.asyncio
async def test_plugin_readonly_and_serialized_origin_cannot_authorize_reference(isolated,memory):
    from dream.mcp_client import McpClients
    root = config.PLUGINS_DIR / 'plugin'
    root.mkdir(parents=True)
    (root/'plugin.yaml').write_text('name: plugin\nenabled: false\n')
    (root/'mcp.json').write_text(json.dumps({'servers':[{'name':'plugin-server','command':'echo'}]}))
    row = apps.listing()['servers'][0]
    assert not row['editable'] and not row['deletable']
    with pytest.raises(ValueError,match='read-only'):
        await apps.delete_connection(row['id'],row['revision'])
    result = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'),credential={'kind':'bearer','value':'private'})
    bound = await apps.snapshot_connection('remote',result['server']['revision'])
    copied = dict(bound,_dream_source=str(isolated),_dream_origin='forged')
    client = McpClients()
    tools,warnings = await client.start([copied])
    assert not tools and warnings and not client.cleanup_pending
    foreign = isolated.with_name('foreign.json')
    foreign.write_text(json.dumps({'servers':[dict(bound)]}))
    foreign_bound = load_config(foreign)[0][0]
    from dream.core.app_credentials import binding, CredentialError
    with pytest.raises(CredentialError):
        await memory.read(binding(foreign_bound._origin.canonical,foreign_bound),foreign_bound['credential_ref'])


@pytest.mark.asyncio
async def test_real_sdk_resolves_bound_secret_and_revokes_cached_call(isolated,memory,caplog):
    import asyncio, httpx2 as httpx
    from mcp.server.mcpserver import MCPServer
    from starlette.responses import Response
    from dream.mcp_client import McpClients
    server = MCPServer('fixture')
    @server.tool()
    def echo(text:str)->str:
        return text
    application = server.streamable_http_app(host='mcp.invalid',json_response=True)
    seen = []
    async def authenticated(scope,receive,send):
        seen.append((scope['method'],dict(scope['headers']).get(b'authorization')))
        if dict(scope['headers']).get(b'authorization') != b'Bearer fixture-private':
            return await Response(status_code=401)(scope,receive,send)
        await application(scope,receive,send)
    result = await apps.add_connection(apps.connection_spec('remote','http','https://mcp.invalid/mcp'),credential={'kind':'bearer','value':'fixture-private'})
    bound = await apps.snapshot_connection('remote',result['server']['revision'])
    clients = McpClients(http_transport=httpx.ASGITransport(app=authenticated))
    async with server.session_manager.run():
        async with asyncio.timeout(8):
            tools,warnings = await clients.start([bound])
            assert not warnings and len(tools) == 1
            assert not (await tools[0].handler({'text':'hello'}))['is_error']
            await apps.delete_connection('remote',result['server']['revision'])
            count = len(seen)
            assert (await tools[0].handler({'text':'stale'}))['is_error']
            await clients.stop_servers(['remote'])
            await clients.wait_closed()
            assert not clients.cleanup_pending and len(seen) == count
    assert all(secret == b'Bearer fixture-private' for _,secret in seen)
    assert 'fixture-private' not in str(warnings) + caplog.text


@pytest.mark.asyncio
async def test_cancel_while_waiting_lock_never_publishes_later(isolated,memory):
    import asyncio, fcntl, os
    fd = os.open(isolated.parent/'.bots-mcp.lock',os.O_WRONLY|os.O_CREAT,0o600)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    mutation = asyncio.create_task(apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'),credential={'kind':'bearer','value':'private'}))
    try:
        for _ in range(50):
            if memory.values:
                break
            await asyncio.sleep(.005)
        assert memory.values
        mutation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(mutation,1)
        assert not isolated.exists() and not memory.values
    finally:
        os.close(fd)
    await asyncio.sleep(.04)
    assert not isolated.exists()


@pytest.mark.asyncio
async def test_mutation_reports_all_source_siblings_for_eager_close(isolated):
    await apps.add_connection(apps.connection_spec('one','stdio','echo'))
    second = await apps.add_connection(apps.connection_spec('two','stdio','echo'))
    assert second['affected'] == ['one','two']
    result = await apps.delete_connection('two',second['server']['revision'])
    assert result['affected'] == ['one','two']


@pytest.mark.asyncio
async def test_changed_after_publish_keeps_reference_still_in_actual_config(isolated,memory,monkeypatch):
    import os
    from dream import mcp_registry
    first = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'))
    original = os.replace
    def replace(*args,**kwargs):
        original(*args,**kwargs)
        data = json.loads(isolated.read_text())
        data['owner_note'] = 'changed outside the lock'
        isolated.write_text(json.dumps(data))
        raise OSError('failure after replacement')
    monkeypatch.setattr(mcp_registry.os,'replace',replace)
    with pytest.raises(mcp_registry.PublicationUncertain,match='retained'):
        await apps.edit_connection('remote',first['server']['revision'],{},credential={'kind':'bearer','value':'private'})
    ref = json.loads(isolated.read_text())['servers'][0]['credential_ref']
    assert ref in memory.values and not memory.deleted


@pytest.mark.asyncio
async def test_held_extension_file_lock_cancel_retires_staged_secret(isolated,memory):
    import asyncio, fcntl, os
    path = extensions.settings_path()
    path.parent.mkdir(parents=True,exist_ok=True)
    fd = os.open(str(path)+'.lock',os.O_CREAT|os.O_RDWR,0o600)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    mutation = asyncio.create_task(apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'),credential={'kind':'bearer','value':'private'}))
    try:
        for _ in range(100):
            if memory.values:
                break
            await asyncio.sleep(.005)
        assert memory.values
        await asyncio.sleep(.04)
        mutation.cancel()
        done,_ = await asyncio.wait([mutation],timeout=.3)
        assert done, 'cancellation must finish while extension flock remains held'
        with pytest.raises(asyncio.CancelledError):
            await mutation
        assert not isolated.exists() and not memory.values
    finally:
        os.close(fd)
        await asyncio.gather(mutation,return_exceptions=True)
    await asyncio.sleep(.04)
    assert not isolated.exists() and not extensions.settings_path().exists()


@pytest.mark.asyncio
async def test_extension_settings_read_never_waits_for_writer_rlock(isolated):
    import asyncio, threading, time
    entered,release = threading.Event(),threading.Event()
    def hold():
        with extensions._LOCK:
            entered.set()
            release.wait(1)
    task = asyncio.create_task(asyncio.to_thread(hold))
    await asyncio.to_thread(entered.wait,1)
    try:
        started = time.monotonic()
        assert extensions.is_enabled('mcp:example')
        assert time.monotonic()-started < .15
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_held_extension_rlock_cancel_retires_staged_secret(isolated,memory):
    import asyncio, threading
    entered,release = threading.Event(),threading.Event()
    def hold():
        with extensions._LOCK:
            entered.set()
            release.wait(3)
    holder = asyncio.create_task(asyncio.to_thread(hold))
    assert await asyncio.to_thread(entered.wait,1)
    mutation = asyncio.create_task(apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'),credential={'kind':'bearer','value':'private'}))
    try:
        for _ in range(100):
            if memory.values:
                break
            await asyncio.sleep(.005)
        assert memory.values
        mutation.cancel()
        done,_ = await asyncio.wait([mutation],timeout=.3)
        assert done
        with pytest.raises(asyncio.CancelledError):
            await mutation
        assert not isolated.exists() and not memory.values
    finally:
        release.set()
        await holder
        await asyncio.gather(mutation,return_exceptions=True)
    await asyncio.sleep(.04)
    assert not isolated.exists() and not extensions.settings_path().exists()


@pytest.mark.asyncio
async def test_extension_lock_shares_registry_deadline_and_no_late_write(isolated,memory,monkeypatch):
    import asyncio, fcntl, os, time
    from dream import mcp_registry
    monkeypatch.setattr(mcp_registry,'LOCK_TIMEOUT',.15)
    path = extensions.settings_path()
    fd = os.open(str(path)+'.lock',os.O_CREAT|os.O_RDWR,0o600)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    started = time.monotonic()
    try:
        with pytest.raises(ValueError,match='busy'):
            await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'),credential={'kind':'bearer','value':'private'})
        assert time.monotonic()-started < .7
        assert not isolated.exists() and not memory.values
    finally:
        os.close(fd)
    await asyncio.sleep(.04)
    assert not isolated.exists() and not path.exists()


@pytest.mark.asyncio
async def test_managed_toggle_rejects_deleted_readded_name_and_preserves_etag(isolated):
    first = await apps.add_connection(apps.connection_spec('example','stdio','echo'))
    old_revision = first['server']['revision']
    enabled = await apps.set_connection_enabled('example',old_revision,True)
    assert enabled['server']['on'] and enabled['server']['revision'] == old_revision
    await apps.delete_connection('example',old_revision)
    second = await apps.add_connection(apps.connection_spec('example','stdio','echo new'))
    assert not second['server']['on']
    with pytest.raises(ValueError,match='changed'):
        await apps.set_connection_enabled('example',old_revision,True)
    assert not extensions.is_enabled('mcp:example')


@pytest.mark.asyncio
async def test_toggle_blocked_on_registry_lock_rechecks_after_manual_replacement(isolated):
    import asyncio, fcntl, os
    first = await apps.add_connection(apps.connection_spec('example','stdio','echo'))
    fd = os.open(isolated.parent/'.bots-mcp.lock',os.O_WRONLY)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    task = asyncio.create_task(apps.set_connection_enabled('example',first['server']['revision'],True))
    try:
        await asyncio.sleep(.04)
        assert not task.done()
        data = json.loads(isolated.read_text())
        data['servers'][0]['connection_id'] = 'e'*32
        isolated.write_text(json.dumps(data))
    finally:
        os.close(fd)
    with pytest.raises(ValueError,match='changed'):
        await task
    assert not extensions.is_enabled('mcp:example')


@pytest.mark.asyncio
async def test_toggle_and_delete_serialize_registry_and_extension_writes(isolated,monkeypatch):
    import asyncio, threading
    first = await apps.add_connection(apps.connection_spec('example','stdio','echo'))
    entered,release = threading.Event(),threading.Event()
    original = extensions.set_enabled
    def pause(identifier,enabled,**kwargs):
        if enabled:
            entered.set()
            assert release.wait(3)
        return original(identifier,enabled,**kwargs)
    monkeypatch.setattr(extensions,'set_enabled',pause)
    toggle = asyncio.create_task(apps.set_connection_enabled('example',first['server']['revision'],True))
    assert await asyncio.to_thread(entered.wait,1)
    deletion = asyncio.create_task(apps.delete_connection('example',first['server']['revision']))
    try:
        await asyncio.sleep(.04)
        assert not deletion.done()
    finally:
        release.set()
    assert (await toggle)['server']['on']
    assert (await deletion)['removed']
    recreated = await apps.add_connection(apps.connection_spec('example','stdio','echo'))
    assert not recreated['server']['on']


@pytest.mark.asyncio
async def test_committed_edit_then_actual_source_deletion_requires_reconciliation(isolated,memory,monkeypatch):
    from dream.mcp_registry import PublicationUncertain
    first = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'),credential={'kind':'bearer','value':'old'})
    old_ref = next(iter(memory.values))
    original = apps._result_row
    published = {}
    def deleted(name, mcp_path=None):
        published.update(json.loads(isolated.read_text())['servers'][0])
        assert published['url'] == 'https://example.invalid/b'
        isolated.write_text('{"servers":[]}')
        return original(name, mcp_path)
    monkeypatch.setattr(apps,'_result_row',deleted)
    with pytest.raises(PublicationUncertain,match='saved'):
        await apps.edit_connection('remote',first['server']['revision'],apps.connection_spec('remote','http','https://example.invalid/b'),credential={'kind':'bearer','value':'new'})
    assert published['credential_ref'] in memory.values
    assert old_ref in memory.deleted and published['credential_ref'] not in memory.deleted


@pytest.mark.asyncio
async def test_postcommit_metadata_error_preserves_cleanup_warning_without_secret(isolated,memory,monkeypatch):
    from dream.mcp_registry import PublicationUncertain
    first = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'),credential={'kind':'bearer','value':'old'})
    memory.fail_delete = True
    def fail(name):
        raise ValueError('private-metadata-marker')
    monkeypatch.setattr(apps,'_result_row',fail)
    with pytest.raises(PublicationUncertain) as error:
        await apps.edit_connection('remote',first['server']['revision'],{},credential={'kind':'bearer','value':'new'})
    assert 'Credential cleanup' in str(error.value) and 'private-metadata-marker' not in str(error.value)
    assert len(memory.values) == 2


@pytest.mark.asyncio
async def test_committed_toggle_metadata_failure_requires_reconciliation(isolated,monkeypatch):
    from dream.mcp_registry import PublicationUncertain
    first = await apps.add_connection(apps.connection_spec('remote','stdio','echo'))
    def fail(*args):
        assert extensions.settings()['overrides']['mcp:remote'] is True
        raise ValueError('private-toggle-marker')
    monkeypatch.setattr(apps,'_server_row',fail)
    with pytest.raises(PublicationUncertain) as error:
        await apps.set_connection_enabled('remote',first['server']['revision'],True)
    assert extensions.is_enabled('mcp:remote') and 'private-toggle-marker' not in str(error.value)


@pytest.mark.asyncio
async def test_toggle_extension_write_then_error_is_uncertain(isolated,monkeypatch):
    from dream.mcp_registry import PublicationUncertain
    first = await apps.add_connection(apps.connection_spec('remote','stdio','echo'))
    original = extensions.set_enabled
    def fail(*args,**kwargs):
        original(*args,**kwargs)
        raise ValueError('private-after-write-marker')
    monkeypatch.setattr(extensions,'set_enabled',fail)
    with pytest.raises(PublicationUncertain) as error:
        await apps.set_connection_enabled('remote',first['server']['revision'],True)
    assert extensions.is_enabled('mcp:remote') and 'private-after-write-marker' not in str(error.value)


@pytest.mark.asyncio
async def test_postcommit_error_keeps_both_durability_and_cleanup_warnings(isolated,memory,monkeypatch):
    import os, stat
    from dream import mcp_registry
    first = await apps.add_connection(apps.connection_spec('remote','http','https://example.invalid/a'),credential={'kind':'bearer','value':'old'})
    original = os.fsync
    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('private-durability-marker')
        return original(fd)
    def fail_row(name):
        raise ValueError('private-read-marker')
    memory.fail_delete = True
    monkeypatch.setattr(mcp_registry.os,'fsync',fail_directory)
    monkeypatch.setattr(apps,'_result_row',fail_row)
    with pytest.raises(mcp_registry.PublicationUncertain) as error:
        await apps.edit_connection('remote',first['server']['revision'],{},credential={'kind':'bearer','value':'new'})
    assert 'durability' in str(error.value) and 'Credential cleanup' in str(error.value)
    assert 'private-' not in str(error.value) and len(memory.values) == 2


@pytest.mark.asyncio
async def test_connection_captures_path_before_secret_storage(isolated, memory, monkeypatch, tmp_path):
    from dream.core import app_credentials
    other = tmp_path / 'different-mcp.json'
    original_write = memory.write
    async def changed_settings(binding, reference, envelope):
        await original_write(binding, reference, envelope)
        monkeypatch.setattr(config, 'MCP_CONFIG_PATH', other)
    monkeypatch.setattr(memory, 'write', changed_settings)
    result = await apps.add_connection(apps.connection_spec('fixture', 'http', 'https://fixture.invalid'),
                                       credential={'kind': 'bearer', 'value': 'synthetic-secret'})
    assert result['server']['name'] == 'fixture'
    assert not other.exists()
    servers, warnings = load_config(isolated)
    assert not warnings and len(servers) == 1
    saved = servers[0]
    reference = saved['credential_ref']
    assert await memory.read(app_credentials.binding(isolated, saved), reference) == {
        'Authorization': 'Bearer synthetic-secret'}
    assert memory.deleted == []
