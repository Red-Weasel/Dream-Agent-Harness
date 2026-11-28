"""Folder browsing fills one terminal draft without launching or rebinding sessions."""
import pytest
from playwright.async_api import expect
from test_deepsleep_ui import board_page
from test_factory_workspace_ui import repository_dialog, create_session

async def bridge(page):
    await page.evaluate("""window.folderRequests=[]; window.webkit={messageHandlers:{dreamChooseTerminalFolder:{postMessage:(s)=>folderRequests.push(JSON.parse(s))}}};""")

async def reply(page, folder, request=None):
    await page.evaluate("""({folder,request})=>window.dispatchEvent(new CustomEvent('dream:terminal-folder-picked',{detail:{request_id:request||folderRequests.at(-1).request_id,folder}}))""", {'folder':folder,'request':request})

@pytest.mark.parametrize('width', [1500,390])
async def test_browse_chooses_exact_folder_without_launching(board_page,width):
    page,api,errors=board_page
    await page.set_viewport_size({'width':width,'height':844})
    await bridge(page)
    dialog=await repository_dialog(page)
    await dialog.get_by_role('button',name='Browse for repository folder').click()
    assert await page.evaluate('folderRequests.length')==1
    assert not api.calls
    await reply(page,'/work/Selected project ')
    await expect(dialog.get_by_label('Session repository folder',exact=True)).to_have_value('/work/Selected project ')
    await expect(dialog.get_by_role('button',name='Create terminal',exact=True)).to_be_enabled()
    assert not api.calls
    assert await dialog.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    await page.screenshot(path=f'/tmp/dream416-browse-{width}.png')
    await dialog.get_by_role('button',name='Create terminal',exact=True).click()
    assert api.calls[-1]['workspace']=='/work/Selected project '
    assert not errors

async def test_cancel_and_stale_picker_leave_repository_draft(board_page):
    page,api,errors=board_page
    await bridge(page)
    dialog=await repository_dialog(page)
    folder=dialog.get_by_label('Session repository folder',exact=True)
    await folder.fill('/work/draft ')
    browse=dialog.get_by_role('button',name='Browse for repository folder')
    await browse.click(); await reply(page,None)
    await expect(folder).to_have_value('/work/draft ')
    await browse.click()
    old=await page.evaluate('folderRequests.at(-1).request_id')
    await dialog.get_by_role('button',name='Cancel add terminal').click()
    dialog=await repository_dialog(page)
    await reply(page,'/work/stale',old)
    await expect(folder).to_have_value('/work/draft ')
    assert not api.calls and not errors

async def test_browser_unavailable_is_explicit_and_manual_path_remains_usable(board_page):
    page,api,errors=board_page
    dialog=await repository_dialog(page)
    await dialog.get_by_role('button',name='Browse for repository folder').click()
    await expect(dialog.locator('.ds-repo-picker-status')).to_contain_text('Dream desktop')
    await expect(dialog.get_by_role('button',name='Create terminal',exact=True)).to_be_enabled()
    assert not api.calls and not errors

async def test_browse_does_not_rebind_existing_terminal(board_page):
    page,api,errors=board_page
    await create_session(page,'/work/original','Original')
    await bridge(page)
    dialog=await repository_dialog(page)
    await dialog.get_by_role('button',name='Browse for repository folder').click()
    await reply(page,'/work/other')
    assert api.state['nodes'][0]['workspace']=='/work/original'
    assert len(api.calls)==1 and not errors

@pytest.mark.parametrize('draft', ['/'+('x'*5000), '/'+('"'*4095)])
async def test_overlong_draft_still_opens_browser_and_recovers(board_page,draft):
    page,api,errors=board_page
    await bridge(page)
    dialog=await repository_dialog(page)
    await dialog.get_by_label('Session repository folder',exact=True).fill(draft)
    await dialog.get_by_role('button',name='Browse for repository folder').click()
    assert await page.evaluate('folderRequests.at(-1).folder')==''
    await reply(page,'/work/recovered')
    await expect(dialog.get_by_label('Session repository folder',exact=True)).to_have_value('/work/recovered')
    await expect(dialog.get_by_role('button',name='Create terminal',exact=True)).to_be_enabled()
    assert not api.calls and not errors
