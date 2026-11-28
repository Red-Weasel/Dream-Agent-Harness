#!/usr/bin/env python3
"""CPU-only synthetic RPC comparison; no models, credentials or network.

Run with the project's Python environment. The real contained JavaScript worker
is required; an unavailable worker is reported as a failed qualification, never
replaced with an uncontained process. Timings include worker startup. Output
character counts are serialized JSON characters, not tokens or billing claims.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dream.core.execution import ExecutionScope
from dream.core.tool_program import ProgramExecutor
from dream.core.tool_program_runner import run_program


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


async def trial(workspace, count, latency, intermediate_chars, method):
    active = peak = 0
    direct_results = []

    async def lookup(name, arguments):
        nonlocal active, peak
        if name != 'fixture_lookup' or set(arguments) != {'index'}:
            raise ValueError('Only the fixed synthetic lookup is available')
        index = arguments['index']
        if type(index) is not int or not 0 <= index < count:
            raise ValueError('Invalid synthetic lookup index')
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(latency)
            return {'content': [{'type': 'text', 'text': encoded({
                'index': index, 'value': index * 7,
                'intermediate': 'x' * intermediate_chars})}]}
        finally:
            active -= 1

    started = time.perf_counter()
    if method == 'direct_serial':
        values = []
        for index in range(count):
            result = await lookup('fixture_lookup', {'index': index})
            direct_results.append(result)
            values.append(json.loads(result['content'][0]['text'])['value'])
        outcome = {'count': count, 'sum': sum(values)}
        # Ordinary direct tool results reach the conversation individually.
        output = {'tool_results': direct_results, 'summary': outcome}
        status = 'completed'
        receipt_count = count
    else:
        code = (f'const rows = await Promise.all(Array.from({{length:{count}}}, '
                '(_, index) => tools.call("fixture_lookup", {index})));\n'
                'text({count: rows.length, sum: rows.reduce((sum, row) => '
                'sum + JSON.parse(row.content[0].text).value, 0)});')
        executor = ProgramExecutor(session_id='synthetic-benchmark', workspace=workspace,
            dispatch=lookup, classify=lambda name: name == 'fixture_lookup',
            runner=run_program, scope=ExecutionScope(workspace, network=False))
        output = await executor.execute({'code': code, 'tools': ['fixture_lookup'],
                                         'max_calls': count, 'concurrency': 4})
        status = output['status']
        outcome = output['output'][0] if status == 'completed' else None
        receipt_count = len(output['calls'])
    elapsed = time.perf_counter() - started
    if active:
        raise AssertionError('Synthetic RPCs did not settle')
    expected = {'count': count, 'sum': 7 * count * (count - 1) // 2}
    valid = status == 'completed' and outcome == expected and receipt_count == count
    report = {'method': method, 'elapsed_seconds': elapsed, 'peak_inflight': peak,
              'serialized_output_chars': len(encoded(output)), 'status': status,
              'receipt_count': receipt_count, 'outcome': outcome, 'equivalent': valid,
              'outcome_sha256': hashlib.sha256(encoded(outcome).encode()).hexdigest()}
    if not valid:
        report['error'] = output.get('error', 'Outcome or receipt mismatch')
    if method == 'program_concurrent':
        report['call_receipts'] = output['calls']
    if method == 'program_concurrent' and valid:
        assert 'x' * min(intermediate_chars, 100) not in encoded(output)
    return report


async def benchmark(args):
    root = Path(__file__).resolve().parents[1]
    paths = ['scripts/benchmark_tool_program.py', 'dream/core/tool_program.py',
             'dream/core/tool_program_runner.py', 'dream/core/execution.py']

    def source_hashes():
        return {path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in paths}

    before = source_hashes()
    reports = []
    with tempfile.TemporaryDirectory(prefix='dream-program-benchmark-') as directory:
        workspace = Path(directory)
        for count in (1, args.bulk_calls):
            for latency in (0.05, 0.1):
                for method in ('direct_serial', 'program_concurrent'):
                    samples = [await trial(workspace, count, latency, args.intermediate_chars, method)
                               for _ in range(args.trials)]
                    reports.append({'calls': count, 'fake_rpc_latency_seconds': latency,
                        'method': method, 'samples': samples,
                        'median_elapsed_seconds': statistics.median(
                            row['elapsed_seconds'] for row in samples)})
    after = source_hashes()
    return {'benchmark': 'synthetic-contained-program-v1', 'trials': args.trials,
            'python_version': sys.version.split()[0],
            'intermediate_chars_per_call': args.intermediate_chars,
            'measurement': 'Serialized JSON characters; includes compact program receipts. '
                           'Synthetic latency only; no model, token, billing or production speed claims.',
            'source_sha256': before, 'source_unchanged': before == after,
            'all_equivalent': before == after and all(
                row['equivalent'] for case in reports for row in case['samples']),
            'cases': reports}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trials', type=int, choices=range(1, 6), default=3)
    parser.add_argument('--bulk-calls', type=int, choices=range(2, 65), default=12)
    parser.add_argument('--intermediate-chars', type=int, default=10000)
    parser.add_argument('--output', type=Path, help='Optional new JSON file beneath /tmp')
    args = parser.parse_args()
    if not 100 <= args.intermediate_chars <= 100000:
        parser.error('--intermediate-chars must be between 100 and 100000')
    if args.output and not args.output.resolve().is_relative_to(Path('/tmp').resolve()):
        parser.error('--output must be beneath /tmp')
    report = asyncio.run(benchmark(args))
    rendered = json.dumps(report, indent=2) + '\n'
    if args.output:
        with args.output.open('x', encoding='utf-8') as stream:
            stream.write(rendered)
    else:
        print(rendered, end='')
    return 0 if report['all_equivalent'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
