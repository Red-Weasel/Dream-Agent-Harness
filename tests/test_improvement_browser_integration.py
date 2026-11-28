"""Real Chromium → Studio HTTP → checked children → durable guidance adoption."""
import asyncio
from pathlib import Path
import sys

import pytest
from playwright.async_api import expect

from dream.improvement_store import AdoptionStore
from dream.mission_runs import JsonWorker
from test_evaluations_ui import evaluations
from test_improvement_end_to_end import GUIDANCE_MARKER, checked_driver


# Register the existing private real StudioServer/Chromium fixture.
assert evaluations


@pytest.mark.asyncio
@pytest.mark.parametrize('evaluations', ['real'], indirect=True)
async def test_browser_checked_experiment_review_adoption_and_rollback(evaluations, tmp_path):
    state, page = evaluations, evaluations.page
    store = AdoptionStore(tmp_path / 'browser-guidance')
    state.server._improvement_store = store
    state.service.adoption_store = store
    driver = tmp_path / 'browser_checked_driver.py'
    driver.write_text(checked_driver())
    children = []
    original = {p.relative_to(state.workspace): p.read_bytes()
                for p in state.workspace.rglob('*') if p.is_file()}

    async def factory(path):
        program = 'import runpy,sys;sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name="__main__")'
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', program, str(driver), str(path),
            cwd=str(Path(__file__).resolve().parents[1]), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=65537)
        children.append(child)
        return JsonWorker(child)

    state.service.worker_factory = factory
    await page.get_by_label('Evaluation suite', exact=True).select_option('improvement-files-v1')
    await page.get_by_label('Candidate bundles', exact=True).select_option('1')
    await page.get_by_label('Repetitions per task', exact=True).select_option('1')
    await page.get_by_label('Try a composed candidate', exact=True).uncheck()
    await page.get_by_label('Managed dispatches per case', exact=True).fill('4')
    await page.get_by_label('Seconds per case', exact=True).fill('30')
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(page.get_by_role('region', name='Reviewed evaluation')).to_contain_text('13 trial and proposal stages')
    assert not children and not state.service.tasks
    await page.get_by_role('button', name='Start experiment', exact=True).click()
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('completed', timeout=90000)
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('13 of 13')
    await expect(page.locator('.nd-eval-case[data-status=passed]')).to_have_count(11)
    await expect(page.locator('.nd-eval-case[data-status=failed]')).to_have_count(2)
    await expect(page.locator('.nd-eval-experiment')).to_contain_text('Candidate ready for review.')
    comparison = page.get_by_role('table', name='Observed trials by guidance bundle', exact=True)
    candidate_row = comparison.get_by_role('row').filter(has_text='Exact checks')
    await expect(candidate_row).to_contain_text('Eligible')
    await expect(candidate_row.get_by_role('cell').nth(0)).to_have_text('3 passed / 3 planned (3 observed)')
    await expect(candidate_row.get_by_role('cell').nth(1)).to_have_text('3 passed / 3 planned (3 observed)')
    await expect(page.locator('.nd-eval-facts')).to_contain_text('Not reported')
    assert len(children) == 13 and all(child.returncode == 0 for child in children)
    assert not state.service.workers
    run = next(iter(state.service.live.values()))
    selection = run['selection']
    assert store.status(state.workspace, selection)['active'] is None

    section = page.get_by_role('region', name='Guidance adoption')
    await expect(section).to_contain_text('Revision 0')
    adopt = page.get_by_role('button', name='Adopt reviewed candidate', exact=True)
    await expect(adopt).to_be_disabled()
    await section.get_by_text('Exact checks', exact=True).click()
    await section.get_by_text('prompt · changed', exact=True).click()
    await expect(section).to_contain_text(GUIDANCE_MARKER)
    review = page.get_by_label('I reviewed the bundle, trial evidence and scope below.', exact=True)
    await review.focus()
    await page.keyboard.press('Space')
    await expect(adopt).to_be_enabled()
    async with page.expect_response(lambda response: response.url.endswith('/api/evaluations/adopt')) as saving:
        await adopt.click()
    response = await saving.value
    assert response.status == 200, await response.text()
    await expect(section).to_contain_text('Revision 1')
    await expect(section).to_contain_text('Active: candidate-1')
    adopted = store.status(state.workspace, selection)
    assert adopted['revision'] == 1
    assert GUIDANCE_MARKER in adopted['active']['bundle']['prompt']
    payload = response.request.post_data_json
    assert payload['run_id'] == run['id']
    assert payload['bundle_sha256'] == adopted['active']['bundle_sha256']
    assert payload['expected_revision'] == 0 and payload['request_id']
    await expect(review).not_to_be_checked()

    await review.check()
    async with page.expect_response(lambda response: response.url.endswith('/api/evaluations/rollback')) as restoring:
        await page.get_by_role('button', name='Restore previous guidance', exact=True).click()
    response = await restoring.value
    assert response.status == 200, await response.text()
    await expect(section).to_contain_text('Revision 2. No approved guidance is active.')
    rolled_back = store.status(state.workspace, selection)
    assert rolled_back['revision'] == 2 and rolled_back['active'] is None
    assert response.request.post_data_json['selection'] == selection
    assert response.request.post_data_json['expected_revision'] == 1
    assert not [request for request in state.requests if '/api/evaluations/control' in request.url]
    assert {p.relative_to(state.workspace): p.read_bytes()
            for p in state.workspace.rglob('*') if p.is_file()} == original
    assert state.prompts == [] and state.errors == []
    await page.screenshot(path=str(tmp_path / 'real-improvement-browser-rollback.png'), full_page=True)
