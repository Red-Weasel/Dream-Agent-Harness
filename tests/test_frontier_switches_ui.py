"""Account sign-in pills and retained internal Council API; isolated HTTP, no model calls."""
import asyncio
import copy
import re

import pytest
from playwright.async_api import async_playwright, expect
from dream.core.provider_login import LoginRequests
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from test_council_ui import CouncilAPI

FRONTIERS = [("anthropic", "Claude"), ("grok", "Grok"), ("antigravity", "Gemini"), ("codex", "Codex")]

@pytest.fixture
async def frontiers(tmp_path, monkeypatch):
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    server = StudioServer(EventBus(), session={"session_id": "frontier-fixture", "workspace": str(tmp_path), "provider": "machx", "model": "local-fixture"})
    url = await server.start()
    api = CouncilAPI()
    api.status["config"].update(orchestrator="machx", advisors=[], advisor_models={}, advisor_efforts={})
    api.status["model"] = "local-fixture"
    api.status["choices"] = [{"key": key, "label": label, "available": True, "efforts": [], "models": []} for key, label in [("machx", "Local"), *FRONTIERS]]
    requests = LoginRequests(True)
    accounts = {key: {'provider': key, 'status': 'signed_out', 'detail': 'Sign in required.'} for key, _ in FRONTIERS}
    api.accounts = accounts
    async def route(control):
        payload = control.request.post_data_json
        if payload["action"] in ("provider_login", "provider_login_status"):
            api.login_calls.append(payload)
            result = requests.control(payload)
            if payload["action"] == "provider_login":
                requests.ack(result["id"], result["provider"], "launched")
                result = requests.status(result["id"])["request"]
            await control.fulfill(json={"ok":True, "result":result})
        else:
            await api.route(control)
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--disable-gpu"])
            page = await browser.new_page(viewport={"width":1280, "height":940}, reduced_motion="reduce")
            page.set_default_timeout(5000)
            errors=[]
            page.on("pageerror", lambda error: errors.append(error.stack))
            await page.route("**/api/control", route)
            await page.route("**/api/accounts", lambda request: request.fulfill(json={'accounts': list(accounts.values())}))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await expect(page.locator("#dream-frontier-codex")).to_have_attribute("data-account-status", "signed_out")
            try:
                yield page, api, requests, errors
            finally:
                for gate in api.pause.values(): gate.set()
                await browser.close()
    finally:
        await server.stop()

async def select(page, name, on=True):
    # Roster manipulation remains an explicit Council API, never a sidebar sign-in click.
    key = next(key for key, label in FRONTIERS if label == name)
    await page.evaluate("([key,on]) => DreamFrontiers.toggle(key,on)", [key,on])

async def test_controls_below_understand_without_top_model_pill(frontiers):
    page, api, _, errors=frontiers
    assert await page.locator("#dream-model").count() == 0
    assert await page.locator("#dream-frontiers .dream-account-label").all_text_contents() == ["Claude", "Grok", "Gemini", "Codex"]
    boxes=[await page.locator(selector).bounding_box() for selector in ["#dream-nav-understand", *["#dream-frontier-"+key for key,_ in FRONTIERS]]]
    assert all(left["y"] < right["y"] for left,right in zip(boxes, boxes[1:]))
    await page.screenshot(path="/tmp/dream-frontier-sidebar-desktop.png")
    assert not any(call["action"] == "council_configure" for call in api.calls)
    assert not errors

@pytest.mark.parametrize("key,name",FRONTIERS)
async def test_a_sidebar_pill_opens_accounts_and_starts_nothing_by_itself(frontiers,key,name):
    # In Chat a pill opens Settings on Accounts (the shared sign-in). It used to start the provider's own terminal
    # sign-in; that remains in Deep Sleep. Either way a click alone asks no provider and proves nothing.
    page, api, requests, errors=frontiers
    await page.locator("#dream-frontier-"+key).click()
    await expect(page.get_by_role('tab',name='Accounts',exact=True)).to_have_attribute('aria-selected','true')
    await expect(page.locator('#dream-accounts')).to_be_visible()
    assert api.login_calls == []
    assert requests.status()["sign_in_checked"] is False
    await expect(page.locator("#dream-frontier-"+key)).to_have_attribute("data-account-status","signed_out")
    assert not any(call["action"] == "council_configure" for call in api.calls)
    assert not errors

async def test_mobile_frontiers_and_settings_remain_reachable(frontiers):
    page, _, _, errors=frontiers
    await page.set_viewport_size({"width":390,"height":844})
    await page.locator("#dream-frontier-antigravity").scroll_into_view_if_needed()
    await expect(page.locator("#dream-frontier-antigravity")).to_be_visible()
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    await page.screenshot(path="/tmp/dream-frontier-sidebar-mobile.png")
    await page.locator("#dream-nav-settings").click()
    await expect(page.get_by_role('tab',name='General',exact=True)).to_have_attribute('aria-selected','true')
    assert not errors

async def test_native_login_event_does_not_change_roster_or_claim_account_success(frontiers):
    page, api, _, errors=frontiers
    before = copy.deepcopy(api.status['config'])
    await page.evaluate("window.dispatchEvent(new CustomEvent('dream:frontier-login',{detail:{provider:'antigravity'}}))")
    await expect(page.get_by_role('tab',name='Accounts',exact=True)).to_have_attribute('aria-selected','true')   # it opens Accounts
    assert api.login_calls == []
    state=await page.evaluate("window.DreamFrontiers.state()")
    assert state["controls"]["antigravity"]["signed_in"] is False
    assert api.status['config'] == before
    assert not any(call['action']=='council_configure' for call in api.calls)
    api.accounts['antigravity'].update(status='signed_in',username='Research <user>')
    await page.evaluate('DreamFrontiers.refresh()')
    state=await page.evaluate('DreamFrontiers.state()')
    assert state['controls']['antigravity']['signed_in'] is True
    # The shared account list names no person (it says only whether a sign-in is saved), so no identity is shown;
    # DREAM-271: the row under the pill stays hidden either way.
    await expect(page.locator('#dream-account-antigravity')).to_be_hidden()
    assert 'Research' not in await page.locator('#dream-frontier-antigravity').get_attribute('title')
    await expect(page.locator('#dream-frontier-antigravity')).to_have_attribute('data-account-status','signed_in')
    assert not errors

async def test_unknown_account_is_amber_and_never_inferred_from_running_provider(frontiers):
    page,api,_,errors=frontiers
    api.accounts['grok'].update(status='unknown',detail='No supported read-only account command.')
    api.accounts['antigravity'].update(status='unknown',detail='No supported read-only account command.')
    api.accounts['codex'].update(status='signed_in',detail='Codex reports signed in.')
    await page.evaluate('DreamFrontiers.refresh()')
    yellow = await page.evaluate("(()=>{const probe=document.createElement('i');probe.style.background='var(--palette-yellow)';"
                                 "document.body.append(probe);const c=getComputedStyle(probe).backgroundColor;probe.remove();return c;})()")
    for key in ('grok','antigravity'):
        pill=page.locator('#dream-frontier-'+key)
        await expect(pill).to_have_attribute('data-account-status','unknown')
        await expect(pill).to_have_attribute('aria-label', re.compile('account unverified'))
        assert await pill.locator('.dream-account-light').evaluate('(el)=>getComputedStyle(el).backgroundColor') == yellow
    await expect(page.locator('#dream-frontier-codex')).to_have_attribute('data-account-status','signed_in')
    light = lambda key: page.locator('#dream-frontier-'+key+' .dream-account-light').evaluate('(el)=>getComputedStyle(el).backgroundColor')   # noqa: E731
    assert len({yellow, await light('codex'), await light('anthropic')}) == 3      # unverified, signed in and signed out all differ
    assert not errors
