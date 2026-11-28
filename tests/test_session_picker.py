"""Real local store and browser session selection, without a provider request."""
import asyncio
from pathlib import Path

import pytest
from playwright.async_api import expect

from dream.core.backends.base import Event
from dream.memory.project import project_key
from dream.tui.app import App
from test_desktop_chat import chat as _chat
from test_session_recovery import engine as _engine, saved

chat = _chat
engine = _engine


@pytest.fixture
async def picker(chat, engine, monkeypatch):
    server, page, prompts, _ = chat
    app = App(provider='openai', model='fixture', workspace=engine.workspace)
    app.engine = engine
    app._accepting_input = True
    app.bus = server.bus
    calls = []
    monkeypatch.setattr(app, '_render_event', server.bus.publish)
    server._session['session_id'] = engine.session_id
    server._session['workspace'] = str(engine.workspace)
    async def control(payload):
        if payload.get('action') != 'session_recovery':
            return {}
        calls.append(payload)
        return await app._runtime_control(payload)
    server._on_control = control
    server.bus.publish(Event('hello', dict(server._session)))
    await page.wait_for_function('(sid) => window.DREAM_SESSION?.session_id === sid', arg=engine.session_id)
    return server, page, prompts, calls, app, engine


async def open_picker(page, command='/resume'):
    await page.locator('#input').fill(command)
    await page.keyboard.press('Escape')
    await page.locator('#send').click()
    await expect(page.locator('#session-picker')).to_be_visible()
    await expect(page.locator('.sp-status')).not_to_have_text('Reading saved conversations…')


async def test_picker_empty_close_focus_and_no_transcript_catalog(picker):
    server, page, prompts, calls, _, engine = picker
    await open_picker(page)
    await expect(page.locator('.sp-status')).to_have_text('No saved sessions in this repository.')
    await expect(page.get_by_role('button', name='Resume conversation', exact=True)).to_be_disabled()
    await expect(page.get_by_role('searchbox')).to_be_focused()
    await page.keyboard.press('Escape')
    await expect(page.locator('#session-picker')).not_to_be_visible()
    assert not prompts and len(calls) == 1
    assert server.bus.conversation.snapshot()['events'] == []


async def test_picker_search_arrows_enter_restores_and_reloads_saved_chat(picker):
    server, page, prompts, calls, _, engine = picker
    saved(engine, 'prior-a')
    saved(engine, 'prior-b')
    engine.store.add_turn('prior-b', 'assistant', 'Newest saved answer')
    saved(engine, 'foreign', project='another-repo')
    server.bus.publish(Event('user', 'Old current feed'))
    await open_picker(page)
    await expect(page.locator('.sp-row')).to_have_count(2)
    await expect(page.locator('#session-picker [role=option][aria-selected=true]')).to_contain_text('prior-b')
    assert len(calls) == 1 and not prompts
    await page.keyboard.press('ArrowDown')
    await expect(page.locator('#session-picker [role=option][aria-selected=true]')).to_contain_text('prior-a')
    await page.get_by_role('searchbox').fill('prior-b')
    await expect(page.locator('.sp-row')).to_have_count(1)
    await page.keyboard.press('Enter')
    await expect(page.locator('#session-picker')).not_to_be_visible()
    await expect(page.locator('#stream')).to_contain_text('Newest saved answer')
    await expect(page.locator('#stream')).not_to_contain_text('Old current feed')
    await expect(page.locator('#stat')).to_have_text('Ready')
    assert await page.evaluate('working') is False
    await page.reload()
    await expect(page.locator('#stream')).to_contain_text('Newest saved answer')
    await expect(page.locator('#stat')).to_have_text('Ready')
    assert not prompts and len(calls) == 2
    assert calls[-1]['argument'] == 'prior-b'
    assert 'Saved conversations in this workspace' not in str(server.bus.conversation.snapshot())


async def test_picker_filters_background_search_empty_and_captures(picker):
    _, page, prompts, _, _, engine = picker
    saved(engine, 'a-real-conversation')
    engine.store.start_session('background', title='Linked task', project=project_key(engine.workspace))
    engine.store.add_turn('background', 'user', 'External link', tool_name='dream:linked')
    await open_picker(page, '/sessions')
    await expect(page.locator('.sp-row')).to_have_count(1)
    await page.get_by_label('Include background sessions').check()
    await expect(page.locator('.sp-row')).to_have_count(2)
    await page.get_by_role('searchbox').fill('not-present')
    await expect(page.locator('.sp-status')).to_have_text('No conversations match these filters.')
    await page.get_by_role('searchbox').fill('')
    out = Path('artifacts/dream354-session-picker')
    out.mkdir(parents=True, exist_ok=True)
    for width in (1440,390):
        await page.set_viewport_size({'width':width,'height':960})
        await page.screenshot(path=str(out/f'picker-{width}.png'))
        assert await page.locator('#session-picker').evaluate('(el)=>el.scrollWidth<=el.clientWidth')
    assert not prompts


async def test_picker_busy_refusal_preserves_selection_and_history(picker, monkeypatch):
    server, page, prompts, calls, app, engine=picker
    saved(engine)
    await open_picker(page)
    def busy(**kwargs):
        raise ValueError('Wait for the current turn and queued work to finish.')
    monkeypatch.setattr(app,'_context_idle',busy)
    await page.get_by_role('button',name='Resume conversation',exact=True).click()
    await expect(page.locator('.sp-status')).to_contain_text('Wait for the current turn')
    await expect(page.locator('#session-picker')).to_be_visible()
    assert len(engine.backend.messages)==1 and not prompts
    assert not server.bus.conversation.snapshot()['events']


async def test_picker_closed_or_changed_session_ignores_slow_read(picker):
    server,page,prompts,calls,_,engine=picker
    gate=asyncio.Event()
    async def delayed(route):
        await gate.wait()
        try:
            await route.fulfill(json={'ok':True,'result':{'notices':[],'sessions':[{'id':'stale','title':'Stale session'}]}})
        except Exception:
            pass  # request is intentionally aborted when the dialog closes
    await page.route('**/api/prompt',delayed)
    await page.locator('#input').fill('/resume')
    await page.locator('#send').click()
    await expect(page.locator('#session-picker')).to_be_visible()
    server.bus.publish(Event('hello',{'session_id':'changed','workspace':'Another repository'}))
    await expect(page.locator('#session-picker')).not_to_be_visible()
    gate.set()
    await page.wait_for_timeout(80)
    assert await page.locator('.sp-row').count()==0
    assert not prompts and not calls


async def test_picker_refuses_old_host_with_resume_but_no_picker_capability(picker):
    _,page,prompts,calls,_,_=picker
    await page.route('**/api/commands',lambda route:route.fulfill(json={'commands':[{'name':'resume','kind':'command'}]}))
    await page.locator('#input').fill('/resume')
    await page.locator('#send').click()
    await expect(page.locator('#stream')).to_contain_text('Restart Dream normally')
    await expect(page.locator('#input')).to_have_value('/resume')
    assert not calls and not prompts
    await expect(page.locator('#session-picker')).not_to_be_visible()


async def test_picker_failed_read_can_refresh_without_resuming(picker):
    _,page,prompts,calls,_,engine=picker
    saved(engine)
    await page.route('**/api/prompt',lambda route:route.fulfill(status=503,json={'error':'Saved sessions unavailable'}))
    await open_picker(page)
    await expect(page.locator('.sp-status')).to_contain_text('Saved sessions unavailable')
    await page.unroute('**/api/prompt')
    await page.get_by_role('button',name='Refresh',exact=True).click()
    await expect(page.locator('.sp-row')).to_have_count(1)
    assert not prompts and len(calls)==1
    assert len(engine.backend.messages)==1


async def test_resume_into_another_native_model_restores_display_without_sending(picker):
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    server, page, prompts, calls, app, engine = picker
    saved(engine, 'different-model-source')
    target = CliAgentBackend(adapter_for('codex'), system_prompt='Runtime.',
        cwd=str(engine.workspace), model='another-native-model')
    target._session_id = 'keep-native-session'
    engine.backend = target
    engine.model = 'another-native-model'
    await open_picker(page)
    await expect(page.locator('#session-picker .sp-bounds')).to_contain_text('Uses your selected model')
    await page.get_by_role('button', name='Resume conversation', exact=True).click()
    await expect(page.get_by_role('dialog', name='Resume a conversation')).to_be_hidden()
    assert engine._pending_handoff is not None
    assert engine.model == 'another-native-model' and target._session_id == 'keep-native-session'
    assert target._proc is None and not prompts
    assert calls[-1]['operation'] == 'resume'
    await expect(page.locator('#stream')).to_contain_text('Build this and preserve the files.')
