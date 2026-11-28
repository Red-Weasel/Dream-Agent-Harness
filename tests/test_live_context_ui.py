"""Lucid exposes only the active session's accepted context, never arbitrary paths."""
from types import SimpleNamespace

import httpx
import pytest
from playwright.async_api import expect

from dream.core.context_file import ContextFile
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.tui.app import App
from dream.tools.context import ToolContext
from test_cache_friendly_head import FakeEngine, backend
from test_context_file import conversation
from test_desktop_chat import chat  # noqa: F401


def live(tmp_path, session='chat-test'):
    b = backend(FakeEngine()); b.messages = conversation()
    b.apply_context_policy({'context_self_edit': True})
    b._context_file = ContextFile(tmp_path, session)
    b._context_file.publish(b.messages)
    app = App(provider='machx', workspace=tmp_path)
    app.engine = SimpleNamespace(backend=b, session_id=session, provider=b.provider, model=b.model,
        _tool_context=ToolContext(store=None,working=None,browser=None,session_id=session,workspace=tmp_path))
    return app, b


@pytest.mark.asyncio
async def test_live_view_requires_auth_origin_and_session_and_is_no_store(tmp_path):
    app, b = live(tmp_path)
    srv = StudioServer(EventBus(), on_control=app._runtime_control, session={'session_id': 'chat-test'})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app), base_url='http://127.0.0.1') as client:
        payload = {'action': 'context_self_edit_status', 'session_id': 'chat-test'}
        assert (await client.post('/api/control', json=payload)).status_code == 401
        headers = {'X-Dream-Token': srv.token}
        assert (await client.post('/api/control', json=payload, headers={**headers, 'Origin': 'https://elsewhere.test'})).status_code == 403
        before = b._context_file.path.stat().st_mtime_ns
        result = await client.post('/api/control', json={**payload, 'path': '/etc/passwd'}, headers=headers)
        assert result.status_code == 200 and result.headers['cache-control'] == 'no-store'
        assert result.json()['result']['text'] == b._context_file.path.read_text()
        assert result.json()['result']['path'] == str(b._context_file.path)
        assert b._context_file.path.stat().st_mtime_ns == before
        bad = await client.post('/api/control', json={**payload, 'session_id': 'another'}, headers=headers)
        assert bad.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize('width', [1440, 390])
async def test_lucid_live_panel_renders_text_refreshes_and_clears_stale_session(chat, tmp_path, width):
    srv, page, prompts, _ = chat
    app, b = live(tmp_path)
    srv._on_control = app._runtime_control
    await page.set_viewport_size({'width': width, 'height': 1000})
    await page.locator('#dream-nav-memory').click()
    panel = page.get_by_role('region', name='Live model context')
    # HTML section has its accessible name from aria-label.
    await expect(panel).to_be_visible()
    await expect(panel).to_contain_text('revision 0')
    await panel.locator('summary').click()
    await expect(panel.get_by_label('Live context file', exact=True)).to_contain_text('Keep the code BLUE')
    text = b._context_file.path.read_text().replace('Old explanation', '<img src=x onerror="window.contextXss=1">')
    b._context_file.path.write_text(text)
    b.messages = b._context_file.reconcile(b.messages).messages
    await panel.get_by_role('button', name='Refresh live context').click()
    await expect(panel.get_by_label('Live context file', exact=True)).to_contain_text('<img src=x')
    assert await panel.locator('img').count() == 0
    assert await page.evaluate('window.contextXss') is None
    await expect(panel).to_contain_text('revision 1')
    assert not prompts
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    await page.screenshot(path=f'/tmp/dream328-lucid-context-{width}.png')
    await page.evaluate("window.dispatchEvent(new Event('dream:session'))")
    await expect(panel.get_by_label('Live context file', exact=True)).to_have_text('')
