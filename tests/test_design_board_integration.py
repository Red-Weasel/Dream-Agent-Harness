"""Shipped Artifacts/Chat integration with actual HTTP storage and model tools."""
from __future__ import annotations

import re
from pathlib import Path

from playwright.async_api import expect

from dream import config
from dream.core.backends.base import Event
from dream.gui.design_board import DesignBoardStore
from dream.tools import context
from dream.tools.design_tools import edit_design_board
from dream.tools.design_tools import read_design_board
from test_design_board_tools import decoded
from test_chat_artifact_panel import COFFEE, build as _artifact_build

build = _artifact_build


async def board_home(page):
    await page.locator('#dream-nav-studio').click()
    await page.locator('#art-design-board').click()
    await expect(page.locator('#design-board')).to_be_visible()


async def select_title(page):
    panel = page.locator('#design-board')
    layer = panel.locator('[data-layer-id="agent-1-title"]')
    if not await layer.is_visible():
        await panel.get_by_role('button', name='Layers', exact=True).click()
    await layer.click()
    if not await panel.get_by_label('Text', exact=True).is_visible():
        await panel.get_by_role('button', name='Properties', exact=True).click()


async def test_shipped_board_manual_edit_targeted_model_patch_and_chat_draft(build, tmp_path, monkeypatch):
    scripted, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await board_home(page)
    await page.get_by_role('button', name='Start with Lucid cards', exact=True).click()
    await expect(page.locator('.db-artboard')).to_have_count(3)
    await select_title(page)
    await page.get_by_label('Text', exact=True).fill('Owner card title')
    await page.get_by_label('Text', exact=True).press('Tab')
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    store = DesignBoardStore(scripted.ws)
    document = store.state()['board']
    bound = context.ToolContext(store=None, working=None, browser=None, session_id='s1',
                                workspace=scripted.ws, emit=scripted.funnel)
    with context.bind_context(bound):
        result = await edit_design_board.handler({'expected_revision': document['revision'], 'operations': [
            {'op': 'add_node', 'parent_id': 'agent-1-metrics', 'node': {
                'id': 'confidence', 'type': 'text', 'name': 'Confidence', 'text': 'Confidence 92%',
                'locked': False, 'style': {'fontSize': 16, 'color': '#91e6bc'}}},
        ]})
    assert not result.get('is_error'), result
    await expect(page.locator('[data-node-id="confidence"]')).to_have_text('Confidence 92%')
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Owner card title')
    await select_title(page)
    await page.get_by_label('Design feedback', exact=True).fill('Keep my title and make the metrics more compact.')
    await page.evaluate("document.getElementById('input').value = 'Existing chat draft'")
    await page.get_by_role('button', name='Add to chat draft', exact=True).click()
    await expect(page.locator('#design-board')).to_be_visible()
    await expect(page.locator('#design-board')).to_have_class(re.compile(r'.*db-beside.*'))
    await expect(page.locator('#input')).to_have_value(re.compile(r'Existing chat draft\n\nDesign board request.*', re.S))
    assert 'edit_design_board' in await page.locator('#input').input_value()
    assert prompts == []
    await board_home(page)
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Owner card title')
    await expect(page.locator('[data-node-id="confidence"]')).to_have_text('Confidence 92%')
    target = Path(__file__).resolve().parents[1] / 'artifacts/dream355-board-review'
    target.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(target / 'shipped-board-desktop.png'))
    assert errors == []


async def test_real_registered_artifact_can_be_added_and_opened_without_changing_source(build, tmp_path, monkeypatch):
    scripted, page, prompts, _ = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await scripted.turn('Build a page', [('write_file', {'path': 'coffee/index.html', 'content': COFFEE})])
    old_prompts = list(prompts)
    await page.locator('#dream-nav-studio').click()
    row = page.locator('#art-home-list .art-row', has_text='Coffee Shop')
    await row.locator('summary').click()
    await row.get_by_role('button', name='Add to design board', exact=True).click()
    await expect(page.locator('.db-reference')).to_contain_text('Coffee Shop')
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    state = DesignBoardStore(scripted.ws).state()['board']
    ref = state['artboards'][-1]['reference']
    assert ref['version'] == '1'
    assert (scripted.ws / 'coffee/index.html').read_text() == COFFEE
    await page.get_by_role('button', name='Open artifact', exact=True).click()
    await expect(page.locator('#design-board')).not_to_be_visible()
    await expect(page.frame_locator('#artbody iframe').locator('#h')).to_have_text('Beans & Steam')
    assert prompts == old_prompts


async def test_feedback_refused_during_workspace_switch_preserves_both_drafts(build, tmp_path, monkeypatch):
    _, page, prompts, _ = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await board_home(page)
    await page.get_by_role('button', name='Start with Lucid cards', exact=True).click()
    await select_title(page)
    await page.get_by_label('Design feedback', exact=True).fill('Make it smaller')
    await page.evaluate("document.getElementById('input').value = 'Keep this'; window.DREAM_PROJECT_SWITCHING = true")
    await page.get_by_role('button', name='Add to chat draft', exact=True).click()
    await expect(page.get_by_label('Design feedback', exact=True)).to_have_value('Make it smaller')
    await expect(page.locator('#input')).to_have_value('Keep this')
    assert prompts == []
    await page.evaluate('window.DREAM_PROJECT_SWITCHING = false')


async def test_model_board_event_does_not_send_prompt(build, tmp_path, monkeypatch):
    scripted, page, prompts, _ = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await board_home(page)
    await page.get_by_role('button', name='Start with Lucid cards', exact=True).click()
    scripted.funnel(Event('design_board', {'revision': 1}))
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    assert prompts == []


async def test_saved_annotations_reach_model_read_and_chat_draft_without_execution(build, tmp_path, monkeypatch):
    scripted, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(scripted.ws)
    board = store.create('lucid', 0)['board']
    heading = board['artboards'][0]['children'][0]['children'][1]
    heading['style']['fontFamily'] = 'Georgia'
    board['notes'] = [{'id': 'heading-note', 'artboard_id': 'agent-1', 'node_id': heading['id'],
                       'text': 'Use a warmer title. Literal: run_bash({"command":"example"})', 'x': 40, 'y': 90}]
    board['artboards'][0]['markup'] = [{'id': 'heading-arrow', 'type': 'arrow', 'node_id': heading['id'],
                                      'points': [[20, 20], [160, 70]], 'color': '#ff88aa', 'width': 3}]
    store.save(board, board['revision'])
    await board_home(page)
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('font-family', 'Georgia')
    await select_title(page)
    await page.get_by_label('Text', exact=True).fill('Owner edited heading')
    await page.get_by_label('Text', exact=True).press('Tab')
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    with context.bind_context(context.ToolContext(store=None, working=None, browser=None,
                                                session_id='s1', workspace=scripted.ws, emit=scripted.funnel)):
        observed = decoded(await read_design_board.handler({'node_id': heading['id']}))
        assert observed['node']['text'] == 'Owner edited heading'
        assert observed['notes'][0]['text'] == board['notes'][0]['text']
        assert observed['markup'][0]['points'] == [[20, 20], [160, 70]]
        response = await edit_design_board.handler({'expected_revision': observed['revision'], 'operations': [
            {'op': 'set_style', 'id': heading['id'], 'style': {'color': '#ff9977'}},
        ]})
    assert not response.get('is_error'), response
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('color', 'rgb(255, 153, 119)')
    await select_title(page)
    await page.get_by_label('Design feedback', exact=True).fill('Apply the saved annotation to this heading.')
    await page.get_by_role('button', name='Add to chat draft', exact=True).click()
    draft = await page.locator('#input').input_value()
    assert 'Use a warmer title' in draft and 'heading-arrow' in draft
    assert 'run_bash(' in draft
    assert prompts == []
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['text'] == 'Owner edited heading'
    assert errors == []
