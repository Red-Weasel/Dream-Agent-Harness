"""Observed counters only; no inference calls or owner data."""
from dream.gui.analytics import summarize


def test_confirmed_errors_are_not_inferred_and_parents_not_double_counted():
    def row(identifier, **counts):
        return dict(id=identifier, kind=identifier.split(':')[0], usage=dict(state='observed', counts=counts))
    result = summarize({'extensions': [row('tool:memory_read', attempted=382, completed=10, failed=372),
        row('mcp:memory', attempted=382, completed=10, failed=372),
        row('tool:unfinished', attempted=7, completed=2, blocked=1, cancelled=1),
        dict(id='tool:no-history', kind='tool')]})
    rows = {r['id']:r for r in result['rows']}
    assert rows['tool:memory_read']['severity'] == 'critical'
    assert rows['tool:unfinished']['unconfirmed'] == 3
    assert rows['tool:unfinished']['counts']['failed'] == 0
    assert rows['tool:no-history']['history'] == 'not_observed'
    assert result['totals']['failed'] == 372
    assert result['totals']['attempted'] == 389
    assert len(result['never_observed']) == 1


def test_historical_missing_catalog_kept_and_malformed_counts_not_fabricated():
    result = summarize({'extensions': []}, {'tool:old': {'counts': {'attempted': True, 'failed': -2, 'completed': 4}}})
    row = result['rows'][0]
    assert row['counts']['attempted'] == row['counts']['failed'] == row['unconfirmed'] == 0
    assert row['history'] == 'observed'
    assert row['failure_rate'] == 0
    assert 'Historical failure reasons' in ' '.join(result['limitations'])


def test_catalog_is_bounded():
    result = summarize({'extensions':[{'id':f'tool:{i}', 'kind':'tool'} for i in range(1100)]})
    assert result['truncated'] and len(result['rows']) == 1000
    assert len(result['never_observed']) == 20


def test_removed_module_observations_do_not_double_count_execution_totals():
    result=summarize({'extensions':[]},{
        'tool:custom/sample':{'counts':{'attempted':10,'completed':10}},
        'tool:plugin/example/module':{'counts':{'attempted':10,'completed':10}},
        'tool:sample_action':{'counts':{'attempted':10,'completed':10}}})
    assert result['totals']['attempted']==result['totals']['completed']==10
    assert len(result['rows'])==3
