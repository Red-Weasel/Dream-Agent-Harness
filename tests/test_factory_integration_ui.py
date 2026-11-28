"""Factory UI through the real authenticated action route and persistent store.

All terminals/receipts use fixture data; no process, model or account is started.
"""
from pathlib import Path

import httpx
import pytest
from playwright.async_api import expect

from dream.gui.bus import EventBus
from dream.gui.deepsleep import DeepSleep, Node, layout
from dream.gui.server import StudioServer
from test_deepsleep_ui import sync, board_page  # noqa: F401


@pytest.fixture
async def factory(board_page, tmp_path):
    page, _, errors = board_page
    deliveries = []
    def request(base, token, envelope):
        deliveries.append(envelope)
        return dict(envelope, state='completed', result='Fixture checks passed.', error='')
    board = DeepSleep(lambda: tmp_path, lambda: 'http://127.0.0.1:1', child_request=request)
    board.nodes['builder'] = Node('builder', 'codex', '', 'Builder', layout({'x':700,'y':100}),
                                  state='ready', address=('http://127.0.0.1:1','fixture'), profile='dream')
    board.save()
    server = StudioServer(EventBus(), session={'workspace':str(tmp_path)})
    server.token = 'fixture-token'
    server._deepsleep = board
    # Studio's own-origin boundary intentionally rejects arbitrary Host values.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        async def route(route):
            req = route.request
            response = await client.request(req.method, '/api/deepsleep', content=req.post_data,
                headers={'X-Dream-Token':'fixture-token', 'Content-Type':'application/json'})
            await route.fulfill(status=response.status_code, body=response.content, content_type='application/json')
        await page.route('**/api/deepsleep', route)
        await sync(page)
        yield page, board, deliveries, errors


async def create(page, title, kind='task'):
    await page.get_by_role('button',name='Add instruction node',exact=True).click()
    await page.get_by_role('dialog',name='Add operation').get_by_role('button',name='Agent task',exact=True).click()
    dialog = page.get_by_role('dialog',name='New operation')
    await dialog.get_by_label('Step title').fill(title)
    await dialog.get_by_label('Step kind').select_option(kind)
    await dialog.get_by_label('Step instructions').fill('Check the acceptance criteria and report evidence.')
    await dialog.get_by_role('button',name='Create instruction node',exact=True).click()
    card = page.locator('.ds-factory-node').filter(has=page.locator('h2',has_text=title))
    await expect(card).to_be_visible()
    return card


async def test_create_edit_link_run_and_persistence_via_real_route(factory):
    page, board, deliveries, errors = factory
    card = await create(page,'Build')
    key = next(iter(board.factory.nodes))
    editor = page.get_by_label('Operation settings',exact=True)
    await editor.locator('.ds-manual-step > summary').click()
    await editor.get_by_label('Connect step to').select_option('builder')
    await editor.get_by_role('button',name='Connect manual dependency or runner',exact=True).click()
    await editor.get_by_label('Run in Workflow terminal').select_option('builder')
    await editor.get_by_label('Save step',exact=True).click()
    await editor.get_by_role('button',name='Run step',exact=True).click()
    await expect(editor.locator('.ds-step-status')).to_have_text('completed')
    assert len(deliveries) == 1 and 'Check the acceptance criteria' in deliveries[0]['prompt']
    await editor.get_by_label('Step instructions').fill('A retained draft across stale save rejection.')
    await board.action({'action':'factory_update','node':key,'title':'Build changed elsewhere',
                        'revision':board.factory.revision})
    await editor.get_by_role('button',name='Save step',exact=True).click()
    await expect(editor.locator('.ds-step-status')).to_contain_text('draft is kept')
    await expect(editor.get_by_label('Step instructions')).to_have_value('A retained draft across stale save rejection.')
    await editor.get_by_role('button',name='Save step',exact=True).click()
    await expect(editor.locator('.ds-step-status')).not_to_contain_text('draft is kept')
    restored = DeepSleep(board.workspace,board.base_url)
    assert restored.factory.nodes[key]['prompt'] == 'A retained draft across stale save rejection.'
    assert len(restored.factory.links) == 1 and len(restored.nodes) == 1
    assert len(deliveries) == 1 and not errors


async def test_starter_includes_maintenance_and_never_runs_a_terminal(factory):
    page, board, deliveries, errors = factory
    await page.get_by_role('button',name='Create software factory template',exact=True).click()
    await page.get_by_role('button',name='Add software factory template',exact=True).click()
    await expect(page.locator('.ds-factory-node')).to_have_count(8)
    assert [n['title'] for n in board.factory.nodes.values()] == [
        'Brief','Plan','Build','Test','Review','Approval','Deploy','Maintenance']
    assert len(board.factory.links) == 7 and not deliveries
    approval = page.get_by_role('article',name='Approval',exact=True)
    await approval.get_by_label('Configure Approval',exact=True).click()
    editor = page.get_by_label('Operation settings',exact=True)
    await editor.locator('.ds-manual-step > summary').click()
    await editor.get_by_role('button',name='Approve step',exact=True).click()
    await expect(editor.locator('.ds-step-status')).to_contain_text('preceding')
    restored = DeepSleep(board.workspace,board.base_url)
    assert len(restored.factory.nodes) == 8 and not deliveries
    shots = Path('/tmp/dream-factory-integration-review')
    shots.mkdir(exist_ok=True)
    await page.screenshot(path=str(shots/'software-factory.png'))
    await page.get_by_label('Reset zoom to 100%').click()
    maintenance = page.get_by_role('article',name='Maintenance',exact=True)
    await maintenance.scroll_into_view_if_needed()
    await page.screenshot(path=str(shots/'maintenance.png'))
    assert not errors
