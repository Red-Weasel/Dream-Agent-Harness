"""Home, Chat and Settings before connecting. No Engine, model or owner state."""
import asyncio
from pathlib import Path

import httpx
import pytest
from playwright.async_api import async_playwright, expect

from dream.core import profiles
from dream.gui.settings_app import SettingsServer
from test_settings_before_session import isolated as _isolated_settings

isolated = _isolated_settings

ARTIFACTS = Path('artifacts/dream-launch-session-review-20261020')


@pytest.fixture
async def startup(isolated):
    server = SettingsServer(isolated, startup=True)
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width':1440, 'height':1000})
            page.set_default_timeout(5000)
            await page.add_init_script("""window.nativeActions=[];
                window.webkit={messageHandlers:{dreamStartupAction:{postMessage:action=>nativeActions.push(action)}}};""")
            await page.route('**/api/accounts', lambda route: route.fulfill(json={'accounts':[], 'api_keys':[]}))
            errors, requests = [], []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.on('request', lambda request: requests.append(request.url))
            await page.goto(url.replace('/#', '/?companion=1&startup=1&view=home#'))
            await expect(page.locator('#dream-home')).to_be_visible()
            yield server, page, errors, requests
            await browser.close()
    finally:
        await server.stop()


async def test_home_is_guided_and_native_actions_are_explicit(startup):
    server, page, errors, requests = startup
    await expect(page.locator('#dream-nav-home')).to_have_attribute('aria-current', 'page')
    await expect(page.locator('#studio-composer')).to_be_hidden()
    assert await page.locator('#dream-home').evaluate('element=>getComputedStyle(element).backgroundImage') == 'none'
    await expect(page.get_by_role('heading', name='Welcome to Dream.', exact=True)).to_be_visible()
    assert await page.evaluate('nativeActions') == []
    assert not any('/api/project/recovery' in url for url in requests)
    for identifier, action in [('dream-home-connect','setup'), ('dream-home-workspace','workspace'), ('dream-home-load','load-model')]:
        await page.locator('#'+identifier).click()
        assert (await page.evaluate('nativeActions'))[-1] == action
    assert server._on_prompt is None and server._on_control is None
    assert not errors


async def test_chat_opens_fiber_scene_before_any_message_and_returns_home(startup):
    _, page, errors, requests = startup
    await page.locator('#dream-resume').click()
    await expect(page.locator('#dream-nav-chat')).to_have_attribute('aria-current', 'page')
    await expect(page.locator('#dream-home')).to_be_hidden()
    await expect(page.locator('#dream-startup-chat')).to_be_visible()
    await expect(page.locator('#input')).to_be_disabled()
    await expect(page.locator('#studio-composer .composer')).to_be_hidden()
    await page.wait_for_function('window.DreamFibers?.snapshot().active')
    assert not await page.evaluate('DreamFibers.snapshot().running')
    assert 'eclipse' not in await page.locator('#main').evaluate('element=>getComputedStyle(element).backgroundImage')
    assert await page.locator('#stream').text_content() == ''
    await page.locator('#dream-startup-chat button').click()
    assert await page.evaluate('nativeActions') == ['setup']
    await page.locator('#dream-nav-home').click()
    await expect(page.locator('#dream-home')).to_be_visible()
    await page.wait_for_function('!DreamFibers.snapshot().active')
    assert not any('/api/prompt' in url for url in requests) and not errors


async def test_accounts_and_context_have_direct_routes_without_engine(startup):
    server, page, errors, _ = startup
    await page.locator('#dream-home-accounts').click()
    await expect(page.locator('#dc-tab-accounts')).to_have_attribute('aria-selected','true')
    await page.locator('#dc-close').click()
    await expect(page.locator('#dream-home')).to_be_visible()
    await page.locator('#dream-nav-settings').click()
    await expect(page.locator('#dc-tab-settings')).to_have_attribute('aria-selected','true')
    await expect(page.get_by_role('heading', name='Context', exact=True)).to_be_visible()
    await expect(page.locator('#dc-context-apply')).to_be_disabled()
    await expect(page.locator('#dc-context-save')).to_be_enabled()
    assert not errors
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        headers={'X-Dream-Token':server.token}
        snapshot=(await client.get('/api/session',headers=headers)).json()
        assert snapshot['startup_only'] and not snapshot['settings_only']
        assert snapshot['session_id'] is None
        for path in ('/api/prompt','/api/dream-agents','/api/deepsleep/control','/api/projects/open'):
            assert (await client.post(path, headers=headers, json={})).status_code == 404


async def test_saved_profile_works_before_connection_and_preserves_context_cap(startup):
    _, page, errors, _ = startup
    profiles.save_settings('balanced', {'context_limit':750000})
    await page.locator('#dream-nav-settings').click()
    await page.locator('#dc-profile-section > summary').click()
    await page.locator('#dc-profile').select_option('lean')
    await page.locator('#dc-profile-form details summary').click()
    await page.locator('#dc-output_tokens').fill('4096')
    await page.locator('#dc-profile-form button[type=submit]').click()
    await expect(page.locator('#dc-feedback')).to_contain_text('Saved lean')
    saved=profiles.read_settings()
    assert saved['profile']=='lean' and saved['overrides']['context_limit']==750000
    assert saved['overrides']['output_tokens']==4096 and not errors


@pytest.mark.parametrize('width,height', [(1440,1000),(390,844)])
async def test_home_chat_settings_captures_and_no_horizontal_overflow(startup,width,height):
    _, page, errors, _ = startup
    await page.set_viewport_size({'width':width,'height':height})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    for name in ('home','chat','settings'):
        await page.evaluate('view=>DreamWorkspace.navigate(view)',name)
        await page.wait_for_function('view=>document.documentElement.dataset.dreamView===view',arg=name)
        if name=='chat':
            await page.wait_for_function('window.DreamFibers?.snapshot().ready')
        if name=='settings':
            await expect(page.locator('#dc-context-save')).to_be_enabled()
        assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth'),name
        await page.screenshot(path=str(ARTIFACTS/f'{name}-{width}.png'))
    assert not errors


async def test_saved_runs_finish_after_navigation_during_slow_read(startup):
    _, page, errors, _ = startup
    started, release = asyncio.Event(), asyncio.Event()

    async def recovery(route):
        started.set()
        await release.wait()
        await route.fulfill(json={'runs':[{'run_id':'fixture-saved-run','state':'completed'}]})

    await page.route('**/api/project/recovery', recovery)
    await page.evaluate("""()=>{
        window.DREAM_SESSION={...window.DREAM_SESSION,session_id:'connected-fixture',startup_only:false};
        window.dispatchEvent(new CustomEvent('dream:session'));
    }""")
    await page.locator('#dream-home-saved > summary').click()
    await asyncio.wait_for(started.wait(), 3)
    await page.locator('#dream-nav-chat').click()
    await page.locator('#dream-nav-home').click()
    release.set()
    await expect(page.locator('#dream-recovery')).to_contain_text('fixture-saved-run')
    assert not errors


async def test_saved_run_read_restarts_when_session_changes(startup):
    _, page, errors, _ = startup
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def recovery(route):
        calls.append(route.request.url)
        if len(calls) == 1:
            started.set()
            await release.wait()
            await route.fulfill(json={'runs':[{'run_id':'stale-run','state':'completed'}]})
        else:
            await route.fulfill(json={'runs':[{'run_id':'current-run','state':'completed'}]})

    await page.route('**/api/project/recovery', recovery)
    await page.evaluate("""()=>{
        window.DREAM_SESSION={...window.DREAM_SESSION,session_id:'first-fixture',startup_only:false};
        window.dispatchEvent(new CustomEvent('dream:session'));
    }""")
    await page.locator('#dream-home-saved > summary').click()
    await asyncio.wait_for(started.wait(), 3)
    await page.evaluate("""()=>{
        window.DREAM_SESSION={...window.DREAM_SESSION,session_id:'second-fixture'};
        window.dispatchEvent(new CustomEvent('dream:session'));
    }""")
    try:
        await expect(page.locator('#dream-recovery')).to_contain_text('current-run')
    finally:
        release.set()
    await expect(page.locator('#dream-recovery')).not_to_contain_text('stale-run')
    assert len(calls) == 2 and not errors


@pytest.mark.parametrize('width,height', [(1440,1000),(390,844)])
async def test_full_home_artwork_and_centered_chat_greeting(startup,width,height):
    _, page, errors, _ = startup
    await page.set_viewport_size({'width':width,'height':height})
    page_box=await page.locator('#dream-home').bounding_box()
    art_box=await page.locator('.dh-art').bounding_box()
    assert abs(art_box['width']-page_box['width'])<2
    assert abs(art_box['height']-page_box['height'])<2
    assert await page.locator('.dh-art').evaluate('node=>getComputedStyle(node).backgroundSize') in {'cover','auto 100%'}
    await page.locator('#dream-nav-chat').click()
    heading=page.get_by_role('heading',name="Whats the Dream",exact=True)
    await expect(heading).to_be_visible()
    loaded=await page.evaluate("async()=>{const faces=await document.fonts.load('400 48px Almendra','Whats the Dream');return faces.map(f=>({family:f.family,status:f.status}))}")
    assert loaded and all(f['family']=='Almendra' and f['status']=='loaded' for f in loaded)
    assert (await heading.evaluate('e=>getComputedStyle(e).fontFamily')).startswith('Almendra')
    await page.screenshot(path=f'/tmp/dream417-greeting-{width}.png')
    box=await heading.bounding_box()
    main=await page.locator('#main').bounding_box()
    assert abs(box['x']+box['width']/2-main['x']-main['width']/2)<3
    assert await heading.evaluate('node=>getComputedStyle(node).textAlign')=='center'
    assert not errors
