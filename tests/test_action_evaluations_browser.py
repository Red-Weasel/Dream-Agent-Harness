"""Real Lucid UI -> evaluation service -> owned child -> synthetic HTTP -> host grade."""
import pytest
from playwright.async_api import expect

from test_evaluations_ui import evaluations
from test_action_evaluations import server


@pytest.mark.parametrize('evaluations', ['real'], indirect=True)
async def test_action_comparison_browser_runs_actual_children(evaluations, server):
    state, page = evaluations, evaluations.page
    endpoint, requests, _ = server
    await page.get_by_label('Evaluation suite', exact=True).select_option('tool-action-comparison-v1')
    await page.get_by_label('Provider', exact=True).select_option('machx')
    model = page.get_by_role('combobox', name='Model', exact=True)
    await model.select_option('synthetic-fixture')
    await expect(model).to_have_value('synthetic-fixture')
    await page.get_by_label('Local endpoint', exact=True).fill(endpoint)
    await page.get_by_label('Seconds per case', exact=True).fill('15')
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    review = page.get_by_role('region', name='Reviewed evaluation')
    await review.get_by_text('Cases, settings and limits', exact=True).click()
    await expect(review.locator('pre')).to_be_visible()
    await expect(review.locator('pre')).to_contain_text('synthetic-fixture')
    assert requests == []
    await page.get_by_role('button', name='Start evaluation', exact=True).click()
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('completed', timeout=45000)
    results = page.get_by_role('region', name='Auto versus Required action results')
    await expect(results).to_contain_text('Auto')
    await expect(results).to_contain_text('Required actions')
    assert requests and {r['tool_choice'] for r in requests} == {'auto', 'required'}
    saved = await state.service.dispatch('runs', {}, workspace=str(state.workspace), session_id='eval-ui')
    record = saved['runs'][0]
    run = (await state.service.dispatch('status', {'run_id': record['id']},
        workspace=str(state.workspace), session_id='eval-ui'))['run']
    assert run['counts']['passed'] == 6, run
    assert all(c['task_passed'] and c['protocol_passed'] for c in run['cases'])
    assert all(r['model'] == 'synthetic-fixture' for r in requests)
    assert list(state.workspace.iterdir()) == []
