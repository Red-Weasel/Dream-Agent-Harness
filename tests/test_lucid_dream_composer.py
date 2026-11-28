"""Lucid shares the live Chat composer; no providers or loaded models."""
from pathlib import Path
import asyncio

import pytest
from playwright.async_api import expect
from dream.core.backends.base import Event
from test_desktop_chat import chat  # noqa: F401

SHOTS = Path(__file__).resolve().parents[1] / 'artifacts/dream-lucid-schema-review-20261019'

async def lucid(page):
    await page.locator('#dream-nav-nested').click()
    await expect(page.locator('#dream-nested-page #input')).to_be_visible()


async def test_shared_identity_draft_navigation_upload_and_single_send(chat,tmp_path):
    srv, page, prompts, _ = chat
    srv._session['workspace']=str(tmp_path)
    await expect(page.locator('#send')).to_have_accessible_name('Send')
    await page.evaluate("window.originalInput=document.getElementById('input')")
    await page.locator('#input').fill('Keep the same draft')
    await lucid(page)
    await expect(page.locator('#input')).to_have_value('Keep the same draft')
    await expect(page.locator('#send')).to_have_accessible_name('Send')
    assert await page.evaluate("originalInput===document.getElementById('input')")
    await expect(page.locator('#dream-nav-nested')).to_contain_text('Lucid Dream')
    await expect(page.locator('#dream-nav-memory')).to_contain_text('Memories')
    await page.locator('#file-input').set_input_files({'name':'notes.txt','mimeType':'text/plain','buffer':b'selected attachment'})
    await expect(page.locator('#attachments')).to_contain_text('Ready')
    await page.locator('#dream-nav-chat').click()
    await expect(page.locator('body>footer #input')).to_be_visible()
    await expect(page.locator('#attachments')).to_contain_text('notes.txt')
    await lucid(page)
    seen=[]
    async def receive(route):
        seen.append(route.request.post_data_json)
        await asyncio.sleep(.1)
        await route.fulfill(json={'ok':True})
    await page.route('**/api/prompt',receive)
    await page.locator('#send').evaluate('(n)=>{n.click();n.click()}')
    await expect(page.locator('#input')).to_have_value('')
    assert len(seen)==1 and seen[0]['prompt']=='Keep the same draft' and len(seen[0]['attachments'])==1
    await expect(page.locator('#attachments')).to_be_hidden()
    assert not prompts


async def test_lucid_active_turn_steers_retains_failure_and_retry_identity(chat):
    srv,page,_,_=chat
    await lucid(page)
    srv.bus.publish(Event('turn_start',{'steering_target':'target-fixture'}))
    await expect(page.locator('#send')).to_have_text('Steer')
    await expect(page.locator('#send')).to_have_accessible_name('Steer')
    await page.locator('#dream-nav-chat').click()
    await expect(page.locator('#send')).to_have_accessible_name('Queue')
    await lucid(page)
    await expect(page.locator('#send')).to_have_accessible_name('Steer')
    await page.locator('#input').fill('Change only the selected module')
    seen=[]
    async def receive(route):
        seen.append(route.request.post_data_json)
        if len(seen)==1: await route.fulfill(status=409,json={'error':'Turn changed; inspect the draft'})
        else: await route.fulfill(json={'ok':True,'steering':{'status':'pending'}})
    await page.route('**/api/prompt',receive)
    await page.locator('#send').click()
    await expect(page.locator('#input')).to_have_value('Change only the selected module')
    await expect(page.locator('#studio-error')).to_contain_text('Turn changed')
    await page.locator('#input').press('Enter')
    await expect(page.locator('#input')).to_have_value('')
    assert len(seen)==2 and seen[0]['delivery']==seen[1]['delivery']=='steer'
    assert seen[0]['steering_id']==seen[1]['steering_id']
    assert seen[0]['steering_target']==seen[1]['steering_target']
    srv.bus.publish(Event('turn_end',{}))
    await expect(page.locator('#send')).to_have_accessible_name('Send')


@pytest.mark.parametrize('width',[1440,390])
async def test_lucid_render_and_tools_keyboard(chat,width):
    _,page,_,_=chat
    errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
    await page.set_viewport_size({'width':width,'height':1000})
    await lucid(page)
    for selector in ['#attach','#chat-mode','#cn-net','#cn-vision','#cw-main-model','#cw-tools-toggle','#cw-context']:
        await expect(page.locator(selector)).to_be_visible()
    await page.locator('#input').scroll_into_view_if_needed()
    assert await page.locator('#input').evaluate('e=>e.getBoundingClientRect().width>200')
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    SHOTS.mkdir(parents=True,exist_ok=True)
    await page.screenshot(path=str(SHOTS/f'lucid-composer-{width}.png'))
    await page.locator('#cw-tools-toggle').click()
    await expect(page.locator('#chat-tools-dock')).to_be_visible()
    await expect(page.locator('#dream-nested-page')).to_have_attribute('inert','')
    await page.locator('#ct-tab-agents').press('End')
    await expect(page.locator('#ct-tab-checkup')).to_be_focused()
    await page.screenshot(path=str(SHOTS/f'lucid-tools-{width}.png'))
    await page.locator('#ct-tab-checkup').press('Escape')
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    await expect(page.locator('#cw-tools-toggle')).to_be_focused()
    assert not errors


async def test_inflight_send_preserves_new_draft_across_view_switch(chat):
    _,page,_,_=chat
    await lucid(page)
    arrived=asyncio.Event();release=asyncio.Event();seen=[]
    async def delayed(route):
        seen.append(route.request.post_data_json);arrived.set()
        await release.wait();await route.fulfill(json={'ok':True})
    await page.route('**/api/prompt',delayed)
    await page.locator('#input').fill('First request')
    await page.locator('#send').click()
    try:
        await asyncio.wait_for(arrived.wait(),2)
        await page.locator('#dream-nav-chat').click()
        await page.locator('#input').fill('New draft while the first request finishes')
    finally: release.set()
    await expect(page.locator('#send')).to_be_enabled()
    await lucid(page)
    await expect(page.locator('#input')).to_have_value('New draft while the first request finishes')
    assert len(seen)==1


async def test_upload_failure_and_stop_receipt_remain_actionable(chat):
    srv,page,_,_=chat
    await lucid(page)
    await page.route('**/api/upload?*',lambda r:r.fulfill(status=503,json={'error':'Upload unavailable'}))
    await page.locator('#file-input').set_input_files({'name':'failed.txt','mimeType':'text/plain','buffer':b'keep me'})
    await expect(page.locator('#attachments')).to_contain_text('Upload unavailable')
    await expect(page.locator('#send')).to_be_disabled()
    await expect(page.locator('#attachments').get_by_role('button',name='Retry',exact=True)).to_be_enabled()
    await page.get_by_role('button',name='Remove failed.txt',exact=True).click()
    await expect(page.locator('#send')).to_be_enabled()
    srv.bus.publish(Event('turn_start',{}))
    async def refuse(route):
        if route.request.post_data_json.get('action')=='interrupt':
            await route.fulfill(json={'ok':True,'result':{'interrupted':False}})
        else: await route.continue_()
    await page.route('**/api/control',refuse)
    await page.locator('#stop').click()
    await expect(page.locator('#nd-status')).to_contain_text('Nothing was stopped')
    await expect(page.locator('#stop')).to_be_enabled()
    await expect(page.locator('#send')).to_have_text('Steer')


async def test_tools_navigation_restores_inert_and_blocks_background_drop(chat):
    _,page,_,_=chat
    await page.locator('#cw-tools-toggle').click()
    await expect(page.locator('#chat-tools-dock')).to_be_visible()
    await page.locator('#dream-nav-nested').click()
    await expect(page.locator('#dream-nested-page')).to_have_attribute('inert','')
    uploads=[]
    async def reject_upload(route):
        uploads.append(route.request.url)
        await route.fulfill(status=503,json={'error':'Should not upload behind Tools'})
    await page.route('**/api/upload?*',reject_upload)
    await page.evaluate("""()=>{const data=new DataTransfer();data.items.add(new File(['x'],'hidden.txt',{type:'text/plain'}));document.body.dispatchEvent(new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:data}));}""")
    await page.locator('#dream-nav-chat').click()
    assert await page.locator('#dream-nested-page').evaluate('n=>!n.inert')
    await page.locator('#dream-nav-nested').click()
    await page.locator('#ct-tab-agents').press('Escape')
    await expect(page.locator('#cw-tools-toggle')).to_be_focused()
    assert await page.locator('#dream-nested-page').evaluate('n=>!n.inert')
    await expect(page.locator('#attachments')).to_be_hidden()
    assert not uploads
