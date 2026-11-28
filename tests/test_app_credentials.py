"""Apps credentials use disposable stores; never access the owner's keyring."""
import pytest
from dream.core import app_credentials as credentials


def test_envelope_binds_exact_endpoint_and_source(tmp_path):
    binding = credentials.binding(tmp_path / 'mcp.json', {'connection_id': 'a'*32, 'transport': 'http', 'url': 'https://example.invalid/a'})
    envelope = credentials.envelope(binding, 'b'*32, {'kind': 'bearer', 'value': 'private'})
    assert credentials.headers(envelope, binding, 'b'*32) == {'Authorization': 'Bearer private'}
    for change in ({'url': 'https://example.invalid/b'}, {'connection_id': 'c'*32}, {'transport': 'sse'}):
        with pytest.raises(credentials.CredentialError):
            credentials.headers(envelope, binding | change, 'b'*32)
    with pytest.raises(credentials.CredentialError):
        credentials.headers(envelope, binding | {'namespace': 'foreign'}, 'b'*32)


@pytest.mark.parametrize('value', [{'kind':'bearer','value':'a\nb'}, {'kind':'header','name':'Host','value':'x'}, {'kind':'header','name':'X-Key','value':''}])
def test_invalid_secret_is_refused(value, tmp_path):
    with pytest.raises(credentials.CredentialError):
        credentials.envelope({}, 'a'*32, value)


@pytest.mark.asyncio
async def test_keyring_exchange_timeout_kills_owned_helper_without_keyring(monkeypatch,tmp_path):
    import asyncio, sys
    helper = tmp_path / 'fake_helper.py'
    helper.write_text('import time\ntime.sleep(30)\n')
    original = asyncio.create_subprocess_exec
    processes = []
    async def spawn(*args,**kwargs):
        process = await original(sys.executable,'-I',str(helper),**kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(credentials.asyncio,'create_subprocess_exec',spawn)
    monkeypatch.setattr(credentials,'TIMEOUT',.15)
    bound = {'namespace':'a'*64,'connection_id':'b'*32}
    with pytest.raises(credentials.CredentialError,match='timed out'):
        await credentials.KeyringStore().write(bound,'c'*32,{})
    assert len(processes) == 1 and processes[0].returncode is not None


@pytest.mark.asyncio
async def test_keyring_exchange_cancel_reaps_without_delayed_write(monkeypatch,tmp_path):
    import asyncio, sys
    marker = tmp_path / 'late'
    helper = tmp_path / 'fake_helper.py'
    helper.write_text(f'import time\nfrom pathlib import Path\ntime.sleep(1)\nPath({str(marker)!r}).write_text("late")\n')
    original = asyncio.create_subprocess_exec
    started = asyncio.Event()
    processes = []
    async def spawn(*args,**kwargs):
        process = await original(sys.executable,'-I',str(helper),**kwargs)
        processes.append(process)
        started.set()
        return process
    monkeypatch.setattr(credentials.asyncio,'create_subprocess_exec',spawn)
    task = asyncio.create_task(credentials.KeyringStore().write({'namespace':'a'*64,'connection_id':'b'*32},'c'*32,{}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].returncode is not None and not marker.exists()


def test_helper_service_backend_and_immutable_entries_are_separate(monkeypatch,capsys):
    import io, json, sys
    from types import SimpleNamespace
    entries = {}
    calls = []
    backend = type('FakeSecretService',(),{'__module__':'keyring.backends.SecretService'})()
    def get(service,key):
        calls.append(('get',service,key))
        return entries.get(key)
    def put(service,key,value):
        calls.append(('put',service,key))
        entries[key] = value
    ring = SimpleNamespace(get_keyring=lambda:backend,get_password=get,set_password=put)
    monkeypatch.setitem(sys.modules,'keyring',ring)
    request = {'op':'write','key':'v1:'+'a'*64+':'+'b'*32+':'+'c'*32,'value':{'test':1}}
    def run():
        monkeypatch.setattr(sys,'stdin',SimpleNamespace(buffer=io.BytesIO(json.dumps(request).encode())))
        return credentials._main()
    assert run() == 0
    assert run() == 1
    assert len([c for c in calls if c[0]=='put']) == 1
    assert all(c[1] == 'dream-apps' for c in calls)
    ring.get_keyring = lambda: type('Plaintext',(),{'__module__':'keyrings.alt.file'})()
    assert run() == 1
    capsys.readouterr()


@pytest.mark.asyncio
async def test_keyring_process_capacity_and_queue_are_bounded(monkeypatch):
    import asyncio
    entered = 0
    release = asyncio.Event()
    async def exchange(request):
        nonlocal entered
        entered += 1
        await release.wait()
    monkeypatch.setattr(credentials,'_exchange',exchange)
    store = credentials.KeyringStore()
    bound = {'namespace':'a'*64,'connection_id':'b'*32}
    tasks = [asyncio.create_task(store.delete(bound,'c'*32)) for _ in range(20)]
    for _ in range(30):
        if entered == 4:
            break
        await asyncio.sleep(.002)
    assert entered == 4
    with pytest.raises(credentials.CredentialError,match='capacity'):
        await store.delete(bound,'c'*32)
    release.set()
    await asyncio.gather(*tasks)
    assert entered == 20
