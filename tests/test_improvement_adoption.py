"""Applicability display never turns a committed rollback into a settings failure."""
from dream.improvement_adoption import _runtime_status
from dream.improvement_store import AdoptionStore
from test_improvement_store import BUNDLE, SELECTION, profile


def test_dormant_runtime_is_distinguished_from_retained_approval(tmp_path):
    store = AdoptionStore(tmp_path / 'private')
    stored = store.adopt(tmp_path, SELECTION, bundle=BUNDLE,
        runtime_profile={**profile(), 'context_tokens': 99}, expected_revision=0,
        request_id='adopt', run_id='trial', candidate_id='candidate1', evidence_sha256='a' * 64)
    shown = _runtime_status(stored, SELECTION)
    assert shown['active']['bundle'] == BUNDLE and shown['runtime_compatible'] is False


def test_invalid_current_settings_do_not_obscure_successful_state_changes(tmp_path, monkeypatch):
    store = AdoptionStore(tmp_path / 'private')
    stored = store.adopt(tmp_path, SELECTION, bundle=BUNDLE, runtime_profile=profile(),
        expected_revision=0, request_id='adopt', run_id='trial', candidate_id='candidate1', evidence_sha256='a' * 64)
    from dream.core import profiles
    def invalid(*args, **kwargs):
        raise ValueError('private invalid configuration')
    monkeypatch.setattr(profiles, 'resolve_profile', invalid)
    shown = _runtime_status(stored, SELECTION)
    assert shown['revision'] == 1 and shown['runtime_compatible'] is False
    rolled_back = store.rollback(tmp_path, SELECTION, expected_revision=1, request_id='back')
    assert _runtime_status(rolled_back, SELECTION)['runtime_compatible'] is True
    assert _runtime_status(rolled_back, SELECTION)['active'] is None
