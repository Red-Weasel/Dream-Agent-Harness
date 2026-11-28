"""Factory workflow journeys against the real isolated graph/runtime, no models or PTYs."""
import asyncio
from copy import deepcopy

import pytest
from playwright.async_api import expect

from test_deepsleep_ui import board_page  # noqa: F401
from test_factory_nodes import board, act  # noqa: F401
from test_factory_cleanup_ui import sync
from dream.gui.deepsleep import Node, layout


@pytest.fixture
async def workflow_page(board_page, board):
    page, api, errors = board_page
    failure = {'action': None, 'drop_action': None, 'workspace_override': None}
    providers = deepcopy(api.state['providers'])

    def state():
        value = board.snapshot()
        value['providers'] = providers
        if failure['workspace_override']:
            value['workspace'] = failure['workspace_override']
        return value

    async def route(request):
        if request.request.method == 'GET':
            return await request.fulfill(json={'ok': True, 'result': state()})
        payload = request.request.post_data_json
        api.calls.append(payload)
        if failure['action'] == payload['action']:
            return await request.fulfill(status=409, json={'error': 'Graph changed. Sync and review before trying again.'})
        try:
            await board.action(payload)
            if failure['drop_action'] == payload['action']:
                return await request.abort()
            await request.fulfill(json={'ok': True, 'result': state()})
        except ValueError as exc:
            await request.fulfill(status=409, json={'error': str(exc)})
    await page.route('**/api/deepsleep', route)
    await sync(page)
    yield page, board, api, errors, failure
    runtime = board.factory.runtime
    task = getattr(runtime, 'worker', None)
    if task and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def operation(board, identifier, kind='prompt', x=50, y=80, **extra):
    await act(board, {'action': 'factory_create', 'id': identifier, 'kind': kind,
                      'title': identifier.title(), 'prompt': '{{input}}',
                      'layout': {'x': x, 'y': y, 'width': 280, 'height': 190}, **extra})


async def flow(board, source, target, port='out'):
    await act(board, {'action': 'factory_flow_link', 'source': source, 'target': target, 'source_port': port})


async def test_compact_route_inspector_preserves_refused_draft_and_renders(workflow_page):
    page, board, api, errors, failure = workflow_page
    board.nodes['terminal'].layout = layout({'x': 50, 'y': 380})
    await operation(board, 'decision', 'route', config={'operator': 'json_equals', 'field': 'decision', 'value': 'pass'})
    await operation(board, 'done', 'output', x=450)
    await flow(board, 'decision', 'done', 'true')
    await sync(page)
    card = page.locator('[data-factory-node="decision"]')
    await expect(card.get_by_label('Link Matches from Decision', exact=True)).to_be_visible()
    await expect(card.get_by_label('Link Otherwise from Decision', exact=True)).to_be_visible()
    await expect(card.get_by_label('Link Invalid input from Decision', exact=True)).to_be_visible()
    assert (await card.bounding_box())['height'] < 230
    await card.get_by_label('Configure Decision', exact=True).click()
    inspector = page.get_by_label('Operation settings', exact=True)
    await expect(inspector.get_by_label('JSON field', exact=True)).to_have_value('decision')
    await inspector.get_by_label('Match value', exact=True).fill('approved')
    failure['action'] = 'factory_update'
    await inspector.get_by_label('Save step', exact=True).click()
    await expect(inspector).to_contain_text('Your draft is kept')
    await expect(inspector.get_by_label('Match value', exact=True)).to_have_value('approved')
    assert board.factory.nodes['decision']['config']['value'] == 'pass'
    await inspector.get_by_label('Route operator').select_option('text_contains')
    await expect(inspector.get_by_label('JSON field', exact=True)).not_to_be_visible()
    failure['action'] = None
    await inspector.get_by_label('Save step', exact=True).click()
    await expect(inspector).not_to_contain_text('Unsaved changes')
    assert board.factory.nodes['decision']['config']['value'] == 'approved'
    for width in [1440, 390]:
        await page.set_viewport_size({'width': width, 'height': 920})
        await page.screenshot(path=f'/tmp/dream320-workflow-inspector-{width}.png')
        bounds = await inspector.bounding_box()
        assert bounds['x'] >= 0 and bounds['x'] + bounds['width'] <= width + 1
    assert not errors


async def test_keyboard_wire_insertion_is_atomic_and_stale_form_keeps_entries(workflow_page):
    page, board, api, errors, failure = workflow_page
    await operation(board, 'source')
    await operation(board, 'sink', 'output', x=500)
    await flow(board, 'source', 'sink')
    original = next(iter(board.factory.flow_links.values())).copy()
    await sync(page)
    await page.get_by_label('Zoom out', exact=True).click()
    insert = page.get_by_label('Insert operation between Source and Sink', exact=True)
    await insert.focus()
    await page.keyboard.press('Enter')
    palette = page.get_by_role('dialog',name='Insert operation',exact=True)
    for choice in await palette.locator('.ds-operation-palette > button').all():
        bounds = await choice.bounding_box()
        description = await choice.locator('span').bounding_box()
        assert description['x'] >= bounds['x'] and description['x']+description['width'] <= bounds['x']+bounds['width']
        assert await choice.evaluate('node => node.scrollWidth <= node.clientWidth')
    await page.screenshot(path='/tmp/dream320-workflow-wire-picker.png')
    await page.get_by_role('dialog', name='Insert operation', exact=True).get_by_role('button', name='Format input', exact=True).click()
    form = page.get_by_role('dialog', name='Insert Format input', exact=True)
    await form.get_by_label('Step instructions').fill('Review this: {{input}}')
    revision = board.factory.revision
    await form.get_by_role('button', name='Insert operation', exact=True).click()
    await expect(form).not_to_be_visible()
    payload = [c for c in api.calls if c['action'] == 'factory_insert'][-1]
    assert (payload['link_id'], payload['expected_source'], payload['expected_target'], payload['revision']) == (original['id'], 'source', 'sink', revision)
    assert len(board.factory.flow_links) == 2
    assert original['id'] not in board.factory.flow_links
    inserted = payload['node']['id']
    assert board.factory.nodes[inserted]['prompt'] == 'Review this: {{input}}'
    await page.get_by_label('Close operation settings', exact=True).click()
    await page.get_by_label('Insert operation between Source and Format input', exact=True).click()
    await page.get_by_role('dialog', name='Insert operation', exact=True).get_by_role('button', name='Delay', exact=True).click()
    form = page.get_by_role('dialog', name='Insert Delay', exact=True)
    await form.get_by_label('Delay seconds').fill('7')
    await operation(board, 'external', 'note', y=500)
    await form.get_by_role('button', name='Insert operation', exact=True).click()
    await expect(form.get_by_role('status')).to_contain_text('kept')
    await expect(form.get_by_label('Delay seconds')).to_have_value('7')
    assert len(board.factory.flow_links) == 2
    await form.get_by_label('Cancel new instruction node',exact=True).click()
    await sync(page)
    await page.get_by_label('Insert operation between Source and Format input',exact=True).click()
    # Change the snapshot workspace while the original wire picker remains open.
    # Its intent must not be rebound when the composer opens in the new workspace.
    failure['workspace_override']='/tmp/fixture-workspace-b'
    await page.wait_for_timeout(4200)  # One existing four-second workspace poll.
    await page.get_by_role('dialog',name='Insert operation',exact=True).get_by_label('Delay',exact=True).click()
    form=page.get_by_role('dialog',name='Insert Delay',exact=True)
    await form.get_by_label('Delay seconds').fill('9')
    count=len([c for c in api.calls if c['action']=='factory_insert'])
    await form.get_by_label('Insert operation',exact=True).click()
    await expect(form.get_by_role('status')).to_contain_text('workspace changed')
    await expect(form.get_by_label('Delay seconds')).to_have_value('9')
    assert len([c for c in api.calls if c['action']=='factory_insert'])==count
    assert len(board.factory.flow_links)==2
    assert not errors


async def test_flow_runs_without_model_and_native_toolbar_keeps_controls(workflow_page):
    page, board, api, errors, failure = workflow_page
    await operation(board, 'format', prompt='Processed: {{input}}')
    await operation(board, 'done', 'output', x=430)
    await flow(board, 'format', 'done')
    await sync(page)
    # Native shell hides/promotes the original toolbar. Run controls are a sibling.
    await page.locator('.ds-toolbar').evaluate("node => node.style.display='none'")
    await expect(page.get_by_label('Run workflow', exact=True)).to_be_visible()
    await page.get_by_label('Run workflow', exact=True).click()
    dialog = page.get_by_role('dialog', name='Run workflow', exact=True)
    await dialog.get_by_label('Start at', exact=True).select_option('format')
    await dialog.get_by_label('Initial input').fill('ticket one')
    await dialog.get_by_label('Start workflow run', exact=True).click()
    await expect(dialog).not_to_be_visible()
    # Poll through the actual existing refresh boundary after deterministic operations finish.
    await page.locator('.ds-toolbar').evaluate("node => node.style.display=''")
    await sync(page)
    panel = page.get_by_label('Workflow runs', exact=True)
    await expect(panel).to_contain_text('completed')
    await expect(panel).to_contain_text('Processed: ticket one')
    assert not board.calls
    assert len(board.factory.workflow_runs) == 1
    await act(board, {'action':'factory_update','node':'format','title':'Changed after run'})
    await sync(page)
    await expect(panel.get_by_role('heading', name='Format · completed', exact=True, level=3)).to_be_visible()
    await expect(panel.get_by_role('heading', name='Format · completed · Out', exact=True, level=4)).to_be_visible()
    await expect(panel).not_to_contain_text('Changed after run')
    await panel.get_by_text('Settings used for this run',exact=True).click()
    await expect(panel).to_contain_text('Processed: {{input}}')
    for width in [1440,390]:
        await page.set_viewport_size({'width':width,'height':920})
        await page.screenshot(path=f'/tmp/dream320-workflow-run-{width}.png')
    assert not errors


async def test_wait_decision_refusal_draft_pause_stop_and_no_replay(workflow_page):
    page, board, api, errors, failure = workflow_page
    await operation(board, 'human', 'approval', prompt='Ready to continue?')
    await operation(board, 'done', 'output', x=430)
    await flow(board, 'human', 'done', 'approved')
    await flow(board, 'human', 'done', 'rejected')
    await sync(page)
    await page.get_by_label('Run workflow', exact=True).click()
    dialog = page.get_by_role('dialog', name='Run workflow', exact=True)
    await dialog.get_by_label('Start at', exact=True).select_option('human')
    await dialog.get_by_label('Initial input').fill('proposed change')
    await dialog.get_by_label('Start workflow run', exact=True).click()
    await sync(page)
    panel = page.get_by_label('Workflow runs', exact=True)
    response = panel.get_by_label('Response for Human', exact=True)
    await expect(response).to_be_visible()
    await expect(page.locator('[data-factory-node=human]')).to_contain_text('workflow waiting')
    await response.fill('keep this response')
    await expect(page.get_by_label('Add instruction node', exact=True)).to_be_disabled()
    failure['action'] = 'factory_workflow_decide'
    await panel.get_by_label('Approve Human', exact=True).click()
    await expect(panel).to_contain_text('Your response is kept')
    await expect(response).to_have_value('keep this response')
    failure['action'] = None
    await page.get_by_label('Pause workflow', exact=True).click()
    await expect(page.get_by_label('Resume workflow', exact=True)).to_be_visible()
    await expect(panel.get_by_label('Approve Human', exact=True)).to_be_disabled()
    await page.get_by_label('Resume workflow', exact=True).click()
    await page.get_by_label('Stop workflow', exact=True).click()
    await expect(panel).to_contain_text('stopped')
    count = len([c for c in api.calls if c['action'] == 'factory_workflow_start'])
    await sync(page)
    assert len([c for c in api.calls if c['action'] == 'factory_workflow_start']) == count == 1
    assert not board.calls
    assert not errors


async def test_legacy_insert_delete_requires_explicit_restore(workflow_page):
    page, board, api, errors, failure = workflow_page
    board.nodes['reviewer'] = Node('reviewer', 'codex', '', 'Reviewer', layout({'x':740,'y':80}),
        state='ready', address=('http://127.0.0.1:1','fixture'), profile='dream')
    await board.action({'action':'link','source':'terminal','target':'reviewer','auto_forward':True})
    link = next(iter(board.links.values()))
    original_id = link['id']
    await sync(page)
    await page.get_by_label('Insert operation between Builder and Reviewer',exact=True).click()
    picker = page.get_by_role('dialog',name='Insert operation',exact=True)
    await expect(picker.get_by_role('button',name='Output',exact=True)).to_have_count(0)
    await picker.get_by_role('button',name='Format input',exact=True).click()
    form = page.get_by_role('dialog',name='Insert Format input',exact=True)
    await form.get_by_role('button',name='Insert operation',exact=True).click()
    await expect(form).not_to_be_visible()
    assert original_id in board.links and original_id in board.factory.wire_overrides
    await expect(page.get_by_label('Insert operation between Builder and Reviewer',exact=True)).to_have_count(0)
    await page.get_by_label('Close operation settings',exact=True).click()
    await page.get_by_label('Delete Format input',exact=True).click()
    assert original_id in board.links and original_id in board.factory.wire_overrides
    await expect(page.get_by_label('Insert operation between Builder and Reviewer',exact=True)).to_have_count(0)
    await page.get_by_label('Message Board: show connections and delivery activity',exact=True).click()
    await page.locator('.ds-channel-connections > summary').click()
    await expect(page.locator('.ds-links-list')).to_contain_text('Managed by workflow')
    await page.get_by_label('Restore direct connection '+original_id,exact=True).click()
    assert original_id in board.links and not board.factory.wire_overrides
    assert not board.factory.flow_links and board.links[original_id]['auto_forward']
    await expect(page.get_by_label('Insert operation between Builder and Reviewer',exact=True)).to_have_count(1)
    assert not board.calls and not errors


async def test_approve_without_response_preserves_input_for_terminal(workflow_page):
    page, board, api, errors, failure = workflow_page
    await operation(board,'human','approval',prompt='Continue?')
    await flow(board,'human','terminal','approved')
    await sync(page)
    await page.get_by_label('Run workflow',exact=True).click()
    form=page.get_by_role('dialog',name='Run workflow',exact=True)
    await form.get_by_label('Start at',exact=True).select_option('human')
    await form.get_by_label('Initial input').fill('Review the original artifact.')
    await form.get_by_label('Start workflow run',exact=True).click()
    await sync(page)
    await page.get_by_label('Workflow runs',exact=True).get_by_label('Approve Human',exact=True).click()
    await sync(page)
    decision=[call for call in api.calls if call['action']=='factory_workflow_decide'][-1]
    assert 'text' not in decision
    assert len(board.calls)==1 and board.calls[0]['prompt']=='Review the original artifact.'
    await expect(page.locator('[data-factory-node=human]')).to_contain_text('workflow completed')
    await expect(page.locator('[data-node=terminal]')).to_have_attribute('data-workflow-state','queued')
    assert not errors


async def test_unknown_start_response_keeps_draft_and_never_replays(workflow_page):
    page, board, api, errors, failure = workflow_page
    await operation(board,'human','approval')
    await sync(page)
    failure['drop_action']='factory_workflow_start'
    await page.get_by_label('Run workflow',exact=True).click()
    form=page.get_by_role('dialog',name='Run workflow',exact=True)
    await form.get_by_label('Start at',exact=True).select_option('human')
    await form.get_by_label('Initial input').fill('Do not lose or resend this input.')
    await form.get_by_label('Start workflow run',exact=True).click()
    await expect(form.get_by_role('status')).to_contain_text('Your input is kept')
    await expect(form.get_by_label('Initial input')).to_have_value('Do not lose or resend this input.')
    await expect(form.get_by_label('Start workflow run',exact=True)).to_be_disabled()
    await page.keyboard.press('Escape')
    failure['drop_action']=None
    await sync(page)
    await expect(page.get_by_label('Run workflow',exact=True)).to_be_disabled()
    assert len(board.factory.workflow_runs)==1
    assert len([c for c in api.calls if c['action']=='factory_workflow_start'])==1
    await page.get_by_label('Stop workflow',exact=True).click()
    assert not board.calls and not errors


async def test_terminal_flow_removal_is_explicit_stale_safe_and_keeps_reservation(workflow_page):
    page, board, api, errors, failure = workflow_page
    board.nodes['reviewer'] = Node('reviewer','codex','','Reviewer',layout({'x':740,'y':80}),
        state='ready',address=('http://127.0.0.1:1','fixture'),profile='dream')
    await board.action({'action':'link','source':'terminal','target':'reviewer','auto_forward':True})
    legacy_id = next(iter(board.links))
    await act(board, {'action':'factory_insert','edge_kind':'terminal','link_id':legacy_id,
        'expected_source':'terminal','expected_target':'reviewer',
        'node':{'id':'format','kind':'prompt','title':'Format','prompt':'Review: {{input}}','config':{},
                'layout':{'x':350,'y':590,'width':280,'height':190}}})
    await sync(page)
    entry = next(link for link in board.factory.flow_links.values() if link['source']=='terminal')
    await page.get_by_label('Insert operation between Builder and Format',exact=True).click()
    picker = page.get_by_role('dialog',name='Insert operation',exact=True)
    revision = board.factory.revision
    await operation(board,'external','note',y=800)
    await picker.get_by_label('Remove flow connection',exact=True).click()
    await expect(picker.get_by_role('status')).to_contain_text('selected connection is kept here')
    assert entry['id'] in board.factory.flow_links
    request = [c for c in api.calls if c['action']=='factory_flow_unlink'][-1]
    assert request['id']==entry['id'] and request['revision']==revision
    await picker.get_by_label('Close operation picker',exact=True).click()
    await sync(page)
    await page.get_by_label('Insert operation between Builder and Format',exact=True).click()
    await picker.get_by_label('Remove flow connection',exact=True).click()
    await expect(picker).not_to_be_visible()
    assert entry['id'] not in board.factory.flow_links
    assert legacy_id in board.factory.wire_overrides and legacy_id in board.links
    await expect(page.get_by_label('Insert operation between Builder and Reviewer',exact=True)).to_have_count(0)
    assert not board.calls and not errors
