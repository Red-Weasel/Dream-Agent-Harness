"""Explicit promotion gate: retained host evidence, not model claims, grants adoption."""
from __future__ import annotations

import hashlib
import json
import re

from .improvement_store import AdoptionStore, bundle_digest, normalize_selection, validate_bundle
from .missions import MissionConflict, MissionError


def _fields(value, allowed):
    if not isinstance(value, dict) or set(value) != set(allowed):
        raise MissionError('Unknown or missing guidance review fields.')


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise MissionError('Duplicate selection fields are not allowed.')
        result[key] = value
    return result


def _nonfinite(_):
    raise MissionError('Selection numbers must be finite.')


def _verify_evidence(service, run):
    """Owned worker cleanup precedes this read-only recheck of immutable trial outputs."""
    from .improvement_experiments import parse_composition, parse_proposal
    from .improvement_fixtures import fixtures, grade_fixture, read_artifact
    from .mission_execution import verify_completion_evidence
    experiment = run['experiment']
    proposed = None
    composed = None
    for case in run['cases']:
        if not case.get('evidence'):
            continue
        identity = case.get('id')
        if not isinstance(identity, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,59}', identity):
            raise MissionConflict('Experiment evidence has an invalid case identity.')
        root = service.root / run['id'] / identity
        certificate = case.get('_completion')
        expected_hash = case['evidence'].get('completion_sha256')
        if (not isinstance(certificate, dict)
                or hashlib.sha256(_canonical(certificate).encode()).hexdigest() != expected_hash
                or not verify_completion_evidence(root / 'state', case['evidence'].get('schedule_id'), certificate)):
            raise MissionConflict('Saved execution evidence is missing or changed. Run a fresh experiment.')
        if case.get('split'):
            fixture = next((item for item in fixtures(case['split']) if item['id'] == case.get('fixture_id')), None)
            if fixture is None:
                raise MissionConflict('Experiment fixture identity is invalid.')
            checks, artifact = grade_fixture(case['split'], case['fixture_id'], root / 'workspace', fixture['output'], identity)
            expected_status = 'passed' if all(check['passed'] for check in checks) else 'failed'
            if expected_status != case['status']:
                raise MissionConflict('Saved fixture outcome changed. Run a fresh experiment.')
        else:
            text, artifact = read_artifact(root / 'workspace', identity + '.json', identity, maximum=65536)
            if case['status'] == 'passed':
                if identity == 'propose':
                    proposed = parse_proposal(text, experiment['options']['candidates'], experiment['baseline'])
                elif identity == 'compose':
                    parents = [item for item in experiment['candidates'] if item['id'] != 'composed']
                    composed = parse_composition(text, parents)
        artifacts = case.get('artifacts', [])
        if (artifact is None or len(artifacts) != 1
                or artifact['sha256'] != artifacts[0].get('sha256')):
            raise MissionConflict('Saved artifact bytes changed. Run a fresh experiment.')
    recorded = [item for item in experiment['candidates'] if item['id'] != 'composed']
    if proposed != recorded:
        raise MissionConflict('Candidate guidance is not bound to its checked proposal.')
    recorded_composed = next((item for item in experiment['candidates'] if item['id'] == 'composed'), None)
    if recorded_composed != composed:
        raise MissionConflict('Composed guidance is not bound to its checked output.')


def _runtime_status(value, selection):
    """Distinguish the retained approved version from its current applicability."""
    active = value.get('active')
    if active is None:
        return {**value, 'runtime_compatible': True}
    from dataclasses import asdict
    from .core.profiles import resolve_profile
    from .core.providers import get_provider
    try:
        runtime = asdict(resolve_profile(get_provider(selection['provider']),
            selection['profile'], model=selection['model']))
    except (ValueError, TypeError):
        # Invalid current settings cannot turn a committed approval/rollback into
        # a transport failure or imply that dormant guidance is effective.
        return {**value, 'runtime_compatible': False}
    digest = hashlib.sha256(json.dumps(runtime, sort_keys=True, ensure_ascii=False,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    return {**value, 'runtime_compatible': active['runtime_sha256'] == digest}


async def dispatch(server, service, action, payload, *, workspace, session_id, guard):
    """Called only after the existing owner/origin/workspace HTTP admission checks."""
    store = getattr(server, '_improvement_store', None)
    if store is None:
        store = AdoptionStore()
        server._improvement_store = store
    service.adoption_store = store
    async with service.lock:
        guard()
        if service.closed:
            raise MissionConflict('Evaluation service is closed.')
        if action == 'adoption':
            _fields(payload, {'selection'})
            if not isinstance(payload['selection'], str) or len(payload['selection']) > 4096:
                raise MissionError('A bounded serialized selection is required.')
            selection = json.loads(payload['selection'], object_pairs_hook=_pairs, parse_constant=_nonfinite)
            selection = normalize_selection(selection)
            return {'adoption': _runtime_status(store.status(workspace, selection), selection)}
        if action == 'rollback':
            _fields(payload, {'selection', 'expected_revision', 'request_id'})
            selection = normalize_selection(payload['selection'])
            guard()
            value = store.rollback(workspace, selection,
                expected_revision=payload['expected_revision'], request_id=payload['request_id'])
            return {'adoption': _runtime_status(value, selection)}
        if action != 'adopt':
            raise MissionError('Unknown guidance review action.')
        _fields(payload, {'run_id', 'candidate_id', 'bundle_sha256', 'expected_revision', 'request_id'})
        run = service._get(payload['run_id'], workspace)
        # Finished evidence belongs to the workspace. A new authenticated owner
        # conversation may explicitly review it; live controls keep their origin fence.
        if (run['kind'] != 'improvement_experiment' or run['status'] != 'completed'
                or run['id'] in service.workers
                or (run['id'] in service.tasks and not service.tasks[run['id']].done())):
            raise MissionConflict('Only a finished improvement experiment can be reviewed for adoption.')
        from .evaluations import _hash, _source_version
        from .improvement_experiments import refresh_recommendation
        if run.get('source_changed') or run['suite_version'] != _source_version(run['kind']):
            raise MissionConflict('The experiment runtime changed. Run a fresh experiment before adoption.')
        refresh_recommendation(run)
        recommendation = run['experiment']['recommendation']
        candidate = next((item for item in run['experiment']['candidates']
                          if item['id'] == payload['candidate_id']), None)
        if (not recommendation['eligible'] or recommendation['candidate_id'] != payload['candidate_id']
                or candidate is None):
            raise MissionConflict('No verified recommendation supports adopting this candidate; retain the baseline.')
        bundle = validate_bundle(candidate['bundle'])
        digest = bundle_digest(bundle)
        if candidate['bundle_sha256'] != digest or payload['bundle_sha256'] != digest:
            raise MissionConflict('Reviewed guidance bytes changed. Refresh the experiment.')
        _verify_evidence(service, run)
        baseline = run['experiment']['baseline']
        if bundle_digest(baseline['bundle']) != baseline['bundle_sha256']:
            raise MissionConflict('The tested baseline identity changed.')
        guard()
        result = store.adopt(workspace, run['selection'], bundle=bundle,
            runtime_profile=run['runtime_profile'], expected_revision=payload['expected_revision'],
            request_id=payload['request_id'], run_id=run['id'], candidate_id=candidate['id'],
            evidence_sha256=_hash({'runtime': run['suite_version'], 'fixture': run['fixture_version'],
                'cases': run['cases'], 'candidate': digest}), baseline_sha256=baseline['bundle_sha256'])
        return {'adoption': _runtime_status(result, run['selection'])}
