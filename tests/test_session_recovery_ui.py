"""Model-free recovery routes and real Chat composer journeys."""
from pathlib import Path

import httpx
import pytest
from playwright.async_api import expect

from dream.core.backends.base import Event
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from test_desktop_chat import chat as _chat

chat = _chat


@pytest.mark.asyncio
async def test_recovery_http_auth_origin_session_validation_and_no_enqueue():
    calls, prompts = [], []
    async def control(payload):
        calls.append(payload)
        return {'notices': ['Recovered locally.']}
    server = StudioServer(EventBus(), on_control=control, on_prompt=prompts.append,
                          session={'session_id':'current'})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        headers = {'x-dream-token':server.token}
        base = {'prompt':'/compact','session_id':'current','attachments':[]}
        assert (await client.post('/api/prompt',json=base)).status_code == 401
        assert (await client.post('/api/prompt',headers={**headers,'origin':'https://other.invalid'},json=base)).status_code == 403
        for changes, expected in [({'session_id':'stale'},409), ({'session_id':None},409),
                                  ({'attachments':['file']},400), ({'attachments':{}},400),
                                  ({'delivery':'steer'},400), ({'prompt':'/compact please'},400),
                                  ({'prompt':'/sessions extra'},400), ({'prompt':'/resume a b'},400),
                                  ({'other':True},400)]:
            response = await client.post('/api/prompt',headers=headers,json={**base,**changes})
            assert response.status_code == expected
        assert calls == [] and prompts == []
        for text, operation, argument in [('/compact','compact',''),('/sessions','sessions',''),
                                          ('/resume','resume',''),('/resume list','resume','list'),
                                          ('/resume latest','resume','latest'),('/resume old-id','resume','old-id')]:
            response = await client.post('/api/prompt',headers=headers,json={**base,'prompt':text})
            assert response.status_code == 200
            assert response.json() == {'ok':True,'command':operation,'result':{'notices':['Recovered locally.']}}
            assert calls[-1] == {'action':'session_recovery','operation':operation,'argument':argument,'session_id':'current'}
        assert len(calls) == 6 and prompts == []
        server._on_prompt = None
        assert (await client.post('/api/prompt',headers=headers,json=base)).status_code == 200
        server._on_control = None
        assert (await client.post('/api/prompt',headers=headers,json=base)).status_code == 503
    await server.stop()


@pytest.fixture
async def recovery_chat(chat):
    server, page, prompts, _ = chat
    calls, refuse = [], []
    async def control(payload):
        if payload.get('action') != 'session_recovery':
            return {}
        calls.append(payload)
        if refuse:
            raise ValueError(refuse[0])
        operation = payload['operation']
        if operation in {'sessions','resume'} and payload['argument'] in {'','list'}:
            result = {'notices':[],
                      'sessions':[{'id':'previous-chat','title':'Earlier fixture work','turn_count':6}]}
        else:
            result = {'notices':['Conversation compacted locally.' if operation == 'compact' else 'Saved conversation restored.']}
        for notice in result['notices']:
            server.bus.publish(Event('system', notice))
        return result
    server._on_control = control
    return server,page,prompts,calls,refuse


async def test_chat_recovery_discovery_and_compact_resume_without_model(recovery_chat):
    server,page,prompts,calls,_ = recovery_chat
    commands = await page.evaluate("async () => (await (await fetch('/api/commands',{headers:{'X-Dream-Token':TOKEN}})).json()).commands")
    for name in ('compact','sessions','resume'):
        assert any(c['name'] == name and c['insert'].startswith('/'+name) for c in commands)
    for command, notice in [('/compact','Conversation compacted locally.'),('/resume previous-chat','Saved conversation restored.')]:
        before = len(calls)
        await page.locator('#input').fill(command)
        await page.keyboard.press('Escape')  # Dismiss completion before submitting the complete command.
        await page.keyboard.press('Enter')
        await expect(page.locator('#input')).to_have_value('')
        await expect(page.locator('#stream')).to_contain_text(notice)
        assert len(calls) == before+1
        await expect(page.locator('#stat')).to_have_text('Ready')
        assert await page.evaluate('working') is False
    assert prompts == []
    assert await page.locator('#stream .you').count() == 0


async def test_old_host_cannot_receive_recovery_as_a_model_prompt(recovery_chat):
    server, page, prompts, calls, _ = recovery_chat
    await page.route('**/api/commands', lambda route: route.fulfill(json={'commands': []}))
    await page.locator('#input').fill('/compact')
    await page.keyboard.press('Escape')
    await page.keyboard.press('Enter')
    await expect(page.locator('#stream')).to_contain_text('needs a normal restart')
    await expect(page.locator('#input')).to_have_value('/compact')
    assert not calls and not prompts
    await page.set_viewport_size({'width':1440,'height':960})
    output=Path('artifacts/dream-session-recovery-review-20261020')
    output.mkdir(parents=True,exist_ok=True)
    await page.screenshot(path=str(output/'chat-recovery.png'))


async def test_chat_recovery_refusal_and_transport_keep_draft(recovery_chat):
    _,page,prompts,calls,refuse = recovery_chat
    refuse.append('Wait for the active turn to finish before compacting.')
    await page.locator('#input').fill('/compact')
    await page.locator('#send').click()
    await expect(page.locator('#stream')).to_contain_text('Wait for the active turn')
    await expect(page.locator('#input')).to_have_value('/compact')
    assert await page.evaluate('working') is False and not prompts and len(calls)==1
    await page.route('**/api/prompt',lambda route:route.abort('failed'))
    await page.locator('#send').click()
    await expect(page.locator('#stream')).to_contain_text('Recovery outcome is unknown')
    await expect(page.locator('#input')).to_have_value('/compact')
    assert await page.evaluate('working') is False and len(calls)==1


async def test_chat_recovery_rejects_unconfirmed_success_without_losing_draft(recovery_chat):
    _,page,prompts,calls,_=recovery_chat
    await page.route('**/api/prompt',lambda route:route.fulfill(json={'ok':True}))
    await page.locator('#input').fill('/resume latest')
    await page.locator('#send').click()
    await expect(page.locator('#stream')).to_contain_text('did not confirm recovery')
    await expect(page.locator('#input')).to_have_value('/resume latest')
    assert await page.evaluate('working') is False and not prompts and not calls
