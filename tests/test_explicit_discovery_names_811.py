from types import SimpleNamespace

from dream.core.backends.openai_compat import OpenAICompatBackend


QUERY = 'run_bash read_file update_plan recall skill_find sandman_advise'


def lookup(query, within=None):
    names = ['skill_open', 'skill_file', 'github_read_file', 'run_script'] + QUERY.split()
    catalog = [{'function': {'name': n, 'description': 'example', 'parameters': {}}} for n in names]
    backend = SimpleNamespace(_discovery_catalog=lambda: catalog,
                              _semantic_tool_matches=lambda allowed, _: allowed)
    text, error = OpenAICompatBackend._discovery_lookup(backend, '', query, within=within)
    assert not error
    return [line.split(' — ')[0].split('(')[0] for line in text.splitlines()[1:] if ' — ' in line]


def test_explicit_query_from_real_session_precedes_related_names():
    result = lookup(QUERY)
    assert result[:6] == QUERY.split()
    assert len(result) <= 8


def test_candidates_respect_current_scope_and_do_not_replace_normal_search():
    assert lookup(QUERY, {'read_file', 'run_bash'}) == ['run_bash', 'read_file']
    assert lookup('explain a task')[0] == 'skill_open'
