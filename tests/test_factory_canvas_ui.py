"""Factory camera and editable steps using the shipped UI and isolated API."""
from pathlib import Path

from playwright.async_api import expect

from test_deepsleep_ui import sync, BoardAPI, add, board_page  # noqa: F401


async def drag(page, locator, dx, dy):
    box = await locator.bounding_box()
    x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.mouse.move(x + dx, y + dy, steps=6)
    await page.mouse.up()


async def test_zoom_header_drag_resize_and_refused_layout(board_page):
    page, api, errors = board_page
    await add(page)
    card = page.locator('.ds-node')
    await page.get_by_label('Zoom out', exact=True).click()
    await expect(page.get_by_label('Reset zoom to 100%')).to_have_text('80%')
    initial = dict(api.state['nodes'][0]['layout'])
    await drag(page, card.locator('h2'), 80, 40)
    await expect(card).to_have_css('left', f"{initial['x'] + 100}px")
    await expect(page.get_by_label('Add terminal', exact=True)).to_be_enabled()
    assert abs(api.state['nodes'][0]['layout']['x'] - initial['x'] - 100) < 1
    await drag(page, card.locator('.ds-resize'), 40, 40)
    await expect(page.get_by_label('Add terminal', exact=True)).to_be_enabled()
    assert abs(api.state['nodes'][0]['layout']['width'] - initial['width'] - 50) < 1
    saved = dict(api.state['nodes'][0]['layout'])
    api.fail = 'layout'
    await drag(page, card.locator('h2'), 40, 20)
    await expect(page.locator('.ds-feedback')).to_have_attribute('data-error', 'true')
    await expect(card).to_have_css('left', f"{saved['x']}px")
    assert not errors


async def test_camera_pan_zoom_cursor_and_terminal_controls_are_isolated(board_page):
    page, api, errors = board_page
    await add(page)
    view = page.locator('.ds-viewport')
    box = await view.bounding_box()
    point = {'x': box['x'] + 900, 'y': box['y'] + 200}
    before = await view.evaluate('(v,p)=>({x:(p.x-v.getBoundingClientRect().left+v.scrollLeft),y:(p.y-v.getBoundingClientRect().top+v.scrollTop)})', point)
    await page.mouse.move(**point)
    await page.keyboard.down('Control')
    await page.mouse.wheel(0, -250)
    await page.keyboard.up('Control')
    await page.wait_for_function("Number(document.querySelector('.ds-viewport').dataset.zoom)>1")
    after = await view.evaluate('(v,p)=>({x:(p.x-v.getBoundingClientRect().left+v.scrollLeft)/Number(v.dataset.zoom),y:(p.y-v.getBoundingClientRect().top+v.scrollTop)/Number(v.dataset.zoom)})', point)
    assert abs(after['x'] - before['x']) < 1
    assert abs(after['y'] - before['y']) < 1
    await page.get_by_label('Reset zoom to 100%').click()
    await view.evaluate('v=>v.scrollTo(0,0)')
    await page.mouse.move(box['x'] + 1000, box['y'] + 650)
    await page.mouse.down()
    await page.mouse.move(box['x'] + 900, box['y'] + 590, steps=4)
    await page.mouse.up()
    assert await view.evaluate('v=>v.scrollLeft') == 100
    assert await view.evaluate('v=>v.scrollTop') == 60
    await view.evaluate('v=>v.scrollTo(0,0)')
    count = len([c for c in api.calls if c['action'] == 'layout'])
    await page.get_by_role('button', name='Session details for Claude', exact=True).click()
    await page.get_by_role('button', name='Session details for Claude', exact=True).click()
    assert len([c for c in api.calls if c['action'] == 'layout']) == count
    await page.locator('.xterm-helper-textarea').focus()
    await page.keyboard.type('hello')
    assert any(msg.get('data') == 'h' for _, msg in api.socket_messages)
    await page.locator('.ds-terminal').hover()
    await page.mouse.wheel(0, 40)
    assert await view.evaluate('v=>v.scrollTop') == 0
    assert not errors


async def test_zoom_ports_keyboard_cancel_fit_and_render(board_page):
    page, api, errors = board_page
    await add(page)
    await add(page, 'antigravity')
    await page.get_by_label('Link from Claude', exact=True).click()
    await page.get_by_label('Link to Gemini', exact=True).click()
    await page.get_by_label('Zoom out', exact=True).click()
    wire = page.locator('.ds-wire').first
    endpoints = await wire.evaluate('''p=>{const a=p.getPointAtLength(0),b=p.getPointAtLength(p.getTotalLength());return [a,b].map(point=>{const r=new DOMPoint(point.x,point.y).matrixTransform(p.getScreenCTM());return {x:r.x,y:r.y}})}''')
    out = await page.get_by_label('Link from Claude', exact=True).bounding_box()
    into = await page.get_by_label('Link to Gemini', exact=True).bounding_box()
    assert abs(endpoints[0]['x'] - out['x'] - out['width']/2) < 2
    assert abs(endpoints[1]['x'] - into['x'] - into['width']/2) < 2
    move = page.get_by_label('Move Claude; use arrow keys', exact=True)
    old = api.state['nodes'][0]['layout']['x']
    await move.press('ArrowRight')
    await expect(page.get_by_label('Add terminal', exact=True)).to_be_enabled()
    assert api.state['nodes'][0]['layout']['x'] == old + 10
    head = page.locator('.ds-node').first.locator('h2')
    box = await head.bounding_box()
    await page.mouse.move(box['x'] + 10, box['y'] + 6)
    await page.mouse.down()
    await page.mouse.move(box['x'] + 60, box['y'] + 30)
    await head.dispatch_event('pointercancel', {'pointerId': 1})
    await page.mouse.up()
    assert api.state['nodes'][0]['layout']['x'] == old + 10
    await page.get_by_label('Fit all nodes', exact=True).click()
    await expect(page.locator('.ds-node').last).to_be_in_viewport()
    evidence = Path('/tmp/dream-factory-canvas-evidence')
    evidence.mkdir(exist_ok=True)
    await page.screenshot(path=str(evidence / 'desktop.png'))
    await page.set_viewport_size({'width': 640, 'height': 800})
    await page.get_by_label('Fit all nodes', exact=True).click()
    await expect(page.get_by_label('Factory canvas controls')).to_be_in_viewport()
    await page.screenshot(path=str(evidence / 'compact.png'))
    assert not errors


async def factory_api(page, api):
    """Controlled state for UI failures; real graph/execution validation is server-tested."""
    from copy import deepcopy
    api.state.update(factory_nodes=[], factory_links=[], factory_revision=0)

    async def route(request):
        if request.request.method == 'GET':
            return await api.route(request)
        body = request.request.post_data_json
        action = body['action']
        if not action.startswith('factory_'):
            return await api.route(request)
        api.calls.append(body)
        if api.fail == action:
            return await request.fulfill(status=409, json={'error': 'Step changed in another view. Refresh and review it.'})
        if action == 'factory_create':
            api.state['factory_nodes'].append(dict(id=body['id'],
                title=body['title'], prompt=body['prompt'], kind=body['kind'], layout=body['layout'], status='draft', last_run=None, config=body.get('config', {})))
        elif action == 'factory_update':
            node = next(n for n in api.state['factory_nodes'] if n['id'] == body['node'])
            node.update({k: body[k] for k in ['title', 'prompt', 'kind', 'layout', 'config'] if k in body})
        elif action == 'factory_link':
            api.state['factory_links'].append({'id': 'fl-1', 'source': body['source'], 'target': body['target']})
        elif action == 'factory_dispatch':
            node = next(n for n in api.state['factory_nodes'] if n['id'] == body['node'])
            node.update(status='completed', last_run={'id': body['message_id'], 'state': 'completed', 'result': 'Fixture result', 'error': ''})
        elif action == 'factory_approve':
            node = next(n for n in api.state['factory_nodes'] if n['id'] == body['node'])
            node['status'] = 'approved' if body['approved'] else 'waiting'
        if action not in ['factory_dispatch', 'factory_approve']:
            api.state['factory_revision'] += 1
        await request.fulfill(json={'ok': True, 'result': deepcopy(api.state)})
    await page.route('**/api/deepsleep', route)
    await sync(page)


async def create_step(page, title='Build', kind='task'):
    await page.get_by_label('Add instruction node', exact=True).click()
    await page.get_by_role('dialog',name='Add operation').get_by_role('button',name='Agent task',exact=True).click()
    dialog = page.get_by_role('dialog', name='New operation')
    await dialog.get_by_label('Step title').fill(title)
    await dialog.get_by_label('Step kind').select_option(kind)
    await dialog.get_by_label('Step instructions').fill('Implement and verify the requested change.')
    await dialog.get_by_role('button', name='Create instruction node', exact=True).click()
    await expect(dialog).to_have_count(0)
    return page.get_by_role('article', name=title, exact=True)


async def test_instruction_draft_failure_revision_link_explicit_run_and_approval(board_page):
    page, api, errors = board_page
    await factory_api(page, api)
    await add(page)
    await create_step(page)
    node = page.get_by_label('Operation settings',exact=True)
    await node.get_by_label('Step instructions').fill('Edited instructions remain after refusal.')
    edited_revision = api.state['factory_revision']
    api.state['factory_revision'] += 1
    await sync(page)
    await expect(node.get_by_label('Step instructions')).to_have_value('Edited instructions remain after refusal.')
    api.fail = 'factory_update'
    await node.get_by_role('button', name='Save step', exact=True).click()
    await expect(node.locator('.ds-step-status')).to_contain_text('Your draft is kept')
    assert [c for c in api.calls if c['action'] == 'factory_update'][-1]['revision'] == edited_revision
    api.fail = None
    await node.get_by_role('button', name='Save step', exact=True).click()
    await expect(node.locator('.ds-step-status')).to_have_text('draft')
    await node.locator('.ds-manual-step > summary').click()
    await node.get_by_label('Connect step to', exact=True).select_option('node-1')
    await node.get_by_role('button', name='Connect manual dependency or runner', exact=True).click()
    run = node.get_by_role('button', name='Run step', exact=True)
    await expect(run).to_be_disabled()
    await node.get_by_label('Run in Workflow terminal').select_option('node-1')
    await node.get_by_label('Save step',exact=True).click()
    revision = api.state['factory_revision']
    await run.click()
    await expect(node.locator('.ds-step-status')).to_have_text('completed')
    call = next(c for c in api.calls if c['action'] == 'factory_dispatch')
    assert call['target'] == 'node-1' and call['message_id'] and call['revision'] == revision
    await node.locator('.ds-step-result summary').click()
    await expect(node.locator('.ds-step-result')).to_contain_text('Fixture result')
    await create_step(page, 'Review approval', 'approval')
    approval = page.get_by_label('Operation settings',exact=True)
    await approval.locator('.ds-manual-step > summary').click()
    await approval.get_by_role('button', name='Approve step', exact=True).click()
    await expect(approval.locator('.ds-step-status')).to_have_text('approved')
    await approval.get_by_role('button', name='Reject step', exact=True).click()
    await expect(approval.locator('.ds-step-status')).to_have_text('waiting')
    assert not errors


async def test_native_overlay_node_keyboard_move_and_render(board_page):
    page, api, errors = board_page
    await factory_api(page, api)
    # Isolated canvas fixture keeps its toolbar; full native bridge is tested separately.
    await page.evaluate("document.documentElement.classList.add('dream-native')")
    await page.get_by_label('Add instruction node', exact=True).click()
    await page.keyboard.press('Escape')
    await expect(page.get_by_label('Add instruction node', exact=True)).to_be_focused()
    node = await create_step(page)
    await page.get_by_label('Zoom out', exact=True).click()
    old = dict(api.state['factory_nodes'][0]['layout'])
    await drag(page, node.locator('h2'), 80, 40)
    await expect(node).to_have_css('left', f"{old['x'] + 100}px")
    await expect(page.get_by_label('Add instruction node', exact=True)).to_be_enabled()
    await node.get_by_role('button', name='Move Build; use arrow keys', exact=True).press('ArrowRight')
    await expect(page.get_by_label('Add instruction node', exact=True)).to_be_enabled()
    assert api.state['factory_nodes'][0]['layout']['x'] == old['x'] + 110
    await page.get_by_label('Operation settings',exact=True).get_by_label('Step title').fill('Keyboard editing')
    await page.keyboard.press('ArrowLeft')
    assert api.state['factory_nodes'][0]['layout']['x'] == old['x'] + 110
    await page.get_by_label('Fit all nodes', exact=True).click()
    evidence = Path('/tmp/dream-factory-canvas-evidence')
    evidence.mkdir(exist_ok=True)
    await page.screenshot(path=str(evidence / 'instruction-native.png'))
    await page.set_viewport_size({'width': 640, 'height': 800})
    await page.get_by_label('Fit all nodes', exact=True).click()
    await expect(page.get_by_label('Add instruction node', exact=True)).to_be_in_viewport()
    await page.screenshot(path=str(evidence / 'instruction-compact.png'))
    assert not errors


async def test_fit_all_eight_steps_at_compact_size_and_error_state(board_page):
    page, api, errors = board_page
    await factory_api(page, api)
    api.state['factory_nodes'] = [
        {'id': f'step-{i}', 'title': title, 'kind': 'task', 'prompt': 'Verify this stage.',
         'layout': {'x': 80+i*400, 'y': 80, 'width': 340, 'height': 280}, 'status': 'draft', 'last_run': None}
        for i, title in enumerate(['Brief', 'Plan', 'Build', 'Test', 'Review', 'Approval', 'Deploy', 'Maintenance'])
    ]
    api.state['factory_links'] = [{'id': f'link-{i}', 'source': f'step-{i}', 'target': f'step-{i+1}'} for i in range(7)]
    await page.set_viewport_size({'width': 640, 'height': 800})
    await sync(page)
    await page.get_by_label('Fit all nodes', exact=True).click()
    await expect(page.get_by_role('article', name='Brief', exact=True)).to_be_in_viewport(ratio=1)
    await expect(page.get_by_role('article', name='Maintenance', exact=True)).to_be_in_viewport(ratio=1)
    assert await page.locator('.ds-wire-manual').count() == 7
    await page.screenshot(path='/tmp/dream-factory-canvas-evidence/eight-step-compact.png')
    api.state['factory_error'] = 'Stored graph could not be read.'
    await sync(page)
    await expect(page.get_by_role('alert')).to_contain_text('Stored graph could not be read.')
    await expect(page.get_by_label('Add instruction node', exact=True)).to_be_disabled()
    assert not errors
