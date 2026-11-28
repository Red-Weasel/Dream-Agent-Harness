"""DREAM-691: a failed evaluation case keeps the engine's own reason, as one bounded line."""
import pytest

from dream import action_evaluation_worker as worker


def test_the_engines_failure_record_becomes_one_line():
    info = {'exception_type': 'ConnectError', 'stage': 'request', 'code': 'transport_error',
            'message': 'All connection attempts failed', 'read_timeout_known': True, 'read_timeout_s': 600.0}
    assert worker.failure_detail(info) == 'transport_error · request · ConnectError: All connection attempts failed'
    assert worker.failure_detail({**info, 'status': 503}) == (
        'transport_error · request · ConnectError · HTTP 503: All connection attempts failed')
    assert worker.failure_detail({'message': 'line one\nline   two'}) == 'line one line two'
    assert worker.failure_detail({'code': 'lease_refused'}) == 'lease_refused'
    long = worker.failure_detail({'code': 'c', 'message': 'x' * 2000})
    assert len(long) == 300 and '\n' not in long
    for nothing in (None, 'text', [], {}, {'message': ''}, {'status': True}):
        assert worker.failure_detail(nothing) is None


def test_the_worker_keeps_it_and_the_evidence_check_bounds_it():
    """Source contract for the two places a real child would otherwise be needed to reach."""
    from pathlib import Path
    import dream
    from dream import action_evaluations
    source = Path(worker.__file__).read_text()
    assert "'failure_detail': None" in source
    assert "failure_detail(event.data.get('failure'))" in source
    assert "'stage': 'worker', 'message': str(exc)" in source
    checks = Path(action_evaluations.__file__).read_text()
    assert "len(detail) > 300" in checks and "Malformed action failure detail." in checks
    page = (Path(dream.__file__).parent / 'gui' / 'static' / 'nested-evaluations.js').read_text()
    assert "['failure_detail','What the engine reported']" in page


def test_malformed_detail_is_refused_as_evidence():
    """The real evidence check, given evidence that passes every rule before this one."""
    from dream.action_evaluations import validate_result
    from dream.missions import MissionError
    selection, limits, case = {'provider': 'machx', 'model': 'fixture'}, {'max_requests_per_case': 8}, {'mode': 'auto'}

    def check(detail):
        counts = {key: 0 for key in ('requests', 'tool_calls', 'file_calls', 'ask_calls', 'finish_calls',
                                     'structured_calls', 'recovered_calls', 'plain_responses', 'forbidden_attempts',
                                     'tool_errors')}
        metrics = {**counts, 'input_tokens': None, 'output_tokens': None, 'requested_provider': 'machx',
                   'requested_model': 'fixture', 'requested_policy': 'auto', 'observed_policies': [],
                   'protocol_failure': 'request_failed',
                   'failure_detail': detail, 'elapsed_seconds': 0.1}
        validate_result({'metrics': metrics, 'answer': '', 'terminal_status': None}, case, selection, limits)

    for bad in (5, ['x'], 'x' * 301, 'two\nlines'):
        with pytest.raises(MissionError, match='Malformed action failure detail'):
            check(bad)
    for fine in (None, 'transport_error · request: refused', 'x' * 300):
        try:
            check(fine)
        except MissionError as later:          # a later rule about fields this test does not build: never this one
            assert 'failure detail' not in str(later)
