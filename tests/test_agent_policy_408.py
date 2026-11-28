"""Agent orchestration never grants its child additional tool permissions."""
import time

import pytest

from dream.core import policy
from dream.core.execution import ExecutionScope


@pytest.mark.parametrize('name', ['agent_catalog', 'agent_status'])
@pytest.mark.parametrize('mode', policy.MODES)
def test_agent_metadata_is_readonly_in_every_mode(tmp_path, name, mode):
    assert policy.capability(name) == policy.READONLY
    assert policy.decide(name, {}, mode, tmp_path)[0] == 'allow'


@pytest.mark.parametrize('mode', policy.MODES)
def test_scoped_agent_stop_remains_available_when_owner_mode_changes(tmp_path, mode):
    assert policy.decide('agent_stop', {}, mode, tmp_path)[0] == 'allow'


@pytest.mark.parametrize('name', ['agent_start', 'agent_message'])
def test_start_and_followup_obey_mode_with_plan_ceiling(tmp_path, name):
    assert policy.decide(name, {}, 'auto', tmp_path)[0] == 'allow'
    assert policy.decide(name, {}, 'plan', tmp_path)[0] == 'allow'
    for mode in ('ask', 'accept-edits'):
        assert policy.decide(name, {}, mode, tmp_path)[0] == 'ask'


def test_agent_controls_do_not_broaden_red_team_targets(tmp_path):
    target = tmp_path / 'target'
    target.mkdir()
    scope = ExecutionScope(tmp_path, red_team=True, target_roots=(target,), expires_at=time.monotonic() + 30)
    for mode in ('plan', 'auto'):
        for name in ('agent_start', 'agent_message'):
            assert policy.decide(name, {}, mode, tmp_path, execution_scope=scope)[0] == 'deny'
        assert policy.decide('agent_stop', {}, mode, tmp_path, execution_scope=scope)[0] == 'allow'


@pytest.mark.parametrize('name', ['agent_catalog', 'agent_status', 'agent_start', 'agent_message', 'agent_stop'])
def test_external_and_self_built_names_cannot_inherit_agent_authority(tmp_path, monkeypatch, name):
    assert policy.decide('remote__' + name, {}, 'auto', tmp_path)[0] == 'ask'
    assert policy.decide('remote__' + name, {}, 'plan', tmp_path)[0] == 'deny'
    monkeypatch.setattr(policy, '_CUSTOM_NAMES', {name})
    assert policy.decide(name, {}, 'auto', tmp_path)[0] == 'ask'
    assert policy.decide(name, {}, 'plan', tmp_path)[0] == 'deny'
