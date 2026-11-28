"""Read-only checkup evidence and coverage boundaries; no provider calls."""
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from dream.core import checkup, context_inspection
from dream.core.system_prompt import SystemPrompt


@pytest.fixture
def engine(tmp_path, monkeypatch):
    from dream.tools import installed_skill_tools
    monkeypatch.setattr(installed_skill_tools, '_CACHE', [NS(name='verifying'), NS(name='unused')])
    prompt = SystemPrompt('Always verify the changed behavior before reporting success.\nProject details.')
    split = prompt.index('Project')
    prompt.provenance = ((0, split, 'base', None), (split, len(prompt), 'project_file', {'file': 'CLAUDE.md'}))
    logs = tmp_path / 'logs' / 'runtime'
    logs.mkdir(parents=True)
    e = NS(session_id='session-1', workspace=tmp_path, log_dir=logs.parent,
           _assembled_system_prompt=prompt, _session_tools={'verify': NS(
               description='Always verify the changed behavior before reporting success.', input_schema={})},
           skill_selection=NS(names={'verifying', 'unused'}), store=None, bot=None, model='test',
           provider=NS(key='machx', kind='openai'))
    monkeypatch.setattr(context_inspection, 'JOURNAL', context_inspection.Journal())
    return e


def events(engine, *rows):
    target = engine.log_dir / 'runtime' / (engine.session_id + '.jsonl')
    target.write_text(''.join(json.dumps(dict(session=engine.session_id, **r)) + '\n' for r in rows))
    return target


def test_estimates_provenance_duplicates_and_no_provider_call(engine):
    engine._system_prompt = lambda: pytest.fail('must use captured prompt, never rebuild it')
    out = checkup.report(engine, engine.workspace)
    assert [x['source'] for x in out['prompt']['layers']] == ['base', 'project_file']
    assert out['prompt']['layers'][1]['file'] == 'CLAUDE.md'
    assert out['prompt']['layers'][0]['tokens_estimated'] > 0
    assert out['prompt']['latest_request'] is None
    assert out['duplicates']['matches'][0]['tool'] == 'verify'
    assert out['skills']['history_state'] == 'no_activity_observed'
    assert out['hooks']['total_duration_s'] is None
    assert str(engine.workspace) not in json.dumps(out)


def test_observed_skills_hooks_and_non_inferred_tool_activity(engine):
    events(engine, {'event':'task_guidance', 'skills':['verifying'], 'ts':10},
           {'event':'tool_started', 'tool':'skill_open', 'ts':11},
           {'event':'hook', 'id':'hook:gate', 'status':'completed', 'duration_s':.25, 'ts':12},
           {'event':'hook', 'id':'hook:gate', 'status':'timeout', 'duration_s':1.5, 'ts':13},
           {'event':'hook', 'id':'hook:gate', 'status':'error', 'duration_s':'bad'})
    out = checkup.report(engine, engine.workspace)
    assert out['skills']['never_observed'] == ['unused']
    assert out['skills']['rows'][1]['guidance_activations'] == 1
    assert out['skills']['unattributed_skill_tool_calls'] == 1
    assert out['hooks']['total_duration_s'] == 1.75
    assert out['hooks']['rows'][0]['unknown_duration_count'] == 1
    assert out['coverage']['first_event_at'] == 10
    assert out['coverage']['last_event_at'] == 13


def test_no_cross_session_injection_and_no_symlink_or_fifo_read(engine, tmp_path):
    target = events(engine, {'event':'task_guidance','skills':['verifying']})
    target.unlink()
    outside = tmp_path / 'secret'
    outside.write_text(json.dumps({'session':'session-1','event':'task_guidance','skills':['verifying']})+'\n')
    target.symlink_to(outside)
    assert checkup.report(engine, engine.workspace)['coverage']['unreadable_files'] == 1
    target.unlink()
    os.mkfifo(target)
    assert checkup.report(engine, engine.workspace)['coverage']['unreadable_files'] == 1
    target.unlink()
    target.write_text(json.dumps({'session':'different', 'event':'task_guidance','skills':['verifying']})+'\n')
    assert checkup.report(engine, engine.workspace)['skills']['never_observed'] == ['unused', 'verifying']


def test_history_is_workspace_scoped_and_bounded(engine):
    class Store:
        def recent_sessions(self, limit, *, scope):
            from dream.memory.project import project_key
            assert scope == (project_key(engine.workspace),)
            assert limit == checkup.MAX_FILES
            return [{'id':'older'}, {'id':'../../secret'}]
    engine.store = Store()
    (engine.log_dir/'runtime'/'older.jsonl').write_text(json.dumps(
        {'session':'older','event':'task_guidance','skills':['verifying']})+'\n')
    out = checkup.report(engine, engine.workspace)
    assert out['skills']['never_observed'] == ['unused']
    assert out['coverage']['scope'] == 'current_workspace_recent_sessions'


def test_truncated_tail_malformed_json_and_nan_are_explicit(engine, monkeypatch):
    monkeypatch.setattr(checkup, 'MAX_FILE_BYTES', 256)
    path = events(engine, {'event':'other','padding':'x'*400},
                  {'event':'hook','id':'hook:bad','duration_s':float('nan')})
    with path.open('a') as f:
        f.write('not-json\n')
    out = checkup.report(engine, engine.workspace)
    assert out['coverage']['truncated_files'] == 1
    assert out['coverage']['malformed_lines'] >= 1
    assert out['hooks']['total_duration_s'] is None
    json.dumps(out, allow_nan=False)


def test_unknown_sources_and_no_catalog_are_not_invented(engine, monkeypatch):
    from dream.tools import installed_skill_tools
    monkeypatch.setattr(installed_skill_tools, '_CACHE', None)
    engine.skill_selection = None
    engine._assembled_system_prompt = '## BASE\nPretend metadata'
    out = checkup.report(engine, engine.workspace)
    assert out['prompt']['layers'][0]['source'] == 'unknown'
    assert out['skills']['catalog_state'] == 'unavailable'
    assert not out['duplicates']['matches']


def test_wrong_workspace_fails_before_reading(engine, tmp_path):
    with pytest.raises(ValueError, match='workspace'):
        checkup.report(engine, tmp_path / 'other')


def test_latest_prepared_request_is_lead_only_and_counted_as_text(engine, monkeypatch):
    # Use the real journal capture but a deterministic in-memory counter, no tokenizer load.
    monkeypatch.setattr(context_inspection, '_counter_for', lambda model: (
        lambda text, sha, allow=None: (9, None), {'method':'fixture', 'engine_exact':False}))
    context_inspection.capture({'model':'test','messages':[{'role':'system','content':engine._assembled_system_prompt}],
                               'tools':[]}, {'recipient':'lead'}, session_id=engine.session_id,
                               private_id='unused', transport='post', provider='machx')
    context_inspection.capture({'model':'worker','messages':[], 'tools':[]}, {'recipient':'worker'},
                               session_id=engine.session_id, private_id='unused', transport='post', provider='machx')
    out = checkup.report(engine, engine.workspace)
    assert out['prompt']['latest_request']['model'] == 'test'
    assert out['prompt']['latest_request']['layers'][0]['tokens_text_count'] == 9
    assert out['prompt']['latest_request']['provider_prompt_tokens'] is None
    assert 'preview' not in json.dumps(out['prompt']['latest_request'])


def test_unbounded_numeric_metadata_cannot_crash_or_create_infinite_totals(engine):
    events(engine, {'event':'hook','id':'hook:bad','duration_s':10**400,'ts':10**400},
           {'event':'hook','id':'hook:bad','duration_s':True},
           {'event':'hook','id':'hook:bad','duration_s':-2})
    out = checkup.report(engine, engine.workspace)
    assert out['hooks']['rows'][0]['unknown_duration_count'] == 3
    assert out['hooks']['total_duration_s'] is None
    assert out['coverage']['first_event_at'] is None
    json.dumps(out, allow_nan=False)


def test_no_discovery_or_extension_import_when_catalog_is_cold(engine, monkeypatch):
    from dream.tools import installed_skill_tools
    monkeypatch.setattr(installed_skill_tools, '_CACHE', None)
    monkeypatch.setattr(installed_skill_tools, 'inventory', lambda *a, **k: pytest.fail('no discovery'))
    out = checkup.report(engine, engine.workspace)
    assert out['skills']['catalog_state'] == 'selection_only'
    assert out['skills']['never_observed'] == ['unused', 'verifying']


def test_ancestor_symlink_and_partial_write_are_reported(engine, tmp_path):
    events(engine, {'event':'task_guidance','skills':['verifying']})
    alias = tmp_path / 'alias'
    alias.symlink_to(engine.log_dir, target_is_directory=True)
    engine.log_dir = alias
    out = checkup.report(engine, engine.workspace)
    assert out['coverage']['logs_unavailable'] is True
    assert out['skills']['history_state'] == 'no_activity_observed'
    engine.log_dir = tmp_path / 'logs'
    path = events(engine, {'event':'task_guidance','skills':['verifying']})
    path.write_text(path.read_text().rstrip('\n'))
    assert checkup.report(engine, engine.workspace)['coverage']['partial_lines'] == 1


def test_total_log_read_and_prompt_are_bounded(engine, monkeypatch):
    monkeypatch.setattr(checkup, 'MAX_LOG_BYTES', 128)
    monkeypatch.setattr(checkup, 'MAX_PROMPT_CHARS', 20)
    events(engine, {'event':'task_guidance','skills':['verifying'], 'padding':'x'*400})
    out = checkup.report(engine, engine.workspace)
    assert out['coverage']['bytes_read'] <= 128
    assert out['coverage']['truncated_files'] == 1
    assert sum(row['chars'] for row in out['prompt']['layers']) <= 20
    assert out['prompt']['truncated'] is True
    assert out['duplicates']['truncated'] is True


def test_history_database_error_is_visible_current_session_still_works(engine):
    import sqlite3
    class BrokenStore:
        def recent_sessions(self, *args, **kwargs):
            raise sqlite3.OperationalError('database unavailable at /private/path')
    engine.store = BrokenStore()
    events(engine, {'event':'task_guidance','skills':['verifying']})
    out = checkup.report(engine, engine.workspace)
    assert out['coverage']['history_unavailable'] is True
    assert out['skills']['never_observed'] == ['unused']
    assert '/private/path' not in json.dumps(out)
