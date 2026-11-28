"""Bounded peer notes are internal cognition; recipient actions retain policy."""
import pytest

from dream.core import policy


@pytest.mark.parametrize("mode", policy.MODES)
def test_internal_peer_tools_do_not_need_owner_approval(mode, tmp_path):
    assert policy.capability('list_worker_peers') == policy.READONLY
    assert policy.capability('send_worker_message') == policy.MEMORY
    for name in ('list_worker_peers', 'send_worker_message'):
        assert policy.decide(name, {'run_id': 'fixture', 'text': 'finding'}, mode, tmp_path)[0] == 'allow'


def test_peer_name_cannot_grant_foreign_or_custom_tools_authority(monkeypatch, tmp_path):
    for name in ('list_worker_peers', 'send_worker_message'):
        assert name in policy.builtin_names()
        assert policy.capability('mcp__foreign__' + name) == policy.MUTATING
        monkeypatch.setattr(policy, '_CUSTOM_NAMES', {name})
        assert policy.capability(name) == policy.MUTATING
        assert policy.decide(name, {}, 'plan', tmp_path)[0] == 'deny'
