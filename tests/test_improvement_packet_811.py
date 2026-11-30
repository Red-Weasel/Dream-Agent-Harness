"""Real saved fixture run -> analyst-facing JSON; no account or inference."""
import json
import subprocess
import sys

import pytest

from dream.evaluations import EvaluationsService
from dream.improvement_packet import build_packet, load_run, MAX_BYTES
from test_action_evaluations import complete, payload, server, start


@pytest.mark.asyncio
async def test_fixture_run_to_single_family_packet(tmp_path, server):
    endpoint, _, settings = server
    settings['plain_auto'] = True
    service = EvaluationsService(tmp_path / 'private')
    try:
        run = await complete(service, tmp_path, await start(service, tmp_path, payload(endpoint)))
    finally:
        await service.close()
    run['events'][0]['message'] = 'private-canary'
    path = tmp_path / 'fixture-run.json'
    path.write_text(json.dumps(run))
    cmd = [sys.executable, '-m', 'dream.improvement_packet', str(path), '--family', 'answer']
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    pair, = json.loads(result.stdout)['pairs']
    assert pair['auto']['classification'] == 'failed'
    assert pair['auto']['checks']['answer_without_files'] and not pair['auto']['checks']['finish']
    assert pair['required']['classification'] == 'passed'
    assert 'action_finish' in pair['required']['route']['tools']
    for private in ('private-canary', 'synthetic-fixture', endpoint, 'clarification', 'sales.csv', '42'):
        assert private not in result.stdout
    failed = next(c for c in run['cases'] if c['id'] == pair['auto']['trace_ref'])
    failed['metrics']['protocol_failure'] = 'private-backend-exception'
    assert build_packet(run, 'answer')['pairs'][0]['auto']['classification'] == 'infrastructure_or_ungraded'
    failed['id'] = 'untrusted-id'
    with pytest.raises(ValueError):
        build_packet(run, 'answer')


def test_invalid_inputs(tmp_path):
    src = tmp_path / 'run.json'
    src.write_text('{"a":1,"a":2}')
    with pytest.raises(ValueError):
        load_run(src)
    link = tmp_path / 'link'
    link.symlink_to(src)
    with pytest.raises(OSError):
        load_run(link)
    with src.open('wb') as f:
        f.truncate(MAX_BYTES + 1)
    with pytest.raises(ValueError):
        load_run(src)
