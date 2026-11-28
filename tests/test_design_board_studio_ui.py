"""Private real-HTTP browser journeys for the structured studio; no model is loaded."""
import io
import re
from pathlib import Path

import pytest
from PIL import Image
from playwright.async_api import expect

from dream import config
from dream.gui.design_board import DesignBoardStore
from test_chat_artifact_panel import build as _build

build = _build
SHOTS = Path('artifacts/dream362-studio')


@pytest.fixture
async def studio(build, tmp_path, monkeypatch):
    scripted, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await page.set_viewport_size({'width': 1440, 'height': 960})
    store = DesignBoardStore(scripted.ws)
    yield scripted, page, store, prompts, errors
    assert prompts == []
    assert errors == []


async def open_board(page):
    await page.evaluate('DreamDesignBoard.open()')
    await expect(page.locator('.db-status')).to_have_text('All changes saved')


async def saved(page):
    await expect(page.locator('.db-status')).to_have_text('All changes saved')


async def select(page, node):
    layer = page.locator(f'[data-layer-id="{node}"]')
    if not await layer.is_visible():
        await page.get_by_role('button', name='Layers', exact=True).click()
    await layer.click()


async def more(page, name):
    await page.get_by_role('button', name='More', exact=True).click()
    await page.locator('.db-more-menu').get_by_role('button', name=name, exact=True).click()


def image_bytes():
    buffer = io.BytesIO()
    Image.new('RGB', (320, 200), '#7947a8').save(buffer, format='PNG')
    return buffer.getvalue()


async def upload_image(page):
    await more(page, 'Import files')
    await page.get_by_label('Design file', exact=True).set_input_files(
        {'name': 'sample.png', 'mimeType': 'image/png', 'buffer': image_bytes()})
    await page.get_by_role('button', name='Preview file', exact=True).click()
    await expect(page.get_by_role('button', name='Add to board', exact=True)).to_be_enabled()


async def test_responsive_preview_does_not_write_and_phone_override_is_local(studio):
    _, page, store, _, _ = studio
    store.create('lucid', 0)
    await open_board(page)
    await select(page, 'agent-1-title')
    original = store.path.read_bytes()
    for size in ('tablet', 'phone', 'desktop', 'base'):
        await page.get_by_label('Display size').select_option(size)
    assert store.path.read_bytes() == original
    await page.get_by_label('Edit style for').select_option('phone')
    await expect(page.locator('.db-style-scope')).to_have_text('Editing: Phone only')
    await page.get_by_label('Font size', exact=True).fill('22')
    await page.get_by_label('Font size', exact=True).press('Tab')
    await saved(page)
    node = store.state()['board']['artboards'][0]['children'][0]['children'][1]
    assert node['id'] == 'agent-1-title'
    assert node['responsive']['phone']['fontSize'] == 22
    assert node['style']['fontSize'] != 22
    await page.get_by_label('Display size').select_option('phone')
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('font-size', '22px')
    await expect(page.locator('.db-artboard').first).to_have_css('width', '390px')
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'responsive-phone-desktop.png'))


async def test_image_import_preview_confirm_crop_and_asset_library(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    revision = store.state()['board']['revision']
    await upload_image(page)
    assert store.state()['board']['revision'] == revision
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    document = store.state()['board']
    imported = document['artboards'][-1]['children'][0]
    await select(page, imported['id'])
    await page.get_by_label('Alternative text', exact=True).fill('Purple sample')
    await page.get_by_label('Alternative text', exact=True).press('Tab')
    await saved(page)
    await page.get_by_role('button', name='Crop image', exact=True).click()
    for label in ('Left (%)', 'Top (%)', 'Width (%)', 'Height (%)'):
        await expect(page.get_by_role('spinbutton', name='Crop '+label, exact=True)).to_be_visible()
        await expect(page.locator('.db-task-dialog label').filter(has=page.get_by_role('spinbutton', name='Crop '+label, exact=True)).locator('span')).to_have_text(label)
    await page.get_by_role('spinbutton', name='Crop Left (%)', exact=True).fill('75')
    await page.get_by_role('button', name='Apply crop', exact=True).click()
    await expect(page.locator('.db-task-error')).to_contain_text('inside the image')
    await page.get_by_role('spinbutton', name='Crop Left (%)', exact=True).fill('10')
    assert await page.locator('.db-crop-outline').evaluate('(n)=>n.style.left') == '10%'
    await expect(page.locator('.db-task-error')).to_have_count(0)
    await page.get_by_role('spinbutton', name='Crop Width (%)', exact=True).fill('80')
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'image-crop-preview.png'))
    await page.get_by_role('button', name='Apply crop', exact=True).click()
    await saved(page)
    await expect(page.locator('.db-image img')).to_have_attribute('alt', 'Purple sample')
    assert await page.locator('.db-image img').evaluate('(img)=>img.complete&&img.naturalWidth>0')
    await more(page, 'Asset library')
    await expect(page.get_by_role('button', name='Insert image', exact=True)).to_have_count(1)
    await page.get_by_role('button', name='Insert image', exact=True).click()
    await saved(page)
    assert len(store.state()['board']['artboards'][-1]['children']) == 2


async def test_import_unsupported_and_stale_confirmation_keep_current_board(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    await more(page, 'Import files')
    await page.get_by_label('Design file').set_input_files(
        {'name': 'source.psd', 'mimeType': 'application/octet-stream', 'buffer': b'not a supported file'})
    await page.get_by_role('button', name='Preview file', exact=True).click()
    await expect(page.locator('.db-task-error')).to_contain_text('Export layered artwork')
    await page.get_by_role('button', name='Close panel', exact=True).click()
    await upload_image(page)
    current = store.state()['board']
    current['title'] = 'Later manual edit'
    store.save(current, current['revision'])
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-error')).to_be_visible()
    assert store.state()['board']['title'] == 'Later manual edit'
    assert len(store.state()['board']['artboards']) == 1


async def test_named_version_compare_restore_cancel_then_undo(studio):
    _, page, store, _, _ = studio
    store.create('lucid', 0)
    await open_board(page)
    await more(page, 'Named versions')
    await page.get_by_label('Version name').fill('First design')
    await page.get_by_role('button', name='Save version', exact=True).click()
    await expect(page.get_by_role('button', name='Compare', exact=True)).to_have_count(1)
    await page.get_by_role('button', name='Close panel', exact=True).click()
    await select(page, 'agent-1-title')
    await page.get_by_label('Text', exact=True).fill('A revised title')
    await page.get_by_label('Text', exact=True).press('Tab')
    await saved(page)
    await more(page, 'Named versions')
    await page.get_by_role('button', name='Compare', exact=True).click()
    await page.get_by_role('button', name='Saved version', exact=True).click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).not_to_have_text('A revised title')
    await page.get_by_role('button', name='Current board', exact=True).click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('A revised title')
    page.once('dialog', lambda dialog: dialog.dismiss())
    await page.get_by_role('button', name='Restore this version', exact=True).click()
    await expect(page.get_by_role('button', name='Close comparison', exact=True)).to_be_visible()
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Restore this version', exact=True).click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).not_to_have_text('A revised title')
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('A revised title')


def prototype_board(store):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [
        {'id': 'content', 'type': 'group', 'name': 'Mock content', 'locked': False,
         'style': {}, 'children': [{'id': 'dialog-text', 'type': 'text', 'name': 'Dialog text',
                                    'locked': False, 'style': {}, 'text': 'Preview content'}]},
        {'id': 'toggle', 'type': 'control', 'name': 'Toggle content', 'locked': False,
         'style': {}, 'control': {'kind': 'button', 'label': 'Toggle content',
                                 'action': {'type': 'toggle', 'target_id': 'content'}}},
        {'id': 'dialog', 'type': 'control', 'name': 'Open dialog', 'locked': False,
         'style': {}, 'control': {'kind': 'button', 'label': 'Open dialog',
                                 'action': {'type': 'dialog', 'target_id': 'content'}}}]
    return store.save(document, 1)['board']


async def test_prototype_toggle_dialog_reset_are_temporary(studio):
    _, page, store, _, _ = studio
    prototype_board(store)
    await open_board(page)
    original = store.path.read_bytes()
    await page.get_by_role('button', name='Preview', exact=True).click()
    await page.locator('.db-world').get_by_role('button', name='Toggle content', exact=True).click()
    await expect(page.locator('.db-world').get_by_role('button', name='Toggle content', exact=True)).to_be_focused()
    await expect(page.locator('[data-node-id="content"]')).not_to_be_visible()
    await page.locator('.db-world').get_by_role('button', name='Open dialog', exact=True).click()
    await expect(page.get_by_role('dialog', name='Prototype dialog')).to_contain_text('Preview content')
    await page.get_by_role('button', name='Dismiss preview', exact=True).click()
    await page.get_by_role('button', name='Reset preview', exact=True).click()
    await expect(page.locator('[data-node-id="content"]')).to_be_visible()
    assert store.path.read_bytes() == original


async def test_design_checks_focus_and_only_stage_ai_request(studio):
    _, page, store, prompts, _ = studio
    document = store.create('lucid', 0)['board']
    title = document['artboards'][0]['children'][0]['children'][1]
    title['style'].update(color='#111118', background='#111118')
    store.save(document, 1)
    await open_board(page)
    await page.locator('#input').fill('Preserve this existing draft')
    original = store.path.read_bytes()
    await more(page, 'Check design')
    await expect(page.get_by_role('button', name='Show layer')).not_to_have_count(0)
    await page.get_by_role('button', name='Show layer').first.click()
    await expect(page.locator('[data-node-id="'+title['id']+'"]')).to_have_class(re.compile('.*db-selected.*'))
    await more(page, 'Check design')
    await page.get_by_role('button', name='Ask Dream to review', exact=True).click()
    await expect(page.locator('#input')).to_have_value(re.compile('Preserve this existing draft.*', re.S))
    assert store.path.read_bytes() == original and prompts == []


async def test_linked_component_sync_keeps_overrides_and_copy_has_new_ids(studio):
    _, page, store, _, _ = studio
    store.create('lucid', 0)
    await open_board(page)
    await select(page, 'agent-1-title')
    await more(page, 'Components')
    await page.get_by_label('Component name', exact=True).fill('Agent heading')
    await page.get_by_label('State name', exact=True).fill('invalid spaces')
    await page.get_by_role('button', name='Save component', exact=True).click()
    await expect(page.locator('.db-task-error')).to_contain_text('start with a letter')
    assert store.state()['library'] == []
    await page.get_by_label('State name', exact=True).fill('default')
    await page.get_by_role('button', name='Save component', exact=True).click()
    await expect(page.get_by_role('button', name='Insert instance', exact=True)).to_have_count(1)
    await page.get_by_role('button', name='Insert instance', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    definition_group = store.state()['board']['artboards'][0]['children'][0]
    instance = definition_group['children'][-1]
    assert instance['component']['state'] == 'default'
    await page.get_by_label('Text', exact=True).fill('Owner override')
    await page.get_by_label('Text', exact=True).press('Tab')
    await saved(page)
    await select(page, 'agent-1-title')
    await page.get_by_label('Text color', exact=True).fill('#ffbb44')
    await page.get_by_label('Text color', exact=True).press('Tab')
    await saved(page)
    await more(page, 'Components')
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Update component', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_contain_text('Version 2')
    await page.get_by_role('button', name='Close panel', exact=True).click()
    await select(page, instance['id'])
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Sync component', exact=True).click()
    await expect(page.get_by_label('Text', exact=True)).to_have_value('Owner override')
    await expect(page.get_by_label('Text color', exact=True)).to_have_value('#ffbb44')
    await page.locator('.db-selection-tools').get_by_role('button', name='Duplicate', exact=True).click()
    await saved(page)
    siblings = store.state()['board']['artboards'][0]['children'][0]['children']
    copied = siblings[-1]
    assert copied['id'] != instance['id']
    assert copied['component']['node_ids'] != instance['component']['node_ids']
    assert copied['text'] == 'Owner override'


async def test_source_mapping_reviews_then_applies_and_restores_only_explicitly(studio):
    scripted, page, store, _, _ = studio
    source = scripted.ws / 'card.html'
    original = '<h1>Old heading</h1>\n'
    source.write_text(original)
    store.create('lucid', 0)
    await open_board(page)
    await select(page, 'agent-1-title')
    await page.get_by_role('button', name='Connect to source', exact=True).click()
    await page.get_by_label('Relative source path').fill('card.html')
    await page.get_by_label('Component name', exact=True).fill('Card title')
    await page.get_by_label('Exact source anchor').fill('Old heading')
    await page.get_by_role('button', name='Save source connection', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    assert source.read_text() == original
    await page.get_by_role('button', name='Review source change', exact=True).click()
    await expect(page.get_by_label('Proposed source diff')).to_contain_text('Builder')
    assert source.read_text() == original
    page.once('dialog', lambda dialog: dialog.dismiss())
    await page.get_by_role('button', name='Apply reviewed source change', exact=True).click()
    assert source.read_text() == original
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Apply reviewed source change', exact=True).click()
    await expect(page.get_by_role('button', name='Restore previous source', exact=True)).to_be_visible()
    assert source.read_text() == '<h1>Builder</h1>\n'
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Restore previous source', exact=True).click()
    await expect(page.locator('.db-status')).to_contain_text('Previous source restored')
    assert source.read_text() == original


async def test_source_apply_refuses_file_changed_after_review(studio):
    scripted, page, store, _, _ = studio
    source = scripted.ws / 'card.html'
    source.write_text('<h1>Old heading</h1>\n')
    document = store.create('lucid', 0)['board']
    # Bind through the actual source API, then review through the UI.
    await open_board(page)
    await select(page, 'agent-1-title')
    await page.get_by_role('button', name='Connect to source', exact=True).click()
    await page.get_by_label('Relative source path').fill('card.html')
    await page.get_by_label('Component name', exact=True).fill('Card')
    await page.get_by_label('Exact source anchor').fill('Old heading')
    await page.get_by_role('button', name='Save source connection', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    await page.get_by_role('button', name='Review source change', exact=True).click()
    await expect(page.get_by_label('Proposed source diff')).to_be_visible()
    source.write_text('<h1>New manual source</h1>\n')
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Apply reviewed source change', exact=True).click()
    await expect(page.locator('.db-task-error')).to_be_visible()
    assert source.read_text() == '<h1>New manual source</h1>\n'
    assert store.state()['board']['revision'] > document['revision']


async def test_imported_free_frame_drags_undoes_and_image_exports_offline(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    await upload_image(page)
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    original = store.state()['board']['artboards'][-1]['children'][0]
    await select(page, original['id'])
    await page.get_by_role('button', name='Fit selection', exact=True).click()
    layer = page.locator('[data-node-id="'+original['id']+'"]')
    rect = await layer.bounding_box()
    await page.mouse.move(rect['x'] + 25, rect['y'] + 25)
    await page.mouse.down()
    await page.mouse.move(rect['x'] + 70, rect['y'] + 60, steps=5)
    await page.mouse.up()
    await saved(page)
    moved = store.state()['board']['artboards'][-1]['children'][0]
    assert moved['frame']['x'] > original['frame']['x']
    assert moved['frame']['y'] > original['frame']['y']
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.get_by_label('Frame x', exact=True)).to_have_value(str(original['frame']['x']))
    async with page.expect_download() as downloading:
        await more(page, 'Export HTML')
    export = Path(await (await downloading.value).path()).read_text()
    assert 'data:image/png;base64,' in export and 'blob:' not in export
    offline = await page.context.browser.new_page()
    await offline.set_content(export)
    image = offline.locator('img')
    await expect(image).to_have_attribute('alt', 'sample.png')
    assert await image.evaluate('(img)=>img.complete&&img.naturalWidth===320')
    await offline.close()


async def test_file_preview_selection_change_requires_new_confirmation(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    await upload_image(page)
    await page.get_by_label('File format', exact=True).select_option('pdf')
    await expect(page.get_by_role('button', name='Add to board', exact=True)).to_be_disabled()
    assert len(store.state()['board']['artboards']) == 1


async def test_powerpoint_import_is_editable_and_narrow_panels_stay_usable(studio):
    from pptx import Presentation
    from pptx.util import Inches

    _, page, store, _, _ = studio
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1)).text = 'Editable deck heading'
    buffer = io.BytesIO()
    deck.save(buffer)
    store.create('blank', 0)
    await open_board(page)
    await more(page, 'Import files')
    await page.get_by_label('File format').select_option('slides')
    await page.get_by_label('Design file').set_input_files(
        {'name': 'example.pptx', 'mimeType': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
         'buffer': buffer.getvalue()})
    await page.get_by_role('button', name='Preview file', exact=True).click()
    await expect(page.locator('.db-file-summary')).to_contain_text('Supported objects are editable')
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    imported = store.state()['board']['artboards'][-1]['children'][0]
    await select(page, imported['id'])
    await page.get_by_label('Text', exact=True).fill('Edited in Dream')
    await page.get_by_label('Text', exact=True).press('Tab')
    await saved(page)
    assert store.state()['board']['artboards'][-1]['children'][0]['text'] == 'Edited in Dream'
    for width in (900, 480):
        await page.set_viewport_size({'width': width, 'height': 900})
        await more(page, 'Import files')
        dialog = page.get_by_role('dialog', name='Import files')
        bounds = await dialog.bounding_box()
        assert bounds['x'] >= 0 and bounds['x'] + bounds['width'] <= width
        await expect(page.get_by_label('Design file')).to_be_visible()
        SHOTS.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(SHOTS / f'import-files-{width}.png'))
        await page.get_by_role('button', name='Close panel', exact=True).press('Escape')
        await expect(page.locator('.db-task-dialog')).to_have_count(0)


async def test_free_group_and_ungroup_preserve_visual_coordinates_and_annotations(studio):
    _, page, store, _, _ = studio
    document = store.create('blank', 0)['board']
    a = document['artboards'][0]
    a['layout'] = 'free'
    a['children'] = [
        {'id': 'free-a', 'type': 'text', 'name': 'A', 'locked': False, 'style': {}, 'text': 'One',
         'frame': {'x': 50, 'y': 40, 'width': 90, 'height': 50}},
        {'id': 'free-b', 'type': 'text', 'name': 'B', 'locked': False, 'style': {}, 'text': 'Two',
         'frame': {'x': 180, 'y': 80, 'width': 90, 'height': 50}}]
    document['notes'] = [{'id': 'note-a', 'artboard_id': a['id'], 'node_id': 'free-a', 'text': 'Keep attached'}]
    store.save(document, 1)
    await open_board(page)
    await select(page, 'free-a')
    await page.locator('[data-layer-id="free-b"]').click(modifiers=['Shift'])
    await page.locator('.db-selection-tools').get_by_role('button', name='Arrange', exact=True).click()
    await page.get_by_role('button', name='Group layers', exact=True).click()
    await saved(page)
    grouped = store.state()['board']['artboards'][0]['children'][0]
    assert grouped['frame'] == {'x': 50, 'y': 40, 'width': 220, 'height': 90}
    assert grouped['children'][1]['frame']['x'] == 130
    await page.locator('.db-selection-tools').get_by_role('button', name='Arrange', exact=True).click()
    await page.get_by_role('button', name='Ungroup', exact=True).click()
    await saved(page)
    restored = store.state()['board']
    assert restored['artboards'][0]['children'] == a['children']
    assert restored['notes'] == document['notes']


async def test_prototype_close_button_navigation_and_copy_target_remapping(studio):
    _, page, store, _, _ = studio
    document = prototype_board(store)
    group = document['artboards'][0]['children'][0]
    group['children'].append({'id': 'close-dialog', 'type': 'control', 'name': 'Close dialog', 'locked': False,
                              'style': {}, 'control': {'kind': 'button', 'label': 'Close dialog',
                                                      'action': {'type': 'close', 'target_id': 'content'}}})
    store.save(document, document['revision'])
    await open_board(page)
    await select(page, document['artboards'][0]['id'])
    await page.locator('.db-selection-tools').get_by_role('button', name='Duplicate', exact=True).click()
    await saved(page)
    copy_board = store.state()['board']['artboards'][-1]
    copied_group = copy_board['children'][0]
    assert copied_group['children'][-1]['control']['action']['target_id'] == copied_group['id']
    assert copy_board['children'][2]['control']['action']['target_id'] == copied_group['id']
    await select(page, document['artboards'][0]['id'])
    await page.get_by_role('button', name='Fit selection', exact=True).click()
    original = store.path.read_bytes()
    await page.get_by_role('button', name='Preview', exact=True).click()
    await page.locator('[data-artboard-id="'+document['artboards'][0]['id']+'"]') .get_by_role('button', name='Open dialog', exact=True).click()
    dialog = page.get_by_role('dialog', name='Prototype dialog')
    await dialog.get_by_role('button', name='Close dialog', exact=True).click()
    await expect(dialog).to_have_count(0)
    assert store.path.read_bytes() == original


async def test_unsafe_svg_fails_without_board_change_and_drop_stages_file(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    original = store.path.read_bytes()
    await more(page, 'Import files')
    await page.get_by_label('Design file').set_input_files({'name': 'active.svg', 'mimeType': 'image/svg+xml',
        'buffer': b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'})
    await page.get_by_role('button', name='Preview file', exact=True).click()
    await expect(page.locator('.db-task-error')).to_be_visible()
    await expect(page.get_by_role('button', name='Add to board', exact=True)).to_be_disabled()
    assert store.path.read_bytes() == original
    await page.get_by_role('button', name='Close panel', exact=True).click()
    await page.locator('#design-board').evaluate('''node=>{
      const data=new DataTransfer();data.items.add(new File(['example'],'dropped.pdf',{type:'application/pdf'}));
      node.dispatchEvent(new DragEvent('drop',{bubbles:true,dataTransfer:data}));
    }''')
    await expect(page.locator('.db-file-summary')).to_contain_text('dropped.pdf · dropped file selected')
    assert store.path.read_bytes() == original


async def test_prototype_action_editor_navigates_without_writing_in_preview(studio):
    _, page, store, _, _ = studio
    document = prototype_board(store)
    import copy
    second = copy.deepcopy(document['artboards'][0])
    second.update(id='destination', title='Destination', x=1000, children=[])
    document['artboards'].append(second)
    store.save(document, document['revision'])
    await open_board(page)
    await select(page, 'dialog')
    await page.get_by_label('Preview action', exact=True).select_option('navigate')
    await page.get_by_label('Action target', exact=True).select_option('destination')
    await page.get_by_role('button', name='Save preview action', exact=True).click()
    await saved(page)
    assert store.state()['board']['artboards'][0]['children'][2]['control']['action'] == {
        'type': 'navigate', 'target_id': 'destination'}
    await page.get_by_role('button', name='Fit selection', exact=True).click()
    original = store.path.read_bytes()
    await page.get_by_role('button', name='Preview', exact=True).click()
    await page.locator('.db-world').get_by_role('button', name='Open dialog', exact=True).click()
    await expect(page.locator('[data-artboard-id="destination"]')).to_have_class(re.compile('.*db-preview-active.*'))
    await expect(page.locator('.db-status')).to_have_text('Preview · Destination')
    assert store.path.read_bytes() == original


async def test_deleted_component_definition_preserves_instance_and_disables_sync(studio):
    _, page, store, _, _ = studio
    document = store.create('lucid', 0)['board']
    document = store.component_save('Heading', 'agent-1-title', document['revision'])['board']
    definition = store.state()['library'][0]
    result = store.component_insert(definition['id'], 'agent-1-header', document['revision'])
    instance_id = result['inserted_ids'][0]
    await open_board(page)
    await select(page, instance_id)
    original = store.state()['board']
    await more(page, 'Components')
    page.once('dialog', lambda dialog: dialog.dismiss())
    await page.get_by_role('button', name='Delete component', exact=True).click()
    assert len(store.state()['library']) == 1
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Delete component', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_contain_text('No linked components saved yet')
    await page.get_by_role('button', name='Close panel', exact=True).click()
    await expect(page.get_by_role('button', name='Sync component', exact=True)).to_be_disabled()
    await expect(page.locator('.db-inspector')).to_contain_text('definition is unavailable')
    current = store.state()['board']
    assert current['artboards'] == original['artboards']


async def bind_heading_source(page):
    await select(page, 'agent-1-title')
    await page.get_by_role('button', name='Connect to source', exact=True).click()
    await page.get_by_label('Relative source path').fill('card.html')
    await page.get_by_label('Component name', exact=True).fill('Card heading')
    await page.get_by_label('Exact source anchor').fill('Old heading')
    await page.get_by_role('button', name='Save source connection', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)


async def test_source_backups_survive_reload_review_cancel_and_reject_stale_file(studio):
    scripted, page, store, _, _ = studio
    source = scripted.ws / 'card.html'
    source.write_text('<h1>Old heading</h1>\n')
    store.create('lucid', 0)
    await open_board(page)
    await bind_heading_source(page)
    await page.get_by_role('button', name='Review source change', exact=True).click()
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Apply reviewed source change', exact=True).click()
    await expect(page.get_by_role('button', name='Restore previous source', exact=True)).to_be_visible()
    await page.get_by_role('button', name='Close panel', exact=True).click()
    await page.evaluate('DreamDesignBoard.close()')
    await page.reload()
    await open_board(page)
    await select(page, 'agent-1-title')
    await page.get_by_role('button', name='Saved source backups', exact=True).click()
    await expect(page.get_by_role('button', name='Review restore', exact=True)).to_have_count(1)
    await page.get_by_role('button', name='Review restore', exact=True).click()
    await expect(page.get_by_label('Proposed source restore diff')).to_contain_text('Old heading')
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'saved-source-restore-review.png'))
    page.once('dialog', lambda dialog: dialog.dismiss())
    await page.get_by_role('button', name='Restore reviewed source backup', exact=True).click()
    assert source.read_text() == '<h1>Builder</h1>\n'
    source.write_text('<h1>Manual source change</h1>\n')
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Restore reviewed source backup', exact=True).click()
    await expect(page.locator('.db-task-error')).to_be_visible()
    assert source.read_text() == '<h1>Manual source change</h1>\n'
    await page.get_by_role('button', name='Close panel', exact=True).click()
    await page.get_by_role('button', name='Saved source backups', exact=True).click()
    await page.get_by_role('button', name='Review restore', exact=True).click()
    await expect(page.get_by_label('Proposed source restore diff')).to_contain_text('Manual source change')
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Restore reviewed source backup', exact=True).click()
    await expect(page.get_by_role('button', name='Restore previous source', exact=True)).to_be_visible()
    assert source.read_text() == '<h1>Old heading</h1>\n'


async def test_read_only_preview_shows_source_diff_without_apply(studio):
    scripted, page, store, _, _ = studio
    scripted.srv._design_source_apply = False
    source = scripted.ws / 'card.html'
    source.write_text('<h1>Old heading</h1>\n')
    store.create('lucid', 0)
    await open_board(page)
    await bind_heading_source(page)
    await page.get_by_role('button', name='Review source change', exact=True).click()
    await expect(page.get_by_label('Proposed source diff')).to_contain_text('Builder')
    await expect(page.locator('.db-task-dialog')).to_contain_text('Source writes are disabled')
    await expect(page.get_by_role('button', name='Apply reviewed source change', exact=True)).to_have_count(0)
    assert source.read_text() == '<h1>Old heading</h1>\n'


async def test_portable_board_download_and_import_preserves_images(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    await upload_image(page)
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    before = store.state()['board']
    async with page.expect_download() as downloading:
        await more(page, 'Download portable board')
    download = await downloading.value
    assert download.suggested_filename.endswith('.dreamboard')
    data = Path(await download.path()).read_bytes()
    assert data
    await more(page, 'Import files')
    await page.get_by_label('File format').select_option('bundle')
    await page.get_by_label('Design file').set_input_files(
        {'name': 'portable.dreamboard', 'mimeType': 'application/octet-stream', 'buffer': data})
    await page.get_by_role('button', name='Preview file', exact=True).click()
    await expect(page.get_by_role('button', name='Add to board', exact=True)).to_be_enabled()
    assert store.state()['board'] == before
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    current = store.state()['board']
    assert len(current['artboards']) == 2 * len(before['artboards'])
    await expect(page.locator('.db-image img')).to_have_count(2)
    assert await page.locator('.db-image img').evaluate_all('(images)=>images.every(img=>img.complete&&img.naturalWidth>0)')
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('.db-image img')).to_have_count(1)


async def test_display_fit_uses_preview_size_and_native_geometry_stays_saved(studio):
    _, page, store, _, _ = studio
    document = store.create('blank', 0)['board']
    await open_board(page)
    await page.get_by_label('Display size').select_option('desktop')
    await page.get_by_role('button', name='Fit selection', exact=True).click()
    canvas = await page.locator('.db-viewport').bounding_box()
    artboard = await page.locator('.db-artboard').bounding_box()
    assert artboard['x'] >= canvas['x'] and artboard['x'] + artboard['width'] <= canvas['x'] + canvas['width']
    await expect(page.locator('.db-resize')).to_be_hidden()
    await page.locator('.db-inspector').get_by_label('Width', exact=True).fill('600')
    await page.locator('.db-inspector').get_by_label('Width', exact=True).press('Tab')
    await saved(page)
    await expect(page.locator('.db-artboard')).to_have_css('width', '1280px')
    assert store.state()['board']['artboards'][0]['width'] == 600
    await page.get_by_label('Display size').select_option('base')
    await expect(page.locator('.db-artboard')).to_have_css('width', '600px')
    await expect(page.locator('.db-resize')).to_be_visible()
    assert store.state()['board']['artboards'][0]['height'] == document['artboards'][0]['height']


async def test_new_layers_in_free_artboard_get_draggable_frames_and_undo(studio):
    _, page, store, _, _ = studio
    document = store.create('blank', 0)['board']
    document['artboards'][0]['layout'] = 'free'
    store.save(document, document['revision'])
    await open_board(page)
    await page.get_by_role('button', name='Add element', exact=True).click()
    await page.locator('.db-add-menu').get_by_role('button', name='Heading', exact=True).click()
    await saved(page)
    heading = store.state()['board']['artboards'][0]['children'][0]
    assert heading['frame'] == {'x': 24, 'y': 24, 'width': 240, 'height': 64}
    await expect(page.get_by_label('Frame x', exact=True)).to_have_value('24')
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('[data-node-id]')).to_have_count(0)
    assert store.state()['board']['artboards'][0]['layout'] == 'free'


async def install_delayed_file_bodies(page, path, method):
    await page.evaluate('''({path,method})=>{
      window.assetBodyTest={created:[],revoked:[],pending:[],received:0,finished:0,delay:true};
      const state=window.assetBodyTest,create=URL.createObjectURL.bind(URL),revoke=URL.revokeObjectURL.bind(URL);
      URL.createObjectURL=value=>{const url=create(value);state.created.push(url);return url;};
      URL.revokeObjectURL=url=>{state.revoked.push(url);return revoke(url);};
      const original=window.fetch.bind(window);
      window.fetch=async(...args)=>{const response=await original(...args);
        if(String(args[0]).includes(path)){const read=response[method].bind(response);
          response[method]=async()=>{const value=await read();state.received++;
            if(state.delay)await new Promise(resolve=>state.pending.push(resolve));
            state.finished++;return value;};}
        return response;};
    }''', {'path': path, 'method': method})


async def test_asset_cache_revokes_on_close_and_rejects_pending_body_after_close(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    await install_delayed_file_bodies(page, '/api/design-board/assets/', 'blob')
    await upload_image(page)
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    await page.wait_for_function('assetBodyTest.pending.length===1')
    await page.evaluate('DreamDesignBoard.close()')
    await page.evaluate('assetBodyTest.delay=false;assetBodyTest.pending.splice(0).forEach(resolve=>resolve())')
    await page.wait_for_function('assetBodyTest.finished===1')
    await page.evaluate('()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
    assert await page.evaluate('assetBodyTest.created') == []
    await open_board(page)
    await page.wait_for_function('document.querySelector(".db-image img")?.naturalWidth>0')
    created = await page.evaluate('assetBodyTest.created')
    assert len(created) == 1
    await page.evaluate('DreamDesignBoard.close()')
    assert await page.evaluate('assetBodyTest.revoked') == created
    assert await page.locator('.db-image img').get_attribute('src') is None
    await open_board(page)
    await page.wait_for_function('document.querySelector(".db-image img")?.naturalWidth>0')
    later = await page.evaluate('assetBodyTest.created')
    assert len(later) == 2 and later[0] != later[1]
    await page.evaluate('''()=>{window.DREAM_SESSION={...window.DREAM_SESSION,session_id:'another-session'};
      window.dispatchEvent(new CustomEvent('dream:event',{detail:{m:{kind:'hello',data:{session_id:'another-session'}}}}));}''')
    assert await page.evaluate('assetBodyTest.revoked') == later
    assert store.state()['board']['artboards'][-1]['children'][0]['image']['asset_id']


async def test_file_preview_body_finishing_after_session_change_cannot_enable_import(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    original = store.path.read_bytes()
    await install_delayed_file_bodies(page, '/api/design-board/files/preview', 'json')
    await more(page, 'Import files')
    await page.get_by_label('Design file').set_input_files(
        {'name': 'pending.png', 'mimeType': 'image/png', 'buffer': image_bytes()})
    await page.get_by_role('button', name='Preview file', exact=True).click()
    await page.wait_for_function('assetBodyTest.pending.length===1')
    await page.evaluate('''()=>{
      window.DREAM_SESSION={...window.DREAM_SESSION,session_id:'different-session'};
      window.dispatchEvent(new CustomEvent('dream:event',{detail:{m:{kind:'hello',data:{session_id:'different-session'}}}}));
      assetBodyTest.delay=false;assetBodyTest.pending.splice(0).forEach(resolve=>resolve());
    }''')
    await expect(page.locator('.db-task-error')).to_contain_text('conversation changed')
    await expect(page.get_by_role('button', name='Add to board', exact=True)).to_be_disabled()
    assert store.path.read_bytes() == original


async def test_asset_pending_reload_starts_current_view_request(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    await install_delayed_file_bodies(page, '/api/design-board/assets/', 'blob')
    await upload_image(page)
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    await page.wait_for_function('assetBodyTest.pending.length===1')
    original = store.path.read_bytes()
    await page.evaluate('DreamDesignBoard.reload()')
    await page.wait_for_function('assetBodyTest.pending.length===2')
    await page.evaluate('assetBodyTest.delay=false;assetBodyTest.pending.splice(0).forEach(resolve=>resolve())')
    await page.wait_for_function('document.querySelector(".db-image img")?.naturalWidth>0')
    assert len(await page.evaluate('assetBodyTest.created')) == 1
    assert store.path.read_bytes() == original


async def test_free_frame_drag_commits_pending_properties_field(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    await upload_image(page)
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    original = store.state()['board']['artboards'][-1]['children'][0]
    await select(page, original['id'])
    await page.get_by_role('button', name='Fit selection', exact=True).click()
    await page.get_by_label('Alternative text', exact=True).fill('Pending description')
    layer = page.locator('[data-node-id="'+original['id']+'"]')
    box = await layer.bounding_box()
    await page.mouse.move(box['x'] + 25, box['y'] + 25)
    await page.mouse.down()
    await page.mouse.move(box['x'] + 60, box['y'] + 50, steps=5)
    await page.mouse.up()
    await saved(page)
    changed = store.state()['board']['artboards'][-1]['children'][0]
    assert changed['image']['alt'] == 'Pending description'
    assert changed['frame']['x'] > original['frame']['x']
    assert changed['frame']['y'] > original['frame']['y']


@pytest.mark.parametrize('cancel_drag', [False, True])
async def test_free_frame_cancel_or_click_keeps_pending_property_save(studio, cancel_drag):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    await upload_image(page)
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    original = store.state()['board']['artboards'][-1]['children'][0]
    await select(page, original['id'])
    await page.get_by_role('button', name='Fit selection', exact=True).click()
    await page.get_by_label('Alternative text', exact=True).fill('Keep description after cancel')
    box = await page.locator('[data-node-id="'+original['id']+'"]') .bounding_box()
    await page.mouse.move(box['x'] + 25, box['y'] + 25)
    await page.mouse.down()
    if cancel_drag:
        await page.mouse.move(box['x'] + 60, box['y'] + 50, steps=5)
        await page.keyboard.press('Escape')
    await page.mouse.up()
    await saved(page)
    changed = store.state()['board']['artboards'][-1]['children'][0]
    assert changed['image']['alt'] == 'Keep description after cancel'
    assert changed['frame'] == original['frame']


@pytest.mark.parametrize('fit', ['contain', 'cover', 'fill'])
async def test_crop_fits_only_selected_pixels_in_board_and_standalone_export(studio, fit):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    photo = Image.new('RGB', (300, 200), '#ff0000')
    photo.paste('#00ff00', (100, 50, 150, 150))
    photo.paste('#0000ff', (150, 50, 200, 150))
    buffer = io.BytesIO()
    photo.save(buffer, format='PNG')
    await more(page, 'Import files')
    await page.get_by_label('Design file').set_input_files(
        {'name': 'stripes.png', 'mimeType': 'image/png', 'buffer': buffer.getvalue()})
    await page.get_by_role('button', name='Preview file', exact=True).click()
    await expect(page.get_by_role('button', name='Add to board', exact=True)).to_be_enabled()
    await page.get_by_role('button', name='Add to board', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    document = store.state()['board']
    item = document['artboards'][-1]['children'][0]
    item['image'].update(fit=fit, crop={'x': 1/3, 'y': .25, 'width': 1/3, 'height': .5})
    store.save(document, document['revision'])
    await page.evaluate('DreamDesignBoard.reload()')
    await saved(page)
    await select(page, item['id'])
    await page.get_by_role('button', name='Fit selection', exact=True).click()
    content = page.locator('.db-image-content')
    await expect(content.locator('svg').first).to_be_visible()

    def assert_pixels(data):
        rendered = Image.open(io.BytesIO(data)).convert('RGB')
        def sample(x, y):
            return rendered.getpixel((int(rendered.width*x), int(rendered.height*y)))
        assert sample(.4, .5) == (0, 255, 0)
        assert sample(.6, .5) == (0, 0, 255)
        # The red pixels outside the selected rectangle must never leak in.
        for x in (.05, .25, .4, .6, .75, .95):
            for y in (.1, .5, .9):
                assert sample(x, y) != (255, 0, 0)
        if fit == 'contain':
            assert sample(.05, .5) not in [(0, 255, 0), (0, 0, 255)]
        else:
            assert sample(.05, .5) == (0, 255, 0)
            assert sample(.95, .5) == (0, 0, 255)

    shot = await content.screenshot()
    assert_pixels(shot)
    SHOTS.mkdir(parents=True, exist_ok=True)
    (SHOTS / f'crop-{fit}-pixels.png').write_bytes(shot)
    async with page.expect_download() as downloading:
        await more(page, 'Export HTML')
    exported = Path(await (await downloading.value).path()).read_text()
    assert 'data:image/png;base64,' in exported and 'blob:' not in exported
    offline = await page.context.browser.new_page(viewport={'width': 1440, 'height': 960})
    try:
        await offline.set_content(exported, wait_until='networkidle')
        assert_pixels(await offline.locator('.db-image-content').screenshot())
    finally:
        await offline.close()


async def test_free_group_with_locked_child_cannot_move_or_resize(studio):
    _, page, store, _, _ = studio
    document = store.create('blank', 0)['board']
    artboard = document['artboards'][0]
    artboard['layout'] = 'free'
    artboard['children'] = [{'id': 'locked-child-group', 'type': 'group', 'name': 'Protected group',
        'locked': False, 'style': {}, 'frame': {'x': 30, 'y': 30, 'width': 300, 'height': 200},
        'children': [{'id': 'locked-child', 'type': 'text', 'name': 'Locked child', 'locked': True,
                      'text': 'Keep me here', 'style': {}, 'frame': {'x': 40, 'y': 40, 'width': 200, 'height': 50}}]}]
    store.save(document, document['revision'])
    await open_board(page)
    await select(page, 'locked-child-group')
    await page.get_by_role('button', name='Fit selection', exact=True).click()
    for key in ('x', 'y', 'width', 'height'):
        await expect(page.get_by_label('Frame '+key, exact=True)).to_be_disabled()
    original = store.path.read_bytes()
    box = await page.locator('[data-node-id="locked-child-group"]').bounding_box()
    await page.mouse.move(box['x']+10, box['y']+10)
    await page.mouse.down()
    await page.mouse.move(box['x']+60, box['y']+70, steps=5)
    await page.mouse.up()
    assert store.path.read_bytes() == original
    actual = await page.locator('[data-node-id="locked-child-group"]').bounding_box()
    assert actual == box


async def test_copy_auto_sized_flow_layers_into_free_board_gets_distinct_valid_frames(studio):
    _, page, store, _, _ = studio
    document = store.create('blank', 0)['board']
    original = document['artboards'][0]
    original['children'] = [{'id': 'auto-'+str(i), 'type': 'text', 'name': 'Auto '+str(i),
        'locked': False, 'text': 'Automatic sizing', 'style': {'width': 'auto', 'height': 'auto'}} for i in range(2)]
    target = {**original, 'id': 'free-target', 'title': 'Free target', 'x': 800, 'layout': 'free', 'children': []}
    document['artboards'].append(target)
    store.save(document, document['revision'])
    await open_board(page)
    await select(page, 'auto-0')
    await page.locator('[data-layer-id="auto-1"]').click(modifiers=['Shift'])
    await page.locator('.db-selection-tools').get_by_role('button', name='Copy', exact=True).click()
    await select(page, 'free-target')
    await page.locator('.db-selection-tools').get_by_role('button', name='Paste', exact=True).click()
    await saved(page)
    children = store.state()['board']['artboards'][-1]['children']
    assert [child['frame'] for child in children] == [
        {'x': 24, 'y': 24, 'width': 240, 'height': 64}, {'x': 40, 'y': 40, 'width': 240, 'height': 64}]
    assert all(child['style'] == {} for child in children)
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('[data-artboard-id="free-target"] [data-node-id]')).to_have_count(0)
    await expect(page.locator('.db-status')).to_have_text('Edit undone')
    assert store.state()['board']['artboards'][-1]['children'] == []


async def test_insert_asset_while_thumbnail_body_pending_loads_fresh_canvas_request(studio):
    _, page, store, _, _ = studio
    store.create('blank', 0)
    await open_board(page)
    await upload_image(page)
    await page.get_by_role('button', name='Close panel', exact=True).click()
    assert store.state()['board']['artboards'][0]['children'] == []
    await install_delayed_file_bodies(page, '/api/design-board/assets/', 'blob')
    await more(page, 'Asset library')
    await page.wait_for_function('assetBodyTest.pending.length===1')
    await page.get_by_role('button', name='Insert image', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    await saved(page)
    # Closing the library cancels its thumbnail job. The inserted image must
    # start a new request rather than joining that canceled dedup entry.
    await page.wait_for_function('assetBodyTest.pending.length===2', timeout=3000)
    await page.evaluate('assetBodyTest.delay=false;assetBodyTest.pending.splice(0).forEach(resolve=>resolve())')
    await page.wait_for_function('document.querySelector(".db-image img")?.naturalWidth===320')
    await expect(page.locator('.db-image-missing')).to_have_count(0)
    assert len(await page.evaluate('assetBodyTest.created')) == 1
    assert len(store.state()['board']['artboards'][0]['children']) == 1


async def test_canvas_accessible_roles_heading_and_layer_targets_at_narrow_width(studio):
    _, page, store, _, _ = studio
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [
        {'id': 'empty-text', 'type': 'text', 'name': 'Empty text', 'text': '', 'locked': False, 'style': {}},
        {'id': 'empty-shape', 'type': 'shape', 'name': 'Empty shape', 'text': '', 'locked': False, 'style': {}},
        {'id': 'empty-group', 'type': 'group', 'name': 'Empty group', 'children': [], 'locked': False, 'style': {}},
    ]
    store.save(document, document['revision'])
    await open_board(page)
    await expect(page.get_by_role('heading', name='Design board', level=2, exact=True)).to_be_visible()
    for name in ('Empty text', 'Empty shape', 'Empty group'):
        await expect(page.get_by_role('group', name=name, exact=True)).to_have_count(1)
    text = page.locator('[data-node-id="empty-text"]')
    await text.focus()
    await text.press('Enter')
    await expect(page.get_by_role('textbox', name='Empty text', exact=True)).to_have_attribute('contenteditable', 'true')
    await page.keyboard.insert_text('Keyboard accessible')
    await page.keyboard.press('Control+Enter')
    await saved(page)
    await expect(page.get_by_role('group', name='Empty text', exact=True)).to_have_text('Keyboard accessible')
    for width in (1440, 480):
        await page.set_viewport_size({'width': width, 'height': 960})
        toggle = page.locator('.db-layer-toggle').first
        if not await toggle.is_visible():
            await page.get_by_role('button', name='Layers', exact=True).click()
        box = await toggle.bounding_box()
        assert box['width'] >= 24 and box['height'] >= 24
        await toggle.focus()
        await page.keyboard.press('Enter')
        await expect(page.locator('.db-layer-toggle').first).to_have_attribute('aria-expanded', 'false')
        await page.locator('.db-layer-toggle').first.click()
        await expect(page.locator('.db-layer-toggle').first).to_have_attribute('aria-expanded', 'true')
    assert store.state()['board']['artboards'][0]['children'][0]['text'] == 'Keyboard accessible'
