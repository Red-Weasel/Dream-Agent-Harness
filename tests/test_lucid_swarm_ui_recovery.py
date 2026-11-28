"""Swarm recovery IDs travel from real saved journals through the browser form."""
import json
from pathlib import Path
import subprocess
import sys

import pytest
from playwright.async_api import expect

from dream.core.run_state import RunState, digest
from dream.core.task_checkpoints import ManagedTaskCoordinator
from dream.memory.store import MemoryStore
from dream.memory.tasks import TaskStore
from dream.mission_swarm_store import SwarmStore
from test_mission_runs_ui import FixtureWorker, execution as ui_fixture, prepare


@pytest.mark.parametrize('missing_journal', [False, True])
async def test_browser_reconciles_exact_swarm_child_action_and_check_ids(tmp_path, monkeypatch, missing_journal):
    fixture = ui_fixture.__wrapped__(tmp_path, monkeypatch)
    state = await anext(fixture)
    claims = []
    action_ids = []
    try:
        def factory(path):
            manifest = json.loads(path.read_text())
            worker = FixtureWorker(manifest)
            state.workers.append(worker)
            if not manifest.get('resume'):
                store = SwarmStore(manifest['state_dir'])
                store.create(manifest)
                claim = store.reserve_task(manifest['plan']['tasks'][0]['task_id'])
                claims.append(claim)
                # A real exited fixture process supplies a truthful ownership
                # identity; recovery must never inspect an active worker.
                owner = subprocess.run([sys.executable, '-c',
                    "import json,os,pathlib;pid=os.getpid();ticks=pathlib.Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19];print(json.dumps({'pid':pid,'proc_start_ticks':ticks}))"],
                    capture_output=True, text=True, check=True)
                (Path(claim['state_dir']) / 'worker-owner.json').write_text(owner.stdout)
                (Path(claim['state_dir']) / '.worker.lock').touch(mode=0o600)
                (Path(manifest['state_dir']) / 'worker-owner.json').write_text(owner.stdout)
                base = Path(claim['state_dir']) / 'schedules'
                child = RunState(base / 'children')
                (child.path / 'contract.md').write_text('Inspect the output')
                child.record('created', goal='Inspect the output', contract='Inspect the output',
                    contract_sha256=digest('Inspect the output'), worker_workspace=claim['workspace'],
                    status='running', uncertain=False)
                database = MemoryStore(Path(claim['state_dir']) / 'tasks.db')
                try:
                    coordinator = ManagedTaskCoordinator(child, TaskStore(database), verification_authority=object())
                    coordinator.attach(standing_rules='Owner-approved fixture rules')
                    action_ids.append(coordinator.begin_action('write_file', {'path': 'result.txt'}))
                finally:
                    database.close()
                child.record('interrupted', phase_check={'id': 'check-one', 'status': 'started',
                                'check_name': 'Review output', 'check_version': 'v1'})
                child.close()
                schedule = RunState(base)
                schedule.record('schedule_checkpoint', phase_schedule={'cursor': 0,
                    'phases': [{'run_id': child.run_id}], 'dispatches': 1,
                    'deadline': store.snapshot()['deadline']})
                schedule.close()
                if missing_journal:
                    (child.path / 'ledger.jsonl').rename(child.path / 'ledger.retained')
                worker.queue.put_nowait(None)
            return worker

        state.service.worker_factory = factory
        page = state.page
        await prepare(state)
        await page.get_by_role('combobox', name='Execution style').select_option('swarm')
        await page.get_by_role('form', name='Review mission launch').get_by_role('button', name='Review launch', exact=True).click()
        await expect(page.get_by_role('form', name='Confirm mission launch')).to_be_visible()
        await page.get_by_role('checkbox', name='I reviewed the model, limits, file checks and command arguments.').check()
        await page.get_by_role('button', name='Start mission', exact=True).click()
        await page.get_by_role('button', name='Refresh', exact=True).click()
        await expect(page.locator('.nd-run-status')).to_have_text('needs attention')
        await page.get_by_role('button', name='Review recovery', exact=True).click()
        if missing_journal:
            form = page.get_by_role('form', name='Review mission recovery')
            await expect(form.locator('p.nd-mission-error')).to_contain_text('saved schedule is unavailable')
            await expect(form.get_by_role('button', name='Resume mission', exact=True)).to_be_disabled()
            assert not any(req.url.endswith('/api/missions/run_resume') for req in state.requests)
            return
        prefix = claims[0]['claim_token'] + ':'
        await page.get_by_role('button', name='Add action review', exact=True).click()
        await page.get_by_role('combobox', name='Saved action ID', exact=True).select_option(prefix + action_ids[0])
        await page.get_by_role('textbox', name='Observed action effects', exact=True).fill('Inspected the isolated write; no original project changes.')
        await page.get_by_role('button', name='Add check review', exact=True).click()
        await page.get_by_role('combobox', name='Saved check ID', exact=True).select_option(prefix + 'check-one')
        await page.get_by_role('textbox', name='Observed check result', exact=True).fill('Inspected unfinished acceptance check.')
        await page.get_by_role('textbox', name='Recovery notes', exact=True).fill('Reviewed this child journal before continuing.')
        await page.get_by_role('checkbox', name='I reviewed the recorded actions and their possible effects.').check()
        await page.get_by_role('button', name='Resume mission', exact=True).click()
        await expect(page.get_by_role('form', name='Review mission recovery')).to_have_count(0)
        request = next(req for req in state.requests if req.url.endswith('/api/missions/run_resume'))
        assert set(request.post_data_json['reconciled_actions']) == {prefix + action_ids[0]}
        assert set(request.post_data_json['reconciled_checks']) == {prefix + 'check-one'}
        assert (state.workspace / 'result.txt').read_text() == 'original\n'
    finally:
        try:
            await anext(fixture)
        except StopAsyncIteration:
            pass
