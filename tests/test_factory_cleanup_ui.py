"""Factory cleanup: shipped UI, isolated transport and explicit workflow actions."""
from copy import deepcopy
import json

from playwright.async_api import expect

from test_deepsleep_ui import board_page, sync  # noqa: F401


def terminal(identifier, title, profile='dream', x=30):
    return {'id': identifier, 'title': title, 'provider': 'codex', 'model': 'codex-fixture',
            'profile': profile, 'state': 'ready', 'capabilities': {'linked': True,
            'automatic': profile == 'dream', 'commands': {'model': '/model', 'permissions': '/permissions'}},
            'layout': {'x': x, 'y': 30, 'width': 580, 'height': 480}}


async def install_factory(page, api):
    api.state.update(factory_nodes=[], factory_links=[], factory_revision=0)
    async def route(request):
        if request.request.method != 'POST' or not request.request.post_data_json['action'].startswith('factory_'):
            return await api.route(request)
        body = request.request.post_data_json
        api.calls.append(body)
        if api.fail == body['action']:
            return await request.fulfill(status=409, json={'error': 'Step changed in another view.'})
        if body['action'] == 'factory_update':
            node = next(n for n in api.state['factory_nodes'] if n['id'] == body['node'])
            node.update({k: body[k] for k in ['title','kind','prompt','config'] if k in body})
        if body['action'] == 'factory_flow_link':
            api.state.setdefault('factory_flow_links', []).append({'id':'flow-'+str(len(api.calls)), 'source':body['source'], 'target':body['target'], 'source_port':body['source_port']})
        if body['action'] == 'factory_link':
            api.state['factory_links'].append({'id': f"edge-{len(api.state['factory_links'])}",
                'source': body['source'], 'target': body['target']})
        if body['action'] == 'factory_dispatch':
            node = next(n for n in api.state['factory_nodes'] if n['id'] == body['node'])
            node.update(status='completed', last_run={'state': 'completed', 'result': 'Verified result'})
        api.state['factory_revision'] += 1
        await request.fulfill(json={'ok': True, 'result': deepcopy(api.state)})
    await page.route('**/api/deepsleep', route)


async def test_creation_dialog_failure_keyboard_and_local_display(board_page, tmp_path):
    page, api, errors = board_page
    add = page.get_by_role('button', name='Add terminal', exact=True)
    dialog = page.get_by_role('dialog', name='New terminal', exact=True)
    nickname = dialog.get_by_label('Nickname (optional)', exact=True)
    create = dialog.get_by_role('button', name='Create terminal', exact=True)
    await expect(page.get_by_label('New terminal provider')).not_to_be_visible()
    await add.click()
    await nickname.fill('Keep this draft')
    api.fail = 'create'
    await create.click()
    await expect(dialog.locator('.ds-dialog-status[role="status"]')).to_contain_text('busy')
    await expect(nickname).to_have_value('Keep this draft')
    await page.keyboard.press('Escape')
    await expect(add).to_be_focused()

    api.fail = None
    await add.click()
    await dialog.locator('.ds-terminal-advanced > summary').click()
    await dialog.get_by_label('Terminal experience', exact=True).select_option('dream')
    model = dialog.get_by_role('combobox', name='New terminal model', exact=True)
    await expect(model.locator('option[value="opus-fixture"]')).to_be_enabled()
    await model.select_option('opus-fixture')
    await create.click()
    await expect(dialog).not_to_be_visible()
    assert [c for c in api.calls if c['action'] == 'create'][-1] == {
        'action': 'create', 'provider': 'anthropic', 'model': 'opus-fixture',
        'profile': 'dream', 'title': 'Keep this draft', 'workspace': api.state['workspace'],
    }

    api.state['nodes'] = [terminal('workflow', 'Builder'), terminal('native', 'Native', 'native', 650)]
    await sync(page)
    workflow = page.locator('[data-node="workflow"]')
    native = page.locator('[data-node="native"]')
    await workflow.get_by_label('Display for Builder').select_option('conversation')
    await expect(workflow).to_have_attribute('data-text-layout', 'conversation')
    await expect(native).to_have_attribute('data-text-layout', 'terminal')
    await expect(native.get_by_role('combobox')).to_have_count(0)
    await expect(native.get_by_text('Native activity is available in the terminal.')).to_have_count(0)
    await expect(page.get_by_role('button', name='Characters', exact=True)).to_have_count(0)
    await workflow.get_by_label('Terminal tools for Builder', exact=True).click()
    await expect(workflow.get_by_role('heading', name='Commands', exact=True)).to_be_visible()
    await expect(workflow.get_by_role('heading', name='Files and attachments')).to_be_visible()
    await expect(workflow.get_by_label('Reference attached files in the prompt')).to_be_visible()
    await expect(workflow.get_by_label('Skill preset for new sessions')).to_have_count(0)
    await expect(workflow.get_by_text('Character', exact=True)).to_have_count(0)
    evidence = tmp_path
    await page.screenshot(path=str(evidence / 'controls-expanded.png'))
    await sync(page)
    await expect(workflow.get_by_label('Display for Builder')).to_have_value('conversation')
    api.state['nodes'][0]['title'] = 'Renamed builder'
    await sync(page)
    await expect(workflow.get_by_label('Display for Renamed builder')).to_have_value('conversation')
    assert not errors


async def test_group_prerequisites_dispatch_and_refused_draft(board_page, tmp_path):
    page, api, errors = board_page
    await page.get_by_label('Plan a group task').click()
    dialog = page.get_by_role('dialog', name='Group task', exact=True)
    await expect(dialog.get_by_role('status')).to_contain_text('at least two')
    await expect(dialog.get_by_label('Run group task', exact=True)).to_be_disabled()
    await page.keyboard.press('Escape')
    api.state['nodes'] = [terminal('a', 'Research'), terminal('b', 'Collector', x=650), terminal('c', 'Native', 'native', 1270)]
    await sync(page)
    await page.get_by_label('Plan a group task').click()
    await expect(dialog.get_by_role('checkbox')).to_have_count(2)
    await dialog.get_by_role('checkbox', name='Research').check()
    await dialog.get_by_label('Synthesis terminal').select_option('a')
    await dialog.get_by_label('Group task prompt').fill('Compare alternatives')
    await expect(dialog.get_by_label('Run group task', exact=True)).to_be_disabled()
    await dialog.get_by_label('Synthesis terminal').select_option('b')
    await expect(dialog.get_by_label('Run group task', exact=True)).to_be_disabled()
    await expect(dialog.get_by_role('status')).to_contain_text('Connect Out')
    await page.keyboard.press('Escape')
    await page.get_by_label('Link from Research', exact=True).click()
    await page.get_by_label('Link to Collector', exact=True).click()
    await page.get_by_label('Plan a group task').click()
    await expect(dialog.get_by_label('Run group task', exact=True)).to_be_enabled()
    for identifier, state in [('a', 'exited'), ('b', 'starting')]:
        api.sockets[identifier].send(json.dumps({'type': 'state', 'state': state}))
        await expect(dialog.get_by_label('Run group task', exact=True)).to_be_disabled()
        await expect(dialog.get_by_role('status')).to_contain_text('Not ready')
        await expect(dialog.get_by_label('Group task prompt')).to_have_value('Compare alternatives')
        await expect(dialog.get_by_label('Synthesis terminal')).to_have_value('b')
        if identifier == 'a':
            await dialog.get_by_role('checkbox', name='Research').uncheck()
            await expect(dialog.get_by_role('status')).to_contain_text('Select one')
        api.sockets[identifier].send(json.dumps({'type': 'state', 'state': 'ready'}))
        if identifier == 'a':
            await dialog.get_by_role('checkbox', name='Research').check()
        await expect(dialog.get_by_label('Run group task', exact=True)).to_be_enabled()
    evidence = tmp_path
    await page.screenshot(path=str(evidence / 'group-task.png'))
    api.fail = 'group'
    await dialog.get_by_label('Run group task', exact=True).click()
    await expect(dialog.get_by_role('status')).to_contain_text('busy')
    await expect(dialog.get_by_label('Group task prompt')).to_have_value('Compare alternatives')
    api.fail = None
    await dialog.get_by_label('Run group task', exact=True).click()
    await expect(dialog).not_to_be_visible()
    call = [c for c in api.calls if c['action'] == 'group'][-1]
    assert call == {'action': 'group', 'targets': ['a'], 'synthesis_target': 'b', 'prompt': 'Compare alternatives'}
    assert not errors


async def test_ports_runner_identity_no_automatic_execution_and_drafts(board_page, tmp_path):
    page, api, errors = board_page
    await install_factory(page, api)
    api.state['nodes'] = [terminal('worker', 'Builder', x=430), terminal('native', 'Native', 'native', 1050)]
    api.state['factory_nodes'] = [
        dict(id='step', title='Build', kind='task', prompt='Make the requested change.',
             status='draft', last_run=None, layout={'x': 20, 'y': 30, 'width': 360, 'height': 500}),
        dict(id='review', title='Review', kind='task', prompt='Review evidence.',
             status='draft', last_run=None, layout={'x': 20, 'y': 570, 'width': 360, 'height': 460}),
    ]
    await sync(page)
    step = page.locator('[data-factory-node="step"]')
    output = step.get_by_label('Link from Build', exact=True)
    target = page.get_by_label('Link to Builder', exact=True)
    await page.get_by_label('Link from Native', exact=True).click()
    await expect(step.get_by_label('Link to Build', exact=True)).to_have_attribute('aria-disabled', 'true')
    await page.keyboard.press('Escape')
    await output.press('Enter')
    await expect(target).to_have_class('ds-port-pill ds-link-target')
    await target.click()
    await expect(output).to_have_attribute('aria-pressed', 'false')
    links = [(c['source'], c['source_port'], c['target']) for c in api.calls if c['action'] == 'factory_flow_link']
    assert links == [('step', 'out', 'worker')]

    await step.get_by_label('Configure Build', exact=True).click()
    editor = page.get_by_label('Operation settings', exact=True)
    await editor.locator('.ds-manual-step > summary').click()
    summary = editor.locator('.ds-runner-summary')
    run = editor.get_by_label('Run step', exact=True)
    runner = editor.get_by_label('Run in Workflow terminal', exact=True)
    await expect(summary).to_contain_text('Choose an existing Workflow terminal')
    await expect(run).to_be_disabled()
    await runner.select_option('worker')
    await expect(summary).to_contain_text('Builder · codex · model at launch: codex-fixture')
    await editor.get_by_label('Save step', exact=True).click()
    await expect(run).to_be_enabled()
    assert not any(c['action'] == 'factory_dispatch' for c in api.calls)

    api.sockets['worker'].send(json.dumps({'type': 'state', 'state': 'starting'}))
    await expect(run).to_be_disabled()
    await expect(summary).to_contain_text('Not ready: starting')
    await expect(runner).to_have_value('worker')
    api.sockets['worker'].send(json.dumps({'type': 'state', 'state': 'ready'}))
    await expect(run).to_be_enabled()
    await run.click()
    await expect(editor.locator('.ds-step-status')).to_have_text('completed')
    assert [(c['node'], c['target']) for c in api.calls if c['action'] == 'factory_dispatch'] == [('step', 'worker')]

    instructions = editor.get_by_label('Step instructions')
    await instructions.fill('Preserve unsaved instructions.')
    await sync(page)
    await expect(instructions).to_have_value('Preserve unsaved instructions.')
    await expect(run).to_be_disabled()
    await editor.get_by_label('Close operation settings', exact=True).click()
    await output.click()
    await page.get_by_label('Link to Review', exact=True).click()
    await expect(output).to_have_attribute('aria-pressed', 'false')
    links = [(c['source'], c['source_port'], c['target']) for c in api.calls if c['action'] == 'factory_flow_link']
    assert links == [('step', 'out', 'worker'), ('step', 'out', 'review')]
    assert [(c['node'], c['target']) for c in api.calls if c['action'] == 'factory_dispatch'] == [('step', 'worker')]

    evidence = tmp_path
    await page.get_by_label('Fit all nodes', exact=True).click()
    await page.screenshot(path=str(evidence / 'factory-wide.png'))
    await page.set_viewport_size({'width': 720, 'height': 900})
    await page.get_by_label('Add terminal', exact=True).click()
    await expect(page.get_by_role('dialog', name='New terminal', exact=True)).to_be_in_viewport()
    await page.screenshot(path=str(evidence / 'create-compact.png'))
    assert not errors
