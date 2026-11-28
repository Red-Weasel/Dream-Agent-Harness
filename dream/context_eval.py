"""Explicit three-mode local comparison. Without --run-live this only prints a plan.

Run with ``python -m dream.context_eval --help``. Private results stay local.
Literal fact checks are evidence for those assertions, not a hallucination judge.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlsplit

MODES = ('compact', 'handoff', 'self-edit')


def summarize(rows, *, finished, response, fact_checks=None, artifacts_ok=None):
    requests = [row for row in rows if row.get('event') == 'context_request']
    timings = [row.get('prefill_ms') for row in requests]
    rereads = [row.get('reread_tokens') for row in requests]
    checks = fact_checks or {}
    return {'model_finished': bool(finished), 'artifacts_ok': artifacts_ok,
            'facts_lost': [fact for fact in checks.get('required', []) if fact not in response] if checks.get('required') else None,
            'facts_invented': [fact for fact in checks.get('forbidden', []) if fact in response] if checks.get('forbidden') else None,
            'fact_assessment': 'Configured literal checks only; untested claims require owner review.',
            'edits': sum(row.get('event') == 'context_edit' for row in rows),
            'backstops': sum(row.get('event') == 'context_edit_backstop' for row in rows),
            'peak_context_tokens': max((row.get('prompt_tokens') or 0 for row in requests), default=None),
            'reread_tokens': sum(rereads) if rereads and all(isinstance(n, int) for n in rereads) else None,
            'prefill_seconds': sum(timings) / 1000 if timings and all(isinstance(n, (int, float)) for n in timings) else None,
            'timing_note': 'Reported server prefill; not client latency or an isolated causal cache penalty.',
            'requests': len(requests), 'requests_with_unknown_timing': sum(n is None for n in timings)}


async def _case(args):
    # Imported only after the child has its own DREAM_ROOT and disabled auxiliaries.
    from dataclasses import replace
    from .core.engine import Engine

    home = Path(os.environ['DREAM_ROOT'])
    workspace = home.parent / 'workspace'
    task = args.task_file.read_text()
    facts = json.loads(args.facts.read_text()) if args.facts else {}
    engine = Engine(provider='machx', model=args.model, workspace=workspace)
    engine.profile = replace(engine.profile, auto_filer=False, vision_helper=None,
                             max_run_seconds=args.max_seconds, max_wall_seconds=args.max_seconds,
                             max_run_tokens=args.max_tokens, max_run_tools=400)
    response, finished, error = '', False, None
    try:
        await engine.start()
        backend = engine.backend
        if not hasattr(backend, 'apply_context_policy'):
            raise ValueError('The local backend does not expose context policy')
        backend.apply_context_policy({'context_overflow': 'handoff' if args.case == 'handoff' else 'compact',
                                      'context_trigger': 90, 'context_self_edit': args.case == 'self-edit'})
        backend._context_eval_meter = True
        engine.begin_run_budget()
        async with asyncio.timeout(args.max_seconds):
            async for event in engine.ask(task):
                if event.kind == 'assistant_done' and isinstance(event.data, str): response = event.data
                if event.kind == 'result': finished = not event.data.get('is_error', False)
    except Exception as exc:
        error = type(exc).__name__
    finally:
        engine.end_run_budget()
        await engine.stop(consolidate=False)
    path = home / 'var' / 'logs' / 'runtime' / f'{engine.session_id}.jsonl'
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    evidence = response
    artifacts = {}
    for relative in facts.get('artifacts', []):
        candidate = workspace / relative
        if candidate.is_symlink() or not candidate.resolve().is_relative_to(workspace.resolve()):
            raise ValueError('Evaluation artifacts must stay in the trial workspace')
        artifacts[relative] = candidate.is_file()
        if artifacts[relative]: evidence += '\n' + candidate.read_text(errors='replace')[:1_000_000]
    result = {'mode': args.case, 'model': args.model, 'task_sha256': hashlib.sha256(task.encode()).hexdigest(),
              'error': error, 'session_id': engine.session_id,
              **summarize(rows, finished=finished, response=evidence, fact_checks=facts, artifacts_ok=artifacts or None)}
    (home.parent / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    (home.parent / 'response.txt').write_text(response)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task-file', type=Path, required=True)
    parser.add_argument('--seed', type=Path, help='A clean fixture workspace copied separately for each mode')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', required=True, help='Exact already-served local model ID; no model is loaded')
    parser.add_argument('--facts', type=Path, help='JSON with required/forbidden literals and artifact relative paths')
    parser.add_argument('--max-seconds', type=int, default=1800)
    parser.add_argument('--max-tokens', type=int, default=2_000_000)
    parser.add_argument('--run-live', action='store_true', help='Explicitly run inference and normal Dream tools in trial copies')
    parser.add_argument('--case', choices=MODES, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.max_seconds < 1 or args.max_tokens < 1: parser.error('Budgets must be positive')
    if args.case:
        if not args.run_live: parser.error('A trial case requires --run-live')
        endpoint = urlsplit(os.environ.get('DREAM_MACHX_URL', 'http://localhost:11435/v1'))
        if endpoint.hostname not in {'localhost', '127.0.0.1', '::1'}:
            parser.error('This comparison is local-only; DREAM_MACHX_URL must use loopback')
        expected = args.output.resolve() / args.case / 'home'
        if Path(os.environ.get('DREAM_ROOT', '')).resolve() != expected:
            parser.error('A trial case requires its isolated DREAM_ROOT')
        manifest = args.output.resolve() / 'plan.json'
        if not manifest.is_file() or manifest.is_symlink(): parser.error('A trial case requires its comparison plan')
        plan = json.loads(manifest.read_text())
        if (plan.get('run_live') is not True or plan.get('model') != args.model
                or plan.get('task_sha256') != hashlib.sha256(args.task_file.read_bytes()).hexdigest()):
            parser.error('The trial does not match its comparison plan')
        asyncio.run(_case(args)); return
    task = args.task_file.resolve(strict=True)
    seed = args.seed.resolve(strict=True) if args.seed else None
    output = args.output.resolve()
    if seed and (output.is_relative_to(seed) or seed.is_relative_to(output)):
        parser.error('Trial output and seed must be separate directory trees')
    plan = {'modes': MODES, 'model': args.model, 'task_sha256': hashlib.sha256(task.read_bytes()).hexdigest(),
            'trigger_percent': 90, 'run_live': args.run_live, 'output': str(output),
            'warning': 'Live mode executes normal Dream tools, including host shell. Trial folders are not a sandbox.'}
    print(json.dumps(plan, indent=2))
    if not args.run_live: return
    endpoint = urlsplit(os.environ.get('DREAM_MACHX_URL', 'http://localhost:11435/v1'))
    if endpoint.hostname not in {'localhost', '127.0.0.1', '::1'}:
        parser.error('This comparison is local-only; DREAM_MACHX_URL must use loopback')
    if output.exists(): parser.error('Use a new output directory to preserve previous trial results')
    output.mkdir(parents=True, mode=0o700)
    (output / 'plan.json').write_text(json.dumps(plan, indent=2) + '\n')
    results = []
    for mode in MODES:
        trial = output / mode; trial.mkdir()
        workspace = trial / 'workspace'
        if seed:
            # Do not import private runtime/configuration or recursively follow links.
            excluded = {'.git', '.dream', '.venv', 'node_modules', 'data', 'memory', 'var', '__pycache__'}
            for source in seed.rglob('*'):
                if not any(part in excluded for part in source.relative_to(seed).parts) and source.is_symlink():
                    parser.error('The seed must not contain symlinks')
            shutil.copytree(seed, workspace, ignore=shutil.ignore_patterns(*excluded))
        else: workspace.mkdir()
        env = {**os.environ, 'DREAM_ROOT': str(trial / 'home'), 'DREAM_SEMANTIC_MEMORY': '0', 'DREAM_RERANK': '0',
               'DREAM_AUTO_FILE': '0', 'DREAM_AUTO_VERIFY': '0', 'DREAM_MCP_CONFIG': str(trial / 'no-mcp.json'),
               'DREAM_PLUGINS_DIR': str(trial / 'no-plugins')}
        # A parent setting/environment must not select a different trigger or shared DB.
        for key in ('DREAM_DB', 'DREAM_LIBRARY_DB', 'DREAM_PROFILE', 'DREAM_COMPACT_AT'): env.pop(key, None)
        command = [sys.executable, '-m', 'dream.context_eval', '--run-live', '--case', mode, '--task-file', str(task),
                   '--output', str(output), '--model', args.model, '--max-seconds', str(args.max_seconds),
                   '--max-tokens', str(args.max_tokens)]
        if args.facts: command += ['--facts', str(args.facts.resolve(strict=True))]
        with (trial / 'process.log').open('w') as log:
            try: subprocess.run(command, env=env, stdout=log, stderr=log, timeout=args.max_seconds + 120, check=True)
            except (subprocess.SubprocessError, OSError) as exc:
                results.append({'mode': mode, 'error': type(exc).__name__, 'model_finished': False}); continue
        results.append(json.loads((trial / 'result.json').read_text()))
    (output / 'comparison.json').write_text(json.dumps({'plan': plan, 'results': results}, indent=2) + '\n')


if __name__ == '__main__':
    main()
