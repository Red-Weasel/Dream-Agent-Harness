"""Pre-session Settings edits isolated files; it cannot start models or agents."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dream.core import settings, profiles, moe
from dream.gui.settings_app import SettingsServer, publish_address, clear_address


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    previous = settings.workspace()
    monkeypatch.setattr(profiles,'settings_path',lambda:tmp_path/'runtime.json')
    monkeypatch.setattr(settings,'settings_path',lambda:tmp_path/'runtime.json')
    monkeypatch.setattr(moe,'CONFIG_PATH',tmp_path/'moe.json')
    from dream.gui import settings_panel
    monkeypatch.setattr(settings_panel,'settings_path',lambda:tmp_path/'runtime.json')
    def forbidden():
        pytest.fail('Settings before a conversation must not probe the engine')
    monkeypatch.setattr(settings_panel,'engine_layout',forbidden)
    monkeypatch.setenv('DREAM_DESKTOP_SESSION_FILE',str(tmp_path/'owner-session.json'))
    monkeypatch.delenv('DREAM_PROFILE',raising=False)
    yield tmp_path
    settings.set_workspace(previous)


@pytest.mark.asyncio
async def test_settings_authenticated_view_save_and_launch_refusal(isolated):
    server=SettingsServer(isolated)
    assert server._on_prompt is None and server._on_control is None
    assert server._discovery.path is None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://127.0.0.1') as client:
        headers={'x-dream-token':server.token}
        assert (await client.post('/api/control',json={'action':'settings_get'})).status_code==401
        result=await client.post('/api/control',headers=headers,json={'action':'settings_get'})
        assert result.status_code==200 and result.json()['result']['session_active'] is False
        identity = result.json()['result']
        result=await client.post('/api/control',headers=headers,json={'action':'settings_save','key':'behaviour.vitals','value':False,
            'expected_workspace': identity['workspace'], 'expected_session_id': identity['session_id']})
        assert result.status_code==200
        assert settings.read_global()['behaviour']['vitals'] is False
        before=(isolated/'runtime.json').read_bytes()
        for action in ('bench_start','council_work','login','login_start','profile','interrupt'):
            response=await client.post('/api/control',headers=headers,json={'action':action})
            assert response.status_code==400
        for route in ('/api/prompt','/api/dream-agents','/api/deepsleep','/api/deepsleep/control','/api/prompt-optimizer'):
            assert (await client.post(route,headers=headers,json={})).status_code==404
        assert (isolated/'runtime.json').read_bytes()==before
        assert (await client.get('/api/runtime',headers=headers)).json()['available'] is False
        assert (await client.get('/api/session',headers=headers)).json()['session_id'] is None
        assert (await client.post('/api/control',headers={**headers,'origin':'https://other.invalid'},json={'action':'settings_get'})).status_code==403
        assert (await client.post('/api/control',headers=headers,content='x'*32769)).status_code==413
        for payload in ([],{'action':'settings_save','key':'behaviour.vitals'},
                        {'action':'settings_get','unexpected':True},
                        {'action':'settings_save','key':'behaviour.vitals','value':'not-a-boolean'}):
            assert (await client.post('/api/control',headers=headers,json=payload)).status_code==400
        assert (isolated/'runtime.json').read_bytes()==before
    await server.stop()
    assert not (isolated/'owner-session.json').exists()


def test_address_private_atomic_and_only_owned_cleanup(tmp_path):
    server=SimpleNamespace(url='http://127.0.0.1:1234/#token=secret',token='secret')
    path=tmp_path/'address.json'
    result=publish_address(path,server)
    assert result=={'url':'http://127.0.0.1:1234','token':'secret','pid':os.getpid()}
    assert path.stat().st_mode & 0o777==0o600
    with pytest.raises(FileExistsError):
        publish_address(path,server)
    clear_address(path,{**result,'pid':-1})
    assert path.exists()
    clear_address(path,result)
    assert not path.exists()
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError,match='private'):
        publish_address(path,server)


def test_owned_settings_process_publishes_private_address_and_stops_on_sigterm(isolated):
    import subprocess
    import sys
    import time
    import urllib.request
    address=isolated/'settings-address.json'
    child=subprocess.Popen([sys.executable,'-m','dream.gui.settings_app','--address',str(address),
                            '--workspace',str(isolated)],stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,
                           cwd=Path(__file__).resolve().parents[1])
    try:
        deadline=time.monotonic()+10
        while not address.exists() and child.poll() is None and time.monotonic()<deadline:
            time.sleep(.02)
        assert address.exists(), child.stderr.read().decode() if child.poll() is not None else 'Settings startup timed out'
        info=json.loads(address.read_text())
        assert info['pid']==child.pid and address.stat().st_mode & 0o777==0o600
        request=urllib.request.Request(info['url']+'/api/runtime',headers={'x-dream-token':info['token']})
        with urllib.request.urlopen(request,timeout=2) as response:
            assert json.load(response)['available'] is False
        assert not (isolated/'owner-session.json').exists()
        child.terminate()
        child.wait(timeout=8)
        assert child.returncode==0 and not address.exists()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3)
        child.stderr.close()
