"""Layers stay on the right; real card drags stop at the visible canvas edges."""
from pathlib import Path

import pytest
from playwright.async_api import expect

from dream import config
from test_chat_artifact_panel import build as _build
from test_design_board_ui import board as _board, create, saved

board = _board
build = _build
SHOTS = Path('artifacts/dream380-board-boundaries')


async def bounds(page, selector):
    box = await page.locator(selector).bounding_box()
    assert box is not None, selector
    return box


async def layout_settled(page):
    await page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')


async def reachable_title(page):
    """Pan through the public wheel path, without changing saved card positions."""
    view = await bounds(page, '.db-viewport')
    card = await bounds(page, '.db-artboard:first-child')
    await page.mouse.move(view['x'] + 3, view['y'] + 3)
    await page.mouse.wheel(card['x'] - view['x'] - 80, card['y'] - view['y'] - 60)
    await layout_settled(page)
    return await bounds(page, '.db-artboard:first-child .db-artboard-title')


async def drag_to_wall(page):
    title = await reachable_title(page)
    await page.mouse.move(title['x'] + 30, title['y'] + 8)
    await page.mouse.down()
    await page.mouse.move(1, 1, steps=8)
    view = await bounds(page, '.db-viewport')
    card = await bounds(page, '.db-artboard:first-child')
    # Includes the title, not just the card body below it. Inspect mid-gesture.
    assert view['x'] + 7.5 <= card['x'] <= view['x'] + 30, (view, card)
    assert view['y'] + 7.5 <= card['y'] <= view['y'] + 30, (view, card)
    await page.mouse.up()
    await saved(page)
    return view, card


@pytest.mark.parametrize('width', [1440, 900, 480])
async def test_layers_use_right_edge_at_every_editor_width(board, width):
    page, store, state = board
    await page.set_viewport_size({'width': width, 'height': 960})
    await create(page)
    await layout_settled(page)
    before = store.path.read_bytes()
    compact = width < 1100
    if compact:
        await page.get_by_role('button', name='Layers', exact=True).click()
    await expect(page.locator('.db-layers')).to_be_visible()
    await expect(page.get_by_role('button', name='Layers', exact=True)).to_have_attribute('aria-pressed', 'true')
    tree = await bounds(page, '.db-layers')
    view = await bounds(page, '.db-viewport')
    if compact:
        assert abs(tree['x'] + tree['width'] - view['x'] - view['width']) <= 1
        assert tree['width'] <= view['width'] * .85 + 1
        await page.get_by_role('button', name='Properties', exact=True).click()
        await expect(page.locator('.db-layers')).not_to_be_visible()
        await expect(page.locator('.db-inspector')).to_be_visible()
        await page.keyboard.press('Escape')
        await expect(page.locator('.db-inspector')).not_to_be_visible()
        await expect(page.get_by_role('button', name='Properties', exact=True)).to_have_attribute('aria-pressed', 'false')
        await expect(page.locator('#design-board')).to_be_visible()
    else:
        assert tree['x'] >= view['x'] + view['width'] - 1
        inspector = await bounds(page, '.db-inspector')
        assert inspector['x'] >= tree['x'] + tree['width'] - 1
        await page.get_by_role('button', name='Layers', exact=True).click()
        await expect(page.locator('.db-layers')).not_to_be_visible()
        await expect(page.get_by_role('button', name='Layers', exact=True)).to_have_attribute('aria-pressed', 'false')
        expanded = await bounds(page, '.db-viewport')
        assert expanded['x'] == view['x'] and expanded['width'] > view['width']
        await page.get_by_role('button', name='Layers', exact=True).click()
        await page.get_by_role('button', name='Properties', exact=True).click()
        await expect(page.locator('.db-inspector')).not_to_be_visible()
        assert (await bounds(page, '.db-layers'))['x'] > view['x']
    assert store.path.read_bytes() == before
    assert state['errors'] == []
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / f'panels-{width}.png'))


@pytest.mark.parametrize('zoom_steps', [-3, 0, 2])
async def test_drag_walls_follow_pan_and_zoom_and_preserve_undo(board, zoom_steps):
    page, store, state = board
    await create(page)
    initial = store.state()['board']
    zoom_button = page.locator('.db-zoom').get_by_role('button', name='−' if zoom_steps < 0 else '+', exact=True)
    for _ in range(abs(zoom_steps)):
        await zoom_button.click()
    await drag_to_wall(page)
    current = store.state()['board']
    assert current['revision'] == initial['revision'] + 1
    assert current['artboards'][1:] == initial['artboards'][1:]
    assert current['artboards'][0]['children'] == initial['artboards'][0]['children']
    assert current['artboards'][0]['x'] % 8 == current['artboards'][0]['y'] % 8 == 0
    # A second outward drag at the same wall is not another edit/history entry.
    title = await bounds(page, '.db-artboard:first-child .db-artboard-title')
    await page.mouse.move(title['x'] + 30, title['y'] + 8)
    await page.mouse.down()
    await page.mouse.move(1, 1, steps=5)
    await page.mouse.up()
    await saved(page)
    assert store.state()['board'] == current
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('.db-status')).to_have_text('Edit undone')
    assert store.state()['board']['artboards'] == initial['artboards']
    await page.get_by_role('button', name='Redo board edit').click()
    await expect(page.locator('.db-status')).to_have_text('Edit restored')
    assert store.state()['board']['artboards'] == current['artboards']
    assert state['errors'] == []


async def test_canceled_boundary_drag_does_not_save(board):
    page, store, state = board
    await create(page)
    title = await reachable_title(page)
    before = store.path.read_bytes()
    await page.mouse.move(title['x'] + 30, title['y'] + 8)
    await page.mouse.down()
    await page.mouse.move(1, 1, steps=8)
    await page.keyboard.press('Escape')
    await page.mouse.up()
    await expect(page.locator('#design-board')).to_be_visible()
    assert store.path.read_bytes() == before
    assert state['errors'] == []


@pytest.mark.parametrize('zoom_steps', [-3, 0, 2])
async def test_wall_reversal_moves_immediately_before_release(board, zoom_steps):
    page, store, state = board
    await create(page)
    zoom = page.locator('.db-zoom').get_by_role('button', name='−' if zoom_steps < 0 else '+', exact=True)
    for _ in range(abs(zoom_steps)):
        await zoom.click()
    title = await reachable_title(page)
    before = store.path.read_bytes()
    await page.mouse.move(title['x'] + 30, title['y'] + 8)
    await page.mouse.down()
    await page.mouse.move(1, 1, steps=8)
    at_wall = await bounds(page, '.db-artboard:first-child')
    await page.mouse.move(49, 49, steps=8)
    inward = await bounds(page, '.db-artboard:first-child')
    assert 30 <= inward['x'] - at_wall['x'] <= 65, (at_wall, inward)
    assert 30 <= inward['y'] - at_wall['y'] <= 65, (at_wall, inward)
    # Rebasing a boundary must not change the original cancellation checkpoint.
    await page.keyboard.press('Escape')
    await page.mouse.up()
    assert store.path.read_bytes() == before
    assert state['errors'] == []


async def test_split_chat_has_right_layers_and_card_wall_with_draft_intact(build, tmp_path, monkeypatch):
    _, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await page.set_viewport_size({'width': 1440, 'height': 960})
    await page.locator('#input').fill('Keep my Chat draft')
    await page.locator('#chat-design-board').click()
    await page.get_by_role('button', name='Start with Lucid cards', exact=True).click()
    await saved(page)
    await page.get_by_role('button', name='Layers', exact=True).click()
    await layout_settled(page)
    tree = await bounds(page, '.db-layers')
    view = await bounds(page, '.db-viewport')
    chat = await bounds(page, '#input')
    assert abs(tree['x'] + tree['width'] - view['x'] - view['width']) <= 1
    assert chat['x'] + chat['width'] < view['x']
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'split-right-layers.png'))
    await page.keyboard.press('Escape')
    view, card = await drag_to_wall(page)
    assert card['x'] > chat['x'] + chat['width']
    await expect(page.locator('#input')).to_have_value('Keep my Chat draft')
    await page.screenshot(path=str(SHOTS / 'split-wall-and-ceiling.png'))
    await page.get_by_role('button', name='Expand board', exact=True).click()
    await layout_settled(page)
    await page.screenshot(path=str(SHOTS / 'expanded-right-layers.png'))
    assert prompts == [] and errors == []


async def test_wide_split_keeps_right_layers_accessible_and_indicators_accurate(build, tmp_path, monkeypatch):
    _, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await page.set_viewport_size({'width': 2560, 'height': 1100})
    await page.locator('#input').fill('Wide split draft')
    await page.locator('#chat-design-board').click()
    await page.get_by_role('button', name='Start with Lucid cards', exact=True).click()
    await saved(page)
    await layout_settled(page)
    assert not await page.locator('#design-board').evaluate("n => n.classList.contains('db-compact')")
    await expect(page.locator('.db-layers')).to_be_visible()
    await expect(page.get_by_role('button', name='Layers', exact=True)).to_have_attribute('aria-pressed', 'true')
    view = await bounds(page, '.db-viewport')
    tree = await bounds(page, '.db-layers')
    inspector = await bounds(page, '.db-inspector')
    assert tree['x'] >= view['x'] + view['width'] - 1
    assert inspector['x'] >= tree['x'] + tree['width'] - 1
    await page.get_by_role('button', name='Layers', exact=True).click()
    await expect(page.locator('.db-layers')).not_to_be_visible()
    await expect(page.get_by_role('button', name='Layers', exact=True)).to_have_attribute('aria-pressed', 'false')
    assert (await bounds(page, '.db-viewport'))['width'] > view['width']
    await page.get_by_role('button', name='Layers', exact=True).click()
    await expect(page.locator('.db-layers')).to_be_visible()
    await expect(page.get_by_role('button', name='Layers', exact=True)).to_have_attribute('aria-pressed', 'true')
    await expect(page.locator('#input')).to_have_value('Wide split draft')
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'wide-split-right-panels.png'))
    assert prompts == [] and errors == []
