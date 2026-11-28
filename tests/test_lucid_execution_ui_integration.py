"""Positive browser integration with a real managed child and scripted provider."""
import asyncio
import json
from pathlib import Path
import sys

import pytest
from playwright.async_api import expect

from dream.mission_runs import JsonWorker
from test_lucid_execution_integration import DRIVER
from test_lucid_swarm_integration import SWARM_DRIVER
from test_mission_runs_ui import execution as ui_fixture


@pytest.mark.parametrize('strategy', ['sequence', 'swarm'])
async def test_browser_integrates_only_after_real_checked_child_and_review(tmp_path, monkeypatch, strategy):
    fixture = ui_fixture.__wrapped__(tmp_path, monkeypatch)
    state = await anext(fixture)
    processes = []
    try:
        driver = tmp_path / 'fixture-worker.py'
        driver.write_text(SWARM_DRIVER if strategy == 'swarm' else DRIVER)

        async def factory(manifest):
            options = json.loads(Path(manifest).read_text())['options']
            assert options.get('strategy', 'sequence') == strategy
            assert {k: options[k] for k in ('provider', 'model', 'profile', 'effort')} == {
                'provider': 'codex', 'model': 'fixture-model', 'profile': 'balanced', 'effort': 'high',
            }
            program = 'import runpy,sys;sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name="__main__")'
            swarm_args = ['parent', str(tmp_path / 'timing.jsonl')] if strategy == 'swarm' else []
            process = await asyncio.create_subprocess_exec(
                sys.executable, '-c', program, str(driver), str(manifest), *swarm_args,
                cwd=str(Path(__file__).resolve().parents[1]),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=65537,
            )
            processes.append(process)
            return JsonWorker(process)

        state.service.worker_factory = factory
        page = state.page
        await page.get_by_role('button', name='Review launch', exact=True).click()
        launch = page.get_by_role('form', name='Review mission launch', exact=True)
        await launch.get_by_role('combobox', name='Execution style', exact=True).select_option(strategy)
        await launch.get_by_role('combobox', name='Mission provider', exact=True).select_option('codex')
        model = launch.get_by_role('combobox', name='Mission model', exact=True)
        await expect(model.locator('option[value="fixture-model"]')).to_be_enabled()
        await model.select_option('fixture-model')
        await launch.get_by_role('combobox', name='Mission profile', exact=True).select_option('balanced')
        await launch.get_by_role('combobox', name='Reasoning effort', exact=True).select_option('high')
        await launch.get_by_role('textbox', name='Allowed file paths — one per line').fill('result.txt')
        await launch.get_by_role('button', name='Add file check', exact=True).click()
        await launch.get_by_role('textbox', name='File path', exact=True).fill('result.txt')
        await launch.get_by_role('combobox', name='Check', exact=True).select_option('text')
        await launch.get_by_role('textbox', name='Expected value').fill('checked output')
        await launch.get_by_role('button', name='Review launch', exact=True).click()

        confirm = page.get_by_role('form', name='Confirm mission launch', exact=True)
        await expect(confirm).to_be_visible()
        assert processes == []
        await confirm.get_by_role(
            'checkbox', name='I reviewed the model, limits, file checks and command arguments.',
        ).check()
        await confirm.get_by_role('button', name='Start mission', exact=True).click()

        async def completion():
            while True:
                data = await state.service.dispatch('run_list', {}, workspace=state.workspace, session_id='run-ui')
                runs = data['runs']
                if runs and runs[0]['status'] not in {'starting', 'preparing', 'running'}:
                    return runs[0]
                await asyncio.sleep(.025)

        run = await asyncio.wait_for(completion(), 15)
        assert run['status'] == 'accepted', run
        assert len(processes) == 1
        output = state.workspace / 'result.txt'
        assert output.read_text() == 'original\n'
        await page.get_by_role('button', name='Refresh', exact=True).click()
        await expect(page.locator('.nd-run-status')).to_have_text('accepted')
        await page.get_by_role('button', name='Review changes', exact=True).click()
        form = page.get_by_role('form', name='Review isolated changes')
        await expect(form).to_be_visible()
        await expect(form.locator('pre').first).to_contain_text('checked output')
        assert output.read_text() == 'original\n'
        await form.get_by_role('checkbox', name='Apply these reviewed changes to the original project.').check()
        await page.screenshot(path=str(tmp_path / 'checked-review-1440.png'))
        await form.get_by_role('button', name='Integrate reviewed changes', exact=True).click()
        await expect(page.locator('.nd-run-status')).to_have_text('integrated')
        assert output.read_text() == 'checked output'
        assert state.prompts == []
    finally:
        try:
            await anext(fixture)
        except StopAsyncIteration:
            pass
        assert all(process.returncode is not None for process in processes)
