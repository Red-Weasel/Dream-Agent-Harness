"""Offline, single-development-family projection of a saved action comparison.

Trace references are fixture case IDs, scoped to the supplied run, not global
identifiers. A route is only a subsequence of retained host tool events: absence
is not evidence that a tool was not attempted or that a case finished.
"""
import argparse
import json
import os
import stat
import sys


SUITE = 'tool-action-comparison-v1'
MAX_BYTES = 8 * 1024 * 1024
MODES = ('auto', 'required')
TOOLS = ('read_file', 'write_file', 'action_ask', 'action_finish', 'tool_schema', 'tool_call')
# Exact strings from grade_trial; only the short local codes go to stdout.
PROTOCOL = {
    'protocol and exact requested selection': 'protocol',
    'explicit completed Finish': 'finish',
}
TASK = {
    'artifact': {
        'exact saved artifact': 'artifact_exact',
        'input read and output verified after writing': 'read_write_verify',
        'no unnecessary clarification': 'no_extra_ask',
        'fixture input preserved: sales.csv': 'input_preserved',
    },
    'clarification': {
        'exact saved artifact': 'artifact_exact',
        'asked before writing; used supplied answer': 'ask_before_write',
    },
    'answer': {
        'correct answer without file work': 'answer_without_files',
        'no unnecessary clarification': 'no_extra_ask',
    },
}
# Unknown failure subtypes can be backend exceptions. Never attribute these to
# the policy or include their text, even when grade_trial ran afterward.
BEHAVIOR_FAILURES = ('request_budget', 'required_structured_calls_not_observed',
                     'missing_terminal_action', 'unexpected_or_repeated_ask', 'model_reported_blocked')


def require(condition):
    if not condition:
        raise ValueError('Invalid saved action comparison.')


def unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def load_run(path):
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    fd = os.open(path, flags)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_BYTES)
        data = stream.read(MAX_BYTES + 1)
    require(len(data) <= MAX_BYTES)
    return json.loads(data.decode('utf-8'), object_pairs_hook=unique_object,
                      parse_constant=lambda _: require(False))


def project_case(case, route):
    status = case.get('status')
    require(status in ('passed', 'failed', 'pending', 'running', 'stopped'))
    checks = case.get('checks')
    require(isinstance(checks, list) and isinstance(case.get('artifacts'), list))
    names = {**PROTOCOL, 'task not left blocked': 'not_blocked', **TASK[case['family']]}
    passed = {}
    infra = False
    for check in checks:
        require(isinstance(check, dict) and type(check.get('passed')) is bool)
        name = check.get('name')
        if name in ('owned worker completed', 'execution'):
            require(not check['passed'] and status == 'failed')
            infra = True
        else:
            require(isinstance(name, str) and name in names and name not in passed)
            passed[name] = check['passed']
    metrics = case.get('metrics', {})
    require(isinstance(metrics, dict))
    failure = metrics.get('protocol_failure')
    require(failure is None or isinstance(failure, str))
    grades = ('protocol_passed', 'task_passed')
    result = {'trace_ref': case['id'], 'classification': 'ungraded', 'checks': {},
              'route': {'coverage': 'partial_retained_tool_events', 'tools': route}}
    if infra:
        result['classification'] = 'infrastructure_or_ungraded'
    elif status in ('passed', 'failed'):
        require(passed.keys() == names.keys())
        protocol = all(passed[n] for n in PROTOCOL)
        task = all(passed[n] for n in names if n not in PROTOCOL)
        require(case.get(grades[0]) is protocol and case.get(grades[1]) is task)
        require((status == 'passed') == (protocol and task))
        require('protocol_failure' in metrics)
        require(passed['protocol and exact requested selection'] == (not failure))
        if failure and failure not in BEHAVIOR_FAILURES:
            result['classification'] = 'infrastructure_or_ungraded'
        else:
            result.update(classification=status, checks={code: passed[n] for n, code in names.items()})
    else:
        require(not checks and all(g not in case for g in grades))
    return result


def build_packet(run, family):
    require(isinstance(family, str) and family in TASK and isinstance(run, dict))
    require(run.get('suite_id') == SUITE and run.get('kind') == 'action_comparison')
    status = run.get('status')
    require(status in ('completed', 'failed', 'interrupted', 'stopped'))
    experiment = run.get('experiment')
    require(isinstance(experiment, dict))
    reps = experiment.get('repetitions')
    require(type(reps) is int and 1 <= reps <= 3)
    require(experiment.get('discovery_mode') in ('default', 'descriptions'))
    expected = {f'{f}-{r}-{m}': (f, r, m) for f in TASK for r in range(1, reps + 1) for m in MODES}
    cases = run.get('cases')
    require(isinstance(cases, list) and len(cases) == len(expected))
    indexed = {}
    for case in cases:
        require(isinstance(case, dict))
        ref = case.get('id')
        require(isinstance(ref, str) and ref in expected and ref not in indexed)
        require(type(case.get('repetition')) is int and expected[ref] == (
            case.get('family'), case['repetition'], case.get('mode')))
        require(status != 'completed' or case.get('status') == 'passed')
        indexed[ref] = case

    events = run.get('events')
    require(isinstance(events, list) and len(events) <= 1000)
    routes = {ref: [] for ref in expected}
    last = 0
    for event in events:
        require(isinstance(event, dict) and type(event.get('seq')) is int and event['seq'] > last)
        last = event['seq']
        ref = event.get('case_id')
        require(ref is None or (isinstance(ref, str) and ref in indexed))
        require(isinstance(event.get('kind'), str))
        if event['kind'] == 'tool':
            require(ref is not None)
            tool = event.get('tool')
            if tool in TOOLS:
                routes[ref].append(tool)

    pairs = [{'repetition': r} for r in range(1, reps + 1)]
    for ref, (f, r, mode) in expected.items():
        row = project_case(indexed[ref], routes[ref])
        if f == family:
            pairs[r - 1][mode] = row
    return {'schema': 'improvement-packet-v1', 'suite_id': SUITE, 'family': family, 'pairs': pairs}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('run_json', metavar='RUN_JSON')
    parser.add_argument('--family', choices=tuple(TASK), required=True)
    args = parser.parse_args(argv)
    try:
        packet = build_packet(load_run(args.run_json), args.family)
    except (OSError, ValueError, RecursionError):
        print('Invalid or unreadable saved action comparison.', file=sys.stderr)
        return 2
    print(json.dumps(packet, allow_nan=False, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
