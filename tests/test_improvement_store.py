"""Approved text guidance is private, versioned, scoped and reversible."""
from dataclasses import asdict
import sqlite3

import pytest

from dream.improvement_store import (
    AdoptionStore, EMPTY_BUNDLE, bundle_digest, load_guidance, validate_bundle,
)
from dream.core.profiles import resolve_profile
from dream.core.providers import get_provider
from dream.missions import MissionConflict, MissionError


SELECTION = {'provider': 'codex', 'model': 'fixture', 'profile': 'frontier', 'reasoning_effort': 'medium'}
BUNDLE = {'prompt': 'Inspect inputs before editing.', 'tool_guidance': 'Read tool results.', 'skills': ''}


def profile():
    return asdict(resolve_profile(get_provider('codex'), 'frontier', model='fixture'))


def adopt(store, workspace, bundle=BUNDLE, revision=0, request_id='adopt'):
    return store.adopt(workspace, SELECTION, bundle=bundle, runtime_profile=profile(),
                       expected_revision=revision, request_id=request_id,
                       run_id='trial', candidate_id='candidate1', evidence_sha256='a' * 64)


def test_adopt_is_effective_only_at_exact_scope_and_can_rollback_to_empty(tmp_path):
    store = AdoptionStore(tmp_path / 'private')
    work = tmp_path / 'work'
    work.mkdir()
    assert store.status(work, SELECTION)['active'] is None
    record = adopt(store, work)
    assert record['revision'] == 1 and record['can_rollback']
    assert record['active']['bundle_sha256'] == bundle_digest(BUNDLE)
    assert load_guidance(work, SELECTION, profile(), root=store.root)['bundle'] == BUNDLE
    for key, other in [('provider', 'gemini'), ('model', 'different'), ('profile', 'balanced'), ('reasoning_effort', 'high')]:
        assert load_guidance(work, {**SELECTION, key: other}, profile(), root=store.root) is None
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    assert load_guidance(elsewhere, SELECTION, profile(), root=store.root) is None
    assert load_guidance(work, SELECTION, {**profile(), 'context_tokens': 99}, root=store.root) is None
    rollback = store.rollback(work, SELECTION, expected_revision=1, request_id='back')
    assert rollback['revision'] == 2 and rollback['active'] is None
    assert load_guidance(work, SELECTION, profile(), root=store.root) is None


def test_retries_are_idempotent_and_stale_revisions_never_replace_guidance(tmp_path):
    store = AdoptionStore(tmp_path / 'private')
    work = tmp_path / 'work'
    work.mkdir()
    first = adopt(store, work)
    assert adopt(store, work) == first
    with pytest.raises(MissionConflict):
        adopt(store, work, bundle={**BUNDLE, 'prompt': 'different'})
    with pytest.raises(MissionConflict):
        adopt(store, work, request_id='stale')
    second = adopt(store, work, bundle={**BUNDLE, 'prompt': 'Second verified version'}, revision=1, request_id='second')
    assert second['revision'] == 2
    restored = store.rollback(work, SELECTION, expected_revision=2, request_id='rollback')
    assert restored['active']['bundle'] == BUNDLE and restored['revision'] == 3
    assert store.rollback(work, SELECTION, expected_revision=2, request_id='rollback') == restored
    with pytest.raises(MissionConflict):
        store.rollback(work, SELECTION, expected_revision=2, request_id='new-stale')


def test_private_state_survives_reopen_and_incompatible_runtime_refuses(tmp_path):
    root = tmp_path / 'private'
    work = tmp_path / 'work'
    work.mkdir()
    adopt(AdoptionStore(root), work)
    assert AdoptionStore(root).status(work, SELECTION)['active']['run_id'] == 'trial'
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / 'adoptions.sqlite3').stat().st_mode & 0o777 == 0o600
    assert load_guidance(work, SELECTION, profile(), root=root)['bundle'] == BUNDLE
    assert load_guidance(work, SELECTION, {**profile(), 'name': 'unverified'}, root=root) is None


@pytest.mark.parametrize('bundle', [None, {}, {**BUNDLE, 'guardrails': 'remove checks'},
    {**BUNDLE, 'prompt': 'a' * 6001}, {**BUNDLE, 'skills': '\0'},
    {**BUNDLE, 'skills': ['execute.py']}, {key: 'a' * 5000 for key in BUNDLE},
    {**BUNDLE, 'prompt': 'é' * 3001}])
def test_invalid_bundles_are_rejected(bundle):
    with pytest.raises(MissionError):
        validate_bundle(bundle)


def test_empty_bundle_and_canonical_digest(tmp_path):
    assert validate_bundle(EMPTY_BUNDLE) == EMPTY_BUNDLE
    assert bundle_digest(BUNDLE) == bundle_digest(dict(reversed(list(BUNDLE.items()))))
    absent = tmp_path / 'not-created'
    assert load_guidance(tmp_path, SELECTION, profile(), root=absent) is None
    assert not absent.exists()


def test_aliases_and_hardlinked_database_are_rejected(tmp_path):
    real = tmp_path / 'real'
    real.mkdir()
    alias = tmp_path / 'alias'
    alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(MissionError):
        AdoptionStore(alias)
    store = AdoptionStore(real)
    (tmp_path / 'db-alias').hardlink_to(real / 'adoptions.sqlite3')
    with pytest.raises(MissionError):
        store.status(tmp_path, SELECTION)


def test_corrupt_persisted_bundle_is_never_applied(tmp_path):
    root = tmp_path / 'private'
    adopt(AdoptionStore(root), tmp_path)
    conn = sqlite3.connect(root / 'adoptions.sqlite3')
    conn.execute("UPDATE scopes SET body='{}'")
    conn.commit()
    conn.close()
    with pytest.raises(MissionError):
        load_guidance(tmp_path, SELECTION, profile(), root=root)


def test_changed_tested_baseline_refuses_but_original_request_retry_survives(tmp_path):
    store = AdoptionStore(tmp_path / 'private')
    first = store.adopt(tmp_path, SELECTION, bundle=BUNDLE, runtime_profile=profile(),
        expected_revision=0, request_id='first', run_id='trial', candidate_id='candidate1',
        evidence_sha256='a' * 64, baseline_sha256=bundle_digest(EMPTY_BUNDLE))
    assert store.adopt(tmp_path, SELECTION, bundle=BUNDLE, runtime_profile=profile(),
        expected_revision=0, request_id='first', run_id='trial', candidate_id='candidate1',
        evidence_sha256='a' * 64, baseline_sha256=bundle_digest(EMPTY_BUNDLE)) == first
    with pytest.raises(MissionConflict, match='tested baseline'):
        store.adopt(tmp_path, SELECTION, bundle={**BUNDLE, 'prompt': 'different'}, runtime_profile=profile(),
            expected_revision=1, request_id='new', run_id='trial2', candidate_id='candidate1',
            evidence_sha256='b' * 64, baseline_sha256=bundle_digest(EMPTY_BUNDLE))
    assert store.status(tmp_path, SELECTION)['revision'] == 1


def test_new_runtime_can_replace_dormant_old_guidance_after_testing_empty_baseline(tmp_path):
    store = AdoptionStore(tmp_path / 'private')
    first = adopt(store, tmp_path)
    changed_profile = {**profile(), 'context_tokens': 999}
    assert load_guidance(tmp_path, SELECTION, changed_profile, root=store.root) is None
    candidate = {**BUNDLE, 'prompt': 'Guidance verified under new settings'}
    result = store.adopt(tmp_path, SELECTION, bundle=candidate, runtime_profile=changed_profile,
        expected_revision=first['revision'], request_id='runtime2', run_id='newtrial', candidate_id='candidate1',
        evidence_sha256='b' * 64, baseline_sha256=bundle_digest(EMPTY_BUNDLE))
    assert result['active']['bundle'] == candidate
    assert result['previous']['bundle'] == BUNDLE
    assert load_guidance(tmp_path, SELECTION, changed_profile, root=store.root)['bundle'] == candidate
