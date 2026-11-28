"""Live context read errors clear without hiding an action failure."""
import asyncio
import json

import httpx
import pytest
from playwright.async_api import expect

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from test_bots_look import browser


@pytest.fixture
async def live_context_panel(browser):
    session = {'session_id': 'chat-test', 'provider': 'fixture', 'model': 'fixture'}
    server = StudioServer(EventBus(), session=session)
    origin = 'http://127.0.0.1:49638'
    page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
    state = {'revision': 1, 'read_error': '', 'hold_next': False}
    held, release, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def control(route):
        payload = route.request.post_data_json
        if payload['action'] != 'context_management':
            await route.fulfill(json={})
            return
        if payload['op'] == 'review':
            await route.fulfill(status=400, json={'error': 'Fixture review refused.'})
            return
        assert payload['op'] == 'status'
        if state['hold_next']:
            state['hold_next'] = False
            held.set()
            await release.wait()
            await route.fulfill(status=503, json={'error': 'Superseded read failed.'})
            sent.set()
        elif state['read_error']:
            await route.fulfill(status=503, json={'error': state['read_error']})
        else:
            revision = state['revision']
            await route.fulfill(json={'ok': True, 'result': {
                'session_id': 'chat-test', 'mode': 'self', 'schedule': 'manual',
                'supported': True, 'available': True, 'tokens': 50, 'window': 8192,
                'message_count': 2, 'revision': revision, 'text': f'Fixture context {revision}',
            }})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url=origin) as client:
        async def serve(route):
            url = route.request.url
            if not url.startswith(origin + '/'):
                await route.abort()
            elif url.split('?')[0] == origin + '/api/lucid':
                # the Memories page's own listing: without it the page cannot draw, and the panel is on that page
                await route.fulfill(json={'global': [], 'project': [], 'workspace': None, 'styles': [], 'style_source': ''})
            elif url.startswith(origin + '/api/'):
                await route.fulfill(json={})
            else:
                response = await client.get(url)
                await route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        hello = json.dumps({'kind': 'hello', 'data': session})
        await page.route('**/*', serve)
        await page.route('**/api/control', control)
        await page.route_web_socket('**/ws?*', lambda socket: socket.send(hello))
        await page.goto(origin + '/?companion=1#token=' + server.token)
        await page.wait_for_function("window.DREAM_SESSION?.session_id === 'chat-test'")
        await page.locator('#dream-nav-memory').click()
        panel = page.get_by_role('region', name='Live model context')
        await expect(panel.locator('p[aria-live="polite"]')).to_contain_text('revision 1')
        try:
            yield page, panel, state, held, release, sent
        finally:
            release.set()
            await page.close()


async def test_status_recovers_and_a_successful_read_keeps_the_review_error(live_context_panel):
    _, panel, state, _, _, _ = live_context_panel
    status = panel.locator('p[aria-live="polite"]')
    refresh = panel.get_by_role('button', name='Refresh live context')
    state['read_error'] = 'Fixture status unavailable.'
    await refresh.click()
    await expect(status).to_have_text('Fixture status unavailable.')

    state.update(read_error='', revision=2)
    await refresh.click()
    await expect(status).to_contain_text('revision 2')

    await panel.get_by_role('button', name='Review now').click()
    await expect(status).to_have_text('Fixture review refused.')
    state['revision'] = 3
    await refresh.click()
    await expect(panel.get_by_label('Live context file', exact=True)).to_have_text('Fixture context 3')
    await expect(status).to_have_text('Fixture review refused.')


async def test_late_read_failure_cannot_replace_newer_status(live_context_panel):
    page, panel, state, held, release, sent = live_context_panel
    status = panel.locator('p[aria-live="polite"]')
    refresh = panel.get_by_role('button', name='Refresh live context')

    state['hold_next'] = True
    await refresh.click()
    await asyncio.wait_for(held.wait(), timeout=2)
    state['revision'] = 2
    await refresh.click()
    await expect(status).to_contain_text('revision 2')

    async with page.expect_response(lambda response: response.url.endswith('/api/control') and response.status == 503) as failure:
        release.set()
    await (await failure.value).finished()
    await asyncio.wait_for(sent.wait(), timeout=2)
    await page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    await expect(status).to_contain_text('revision 2')
