"""Real HTTP, shipped editor and registered tool handlers through review and source handoff."""
from __future__ import annotations

import re
from pathlib import Path

from playwright.async_api import expect

from dream import config
from dream.gui.design_board import DesignBoardStore
from dream.tools import context
from dream.tools.design_tools import edit_design_board, read_design_board
from test_design_board_integration import board_home, select_title, build as _build
from test_design_board_tools import decoded

build = _build


def bound(scripted):
    return context.ToolContext(store=None, working=None, browser=None, session_id='s1',
                               workspace=scripted.ws, emit=scripted.funnel)


async def test_real_tools_review_revert_redo_and_implementation_draft(build, tmp_path, monkeypatch):
    scripted, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    source = scripted.ws / 'agent-card.js'
    source.write_text('// Existing application source remains unchanged.\n')
    store = DesignBoardStore(scripted.ws)
    board = store.create('lucid', 0)['board']
    board['notes'] = [{'id': 'implementation-note', 'artboard_id': 'agent-1',
                       'node_id': 'agent-1-title', 'text': 'Keep my wording and preserve the other cards.'}]
    store.save(board, board['revision'])
    await board_home(page)
    await select_title(page)
    await page.get_by_label('Text', exact=True).fill('My approved title')
    await page.get_by_label('Text', exact=True).press('Tab')
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    before = store.state()['board']
    with context.bind_context(bound(scripted)):
        observed = decoded(await read_design_board.handler({'node_id': 'agent-1-title'}))
        assert observed['node']['text'] == 'My approved title'
        assert observed['notes'][0]['id'] == 'implementation-note'
        patched = await edit_design_board.handler({'expected_revision': observed['revision'], 'operations': [
            {'op': 'set_style', 'id': 'agent-1-title', 'style': {'color': '#ee9966'}},
        ]})
    assert not patched.get('is_error'), patched
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('color', 'rgb(238, 153, 102)')
    await page.locator('.db-review-banner').get_by_role('button', name='Review', exact=True).click()
    await page.get_by_role('button', name='Before', exact=True).click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('My approved title')
    assert await page.locator('[data-node-id="agent-1-title"]').evaluate('(e)=>getComputedStyle(e).color') != 'rgb(238, 153, 102)'
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['style']['color'] == '#ee9966'
    await page.get_by_role('button', name='After', exact=True).click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('color', 'rgb(238, 153, 102)')
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_class(re.compile('.*db-model-changed.*'))
    shots = Path('artifacts/dream361-board-review')
    shots.mkdir(exist_ok=True, parents=True)
    await page.screenshot(path=str(shots / 'real-tool-review-desktop.png'))
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Revert changes', exact=True).click()
    await expect(page.locator('.db-review-banner')).not_to_be_visible()
    restored = store.state()['board']
    assert restored['artboards'] == before['artboards'] and restored['notes'] == before['notes']
    # Revert is itself a saved edit. Undo it to restore the AI result, redo the
    # reversion, then undo once more before staging the implementation brief.
    await page.get_by_role('button', name='Undo board edit', exact=True).click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('color', 'rgb(238, 153, 102)')
    await page.get_by_role('button', name='Redo board edit', exact=True).click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).not_to_have_css('color', 'rgb(238, 153, 102)')
    await page.get_by_role('button', name='Undo board edit', exact=True).click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('color', 'rgb(238, 153, 102)')
    await select_title(page)
    await page.evaluate("document.getElementById('input').value = 'Existing implementation discussion'")
    await page.get_by_role('button', name='More', exact=True).click()
    await page.get_by_role('button', name='Implement this design', exact=True).click()
    await page.get_by_label('Source file or component (optional)', exact=True).fill('agent-card.js')
    await page.get_by_role('button', name='Add implementation to chat', exact=True).click()
    draft = await page.locator('#input').input_value()
    assert draft.startswith('Existing implementation discussion\n\n')
    assert 'read_design_board' in draft and 'implementation' in draft and 'agent-card.js' in draft
    assert 'expected_revision' in draft and 'agent-1-title' in draft
    with context.bind_context(bound(scripted)):
        brief = decoded(await read_design_board.handler({
            'view': 'implementation', 'node_id': 'agent-1-title', 'source_target': 'agent-card.js',
            'expected_revision': store.state()['board']['revision']}))['implementation']
    assert brief['design']['node']['text'] == 'My approved title'
    assert brief['design']['node']['style']['color'] == '#ee9966'
    assert brief['design']['notes'][0]['id'] == 'implementation-note'
    assert source.read_text() == '// Existing application source remains unchanged.\n'
    await page.set_viewport_size({'width': 900, 'height': 900})
    await page.screenshot(path=str(shots / 'real-tool-handoff-900.png'))
    assert prompts == [] and errors == []


async def test_implementation_staging_failure_preserves_target_and_chat_drafts(build, tmp_path, monkeypatch):
    _, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await board_home(page)
    await page.get_by_role('button', name='Start with Lucid cards', exact=True).click()
    await select_title(page)
    await page.get_by_role('button', name='More', exact=True).click()
    await page.get_by_role('button', name='Implement this design', exact=True).click()
    target = page.get_by_label('Source file or component (optional)', exact=True)
    await target.fill('Keep this component hint')
    await page.evaluate("document.getElementById('input').value = 'Keep existing draft'; window.DREAM_PROJECT_SWITCHING = true")
    await page.get_by_role('button', name='Add implementation to chat', exact=True).click()
    await expect(target).to_have_value('Keep this component hint')
    await expect(page.locator('#input')).to_have_value('Keep existing draft')
    assert prompts == [] and errors == []
    await page.evaluate('window.DREAM_PROJECT_SWITCHING = false')
