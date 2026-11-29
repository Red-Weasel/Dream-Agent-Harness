"""'Read ×2' (owner idea, DREAM-083): with the pill on, the model receives the user's
typed words twice; the chat shows them once; steering, slash commands and Continue
buttons are never doubled."""
import httpx
import pytest
from playwright.async_api import async_playwright, expect

from dream.core.backends.base import Event
from dream.gui.bus import EventBus
from dream.gui.server import READ_AGAIN, StudioServer

pytestmark = pytest.mark.asyncio


@pytest.fixture
def server(tmp_path):
    prompts = []
    srv = StudioServer(EventBus(), on_prompt=prompts.append,
                       session={'workspace': str(tmp_path), 'model': 'fixture'})
    return srv, prompts


async def test_only_the_typed_words_are_doubled_and_shown_once(server):
    srv, prompts = server
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app), base_url='http://127.0.0.1',
                                 headers={'X-Dream-Token': srv.token}) as client:
        await client.post('/api/prompt', json={'prompt': 'Build the orbit shot', 'read_twice': True})
        await client.post('/api/prompt', json={'prompt': 'Build the orbit shot'})
        await client.post('/api/prompt', json={'prompt': '/new', 'read_twice': True})
    assert prompts[0] == 'Build the orbit shot' + READ_AGAIN + 'Build the orbit shot'
    assert prompts[1] == 'Build the orbit shot' and prompts[2] == '/new'
    shown = [e['data'] for e in srv.bus.conversation.snapshot()['events'] if e['kind'] == 'user']
    assert shown[0] == 'Build the orbit shot'


async def test_the_pill_sends_the_flag_and_replay_shows_the_words_once(server, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    srv, prompts = server
    url = await srv.start()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1100, 'height': 800})
            page.set_default_timeout(4000)
            await page.goto(url.replace('/#', '/?companion=0#'))   # the plain browser page: the one place the pill is still shown
            pill = page.locator('#read-twice')
            await expect(pill).to_have_attribute('aria-pressed', 'false')
            await pill.click()
            await expect(pill).to_have_attribute('aria-pressed', 'true')
            await page.locator('#input').fill('Fix the fringing')
            await page.locator('#send').click()
            await expect(page.locator('#stream .you')).to_have_count(1)
            assert prompts == ['Fix the fringing' + READ_AGAIN + 'Fix the fringing']
            await expect(page.locator('#stream .you').last).to_have_text('YouFix the fringing')
            # a doubled message replayed from history is shown once
            srv.bus.publish(Event('user', 'Old request' + READ_AGAIN + 'Old request'))
            await expect(page.locator('#stream .you').last).to_have_text('YouOld request')
            # the preference survives a reload (this viewer only)
            await page.reload()
            await expect(page.locator('#read-twice')).to_have_attribute('aria-pressed', 'true')
            # DREAM-652: the chat window shows no Read ×2 switch (the owner had it removed), so a remembered "on" is
            # not applied there: a setting nobody can see or switch off must not double every message.
            await page.goto(url.replace('/#', '/?companion=1#'))
            await expect(page.locator('#read-twice')).to_be_hidden()
            assert await page.evaluate("localStorage.getItem('dream.readTwice')") == '1'
            await page.locator('#input').fill('Once is enough')
            await page.locator('#send').click()
            await expect(page.locator('#stream .you').last).to_contain_text('Once is enough')
            assert prompts[-1] == 'Once is enough'
            await browser.close()
    finally:
        await srv.stop()
