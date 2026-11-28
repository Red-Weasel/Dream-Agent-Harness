"""Group workspace controls persist real shared instructions, roles and references."""
from pathlib import Path
import pytest
from playwright.async_api import expect
from test_bots_host import setup, eventually  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser, wait_for_pictures  # noqa: F401


@pytest.mark.parametrize('width', [1440, 390])
async def test_group_workspace_settings_and_reference_journey(live, width):
    page=live
    first=page.setup.store.create('Nova','','claude')
    second=page.setup.store.create('Wisp','','local')
    gid=page.setup.host.create_group('Dreamscape',[first.id,second.id])
    page.setup.host._groups[gid]['messages']=[
        {'id':'fixture-user','t':'msg','who':'you','at':'Now','text':'Introduce yourselves and your roles in two sentences.'},
        {'id':'fixture-nova','t':'msg','who':first.id,'at':'Now','text':'I research primary sources and bring clear recommendations to the team.'},
        {'id':'fixture-wisp','t':'msg','who':second.id,'at':'Now','text':'I turn the shared plan into working features and verify the result.'}]
    page.push()
    await page.evaluate("id => DreamBots.act('select',{kind:'group',id})",gid)
    await page.set_viewport_size({'width':width,'height':900})
    await expect(page.locator('.bt-msg.assistant')).to_have_count(2)
    await expect(page.locator('.bt-msg.assistant.leaning-right')).to_have_count(1)
    assert await page.locator('.bt-main').evaluate('n => n.scrollWidth <= n.clientWidth')
    await page.get_by_role('button',name='Group settings',exact=True).click()
    dialog=page.get_by_role('dialog',name='Group settings',exact=True)
    await dialog.get_by_label('Group purpose and instructions').fill('Build a clear release plan. Keep answers to 2–3 sentences.')
    await dialog.get_by_role('tab',name='Members',exact=True).click()
    await dialog.get_by_label('Nova group role').fill('Research primary sources')
    await dialog.get_by_label('Wisp group role').fill('Build and verify')
    await dialog.get_by_role('tab',name='Members',exact=True).focus()
    await page.keyboard.press('ArrowLeft')
    await expect(dialog.get_by_role('tab',name='Instructions',exact=True)).to_be_focused()
    await expect(dialog.get_by_label('Group purpose and instructions')).to_have_value('Build a clear release plan. Keep answers to 2–3 sentences.')
    page.fail_action='group-save'
    await dialog.get_by_role('button',name='Save changes',exact=True).click()
    await expect(dialog.get_by_role('alert')).to_contain_text('Your entries are kept')
    page.fail_action=None
    await dialog.get_by_role('button',name='Save changes',exact=True).click()
    await expect(dialog).to_have_count(0)
    assert page.setup.host._groups[gid]['roles'][first.id]=='Research primary sources'
    await expect(page.locator('.bt-group-summary')).to_contain_text('Build a clear release plan.')
    await page.get_by_role('button',name='Project files',exact=True).click()
    dialog=page.get_by_role('dialog',name='Group settings',exact=True)
    await expect(dialog.get_by_role('status')).to_contain_text('No project files yet')
    chooser=dialog.get_by_label('Choose project reference')
    await chooser.set_input_files({'name':'brief.md','mimeType':'text/markdown','buffer':b'# Release\nMake the controls clear.'})
    await expect(dialog.get_by_role('button',name='View brief.md')).to_be_visible()
    await dialog.get_by_role('button',name='View brief.md').click()
    await expect(dialog.locator('.bt-group-file-preview')).to_contain_text('Make the controls clear.')
    await chooser.set_input_files({'name':'wrong.pdf','mimeType':'application/pdf','buffer':b'no'})
    await expect(dialog.get_by_role('alert').filter(has_text='Choose a Markdown')).to_be_visible()
    await dialog.get_by_role('button',name='Cancel',exact=True).click()
    await wait_for_pictures(page)
    folder=Path('/tmp/dream-group-workspace-review');folder.mkdir(exist_ok=True)
    await page.screenshot(path=str(folder/f'group-{width}.png'))
    await page.get_by_role('button',name='Member roles',exact=True).click()
    dialog=page.get_by_role('dialog',name='Group settings',exact=True)
    await expect(dialog.get_by_label('Nova group role')).to_have_value('Research primary sources')
    await page.screenshot(path=str(folder/f'roles-{width}.png'))
    await dialog.get_by_role('tab',name='Files',exact=True).click()
    await expect(dialog.get_by_role('button',name='View brief.md')).to_be_visible()
    await page.screenshot(path=str(folder/f'files-{width}.png'))
    await dialog.get_by_role('button',name='Remove brief.md').click()
    confirm=page.get_by_role('dialog',name='Remove brief.md from this group?',exact=True)
    await confirm.get_by_role('button',name='Confirm',exact=True).click()
    await expect(dialog.get_by_role('button',name='View brief.md')).to_have_count(0)
