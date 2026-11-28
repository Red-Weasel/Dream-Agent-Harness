"""Offline qualification must exercise today's product and bind its implementation."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_qualification_managed_gates import qualifier as _qualifier, checkout as _checkout

qualifier = _qualifier
checkout = _checkout


# These are behavioral boundaries, not an exhaustive duplicate of the runner's
# inventory: history authority, workspace isolation, model edits and browser use.
CONTRACTS = {
    'qualification': {'tests/test_qualification_process_lifetime.py',
                      'tests/test_production_gate_inventory.py',
                      'tests/test_qualification_managed_gates.py'},
    'cli_sdk': {'tests/test_council_retirement.py', 'tests/test_studio_accounts.py',
                'tests/test_chat_workbench.py', 'tests/test_home_settings_flow.py',
                'tests/test_provider_login.py', 'tests/test_sdk_cancellation_history.py'},
    'context': {'tests/test_context_publication_recovery.py', 'tests/test_context_retention.py',
                'tests/test_resume_owner_retention.py', 'tests/test_compaction_protocol_floor.py'},
    'tools': {'tests/test_permission_hardening.py', 'tests/test_automation_tool_schema.py'},
    'bots_recovery': {'tests/test_bots_recovery.py', 'tests/test_bots_turn_exit_recovery.py',
                      'tests/test_bots_recovery_completed.py',
                      'tests/test_bots_recovery_closure.py',
                      'tests/test_bots_recovery_faults.py', 'tests/test_bots_action_receipts.py',
                      'tests/test_bots_recovery_ui.py'},
    'local_fixture': {'tests/test_local_eval_setup_recovery.py'},
    'settings_identity': {'tests/test_settings_workspace_fence.py',
                          'tests/test_settings_workspace_ui.py', 'tests/test_runtime_identity_ui.py'},
    'board': {'tests/test_design_board_store.py', 'tests/test_design_board_routes.py',
              'tests/test_design_board_compare_routes.py', 'tests/test_design_board_compare_uploads.py',
              'tests/test_design_board_tools.py', 'tests/test_design_board_files.py',
              'tests/test_design_board_source.py', 'tests/test_design_board_lock_contention.py',
              'tests/test_design_board_free_placement.py', 'tests/test_design_board_studio_consistency.py'},
    'board_ui': {'tests/test_design_board_integration.py',
                 'tests/test_design_board_compare_ui.py', 'tests/test_design_board_compare_integration.py',
                 'tests/test_design_board_compare_followup_ui.py',
                 'tests/test_design_board_studio_ui.py', 'tests/test_board_feedback_prototypes.py',
                 'tests/test_design_board_workspace.py'},
}
RETIRED_UI = {'tests/test_council_ui.py', 'tests/test_council_login_ui.py',
              'tests/test_session_navigation_ui.py', 'tests/test_session_navigation_mobile_ui.py'}
CRITICAL = {'http', 'cli_sdk', 'tools', 'delivery', 'continuity', 'package', 'managed',
            'context', 'local_fixture', 'worker_storage', 'bots_recovery'}
BINDINGS = {
    'context': ('dream/core/context_file.py', 'dream/core/session_recovery.py',
                'dream/core/conversation_rewind.py', 'dream/core/turn_origin.py'),
    'tools': ('dream/tools/automation_tools.py',),
    'bots_recovery': ('dream/bots/host.py', 'dream/bots/engine.py', 'dream/bots/action_receipts.py',
                      'dream/bots/recovery.py', 'dream/bots/static/bots.js', 'dream/bots/static/bots.css'),
    'settings_identity': ('dream/gui/settings_app.py', 'dream/gui/static/nested.js'),
    'board': ('dream/gui/design_board.py', 'dream/gui/design_board_files.py',
              'dream/gui/design_board_compare.py',
              'dream/gui/design_board_source.py', 'dream/tools/design_tools.py'),
    'board_ui': ('dream/gui/static/design-board.js', 'dream/gui/static/design-board.css',
                 'dream/gui/static/design-board-compare.js', 'dream/gui/static/design-board-compare.css',
                 'dream/gui/static/design-board-integration.js', 'dream/gui/static/index.html'),
}


@pytest.mark.parametrize('gate', CONTRACTS)
def test_fixed_gate_executes_current_behavioral_contracts(qualifier, checkout, tmp_path, monkeypatch, gate):
    if gate == 'local_fixture':
        skill = checkout / 'skills/fixture/SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('---\nname: fixture\ndescription: Generic fixture.\n---\nGeneric steps.\n')
    assert CRITICAL <= qualifier.GATES.keys(), 'Existing qualification families must remain available'
    assert gate in qualifier.GATES, f'Missing product qualification family: {gate}'
    calls = []

    def process(argv, **kwargs):
        calls.append(argv)
        selected = [arg for arg in argv if arg.startswith('tests/')]
        assert CONTRACTS[gate] <= set(selected)
        assert not RETIRED_UI.intersection(selected), 'Retired screens cannot qualify current navigation'
        assert len(selected) == len(set(selected)), 'Each contract should run once per gate'
        assert all((checkout / name).is_file() for name in selected)
        assert Path(kwargs['env']['HOME']) != Path.home()
        assert kwargs['env']['CUDA_VISIBLE_DEVICES'] == ''
        junit = Path(next(arg.split('=', 1)[1] for arg in argv if arg.startswith('--junitxml=')))
        junit.write_text('<testsuite tests="1"><testcase classname="fixture" name="boundary"/></testsuite>')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(qualifier, '_run_fixture_process', process)
    output = tmp_path / 'report.json'
    assert qualifier.main(['--gate', gate, '--output', str(output)]) == 0
    report = json.loads(output.read_text())
    assert len(calls) == 1
    assert CONTRACTS[gate] <= report['source_sha256'].keys()
    assert report['live_provider_inference']['status'] == 'not_run'
    assert report['owner_desktop_acceptance']['status'] == 'not_run'


@pytest.mark.parametrize('gate,source', [(gate, source) for gate, paths in BINDINGS.items() for source in paths])
@pytest.mark.parametrize('mutation', ['changed', 'missing'])
def test_new_runtime_boundaries_cannot_drift_behind_passing_fixtures(
        qualifier, checkout, tmp_path, monkeypatch, gate, source, mutation):
    target = checkout / source
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('original implementation\n')
    if mutation == 'missing':
        target.unlink()

    def run(name, *, timeout):
        if mutation == 'changed':
            target.write_text('different implementation\n')
        return {'status': 'verified', 'exit_code': 0, 'tests': 1}

    monkeypatch.setattr(qualifier, 'run_gate', run)
    output = tmp_path / 'report.json'
    assert qualifier.main(['--gate', gate, '--output', str(output)]) == 1
    report = json.loads(output.read_text())
    assert source in report['source_sha256']
    assert report['source_consistency']['status'] == 'failed'


def test_offline_board_inventory_has_real_files_and_no_native_desktop_gate(qualifier):
    assert len(qualifier.SOURCES) == len(set(qualifier.SOURCES))
    for path in qualifier.SOURCES:
        assert (qualifier.ROOT / path).is_file(), path
    for gate in ('board', 'board_ui'):
        assert gate in qualifier.GATES
        for path in qualifier.GATES[gate]:
            assert (qualifier.ROOT / path).is_file(), path
            assert '_native' not in path, 'Native desktop evidence is a separate explicit qualification'


def test_default_qualification_includes_its_own_lifetime_and_inventory_guards(
        qualifier, checkout, tmp_path, monkeypatch):
    skill = checkout / 'skills/fixture/SKILL.md'
    skill.parent.mkdir(parents=True)
    skill.write_text('---\nname: fixture\ndescription: Generic fixture.\n---\nGeneric steps.\n')
    selected = []

    def run(name, *, timeout):
        selected.append(name)
        return {'status': 'verified'}

    monkeypatch.setattr(qualifier, 'run_gate', run)
    output = tmp_path / 'default-report.json'
    assert qualifier.main(['--output', str(output)]) == 0
    assert 'qualification' in selected
    assert CRITICAL <= set(selected)
    report = json.loads(output.read_text())
    assert CONTRACTS['qualification'] <= report['source_sha256'].keys()
