"""Read-only training telemetry is evidence from a selected file, not training."""
import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from dream.evaluation_training import TrainingLogMonitor


def log(tmp_path, records):
    path = tmp_path / 'metrics.jsonl'
    path.write_text(''.join(json.dumps(record) + '\n' for record in records))
    return path


def test_observed_metrics_append_once_and_complete_without_exposing_metadata(tmp_path):
    path = log(tmp_path, [{'step': 1, 'loss': 2.5, 'private': 'do not expose', 'reward': 0}])
    original = path.read_bytes()
    monitor = TrainingLogMonitor(tmp_path, 'metrics.jsonl')
    try:
        first = monitor.poll()
        assert first['status'] == 'monitoring'
        assert first['points'] == [{'step': 1, 'loss': 2.5, 'reward': 0}]
        assert 'private' not in json.dumps(first)
        assert first['source']['path'] == 'metrics.jsonl'
        assert first['source']['total_points'] == 1
        assert monitor.poll()['points'] == []
        with path.open('a') as stream:
            stream.write('{"step":2,"reward":0.75,"learning_rate":0.001}\n{"event":"completed"}\n')
        final = monitor.poll()
        assert final['status'] == 'completed'
        assert final['points'] == [{'step': 2, 'reward': 0.75, 'learning_rate': 0.001}]
        assert path.read_bytes().startswith(original)
    finally:
        monitor.close()


def test_partial_line_waits_without_losing_split_utf8_or_replaying_metrics(tmp_path):
    path = log(tmp_path, [])
    path.write_bytes(b'{"step":1,"loss":2,"ignored":"\xc3')
    monitor = TrainingLogMonitor(tmp_path, path.name)
    try:
        assert monitor.poll()['points'] == []
        with path.open('ab') as stream:
            stream.write(b'\xa9"}\n')
        assert monitor.poll()['points'] == [{'step': 1, 'loss': 2}]
        assert monitor.poll()['points'] == []
    finally:
        monitor.close()


@pytest.mark.parametrize('name', ['../outside.jsonl', '/tmp/outside.jsonl', '.dream/metrics.jsonl', 'a/../metrics.jsonl', 'metrics.txt'])
def test_source_path_must_be_explicit_relative_public_jsonl(tmp_path, name):
    with pytest.raises((OSError, ValueError)):
        TrainingLogMonitor(tmp_path, name)


@pytest.mark.parametrize('kind', ['symlink', 'parent_symlink', 'hardlink', 'fifo'])
def test_source_cannot_escape_or_block_on_special_files(tmp_path, kind):
    outside = tmp_path.parent / (tmp_path.name + '-outside')
    outside.mkdir()
    source = log(outside, [{'step': 1, 'loss': 2}])
    target = tmp_path / 'metrics.jsonl'
    name = target.name
    if kind == 'symlink':
        target.symlink_to(source)
    elif kind == 'parent_symlink':
        (tmp_path / 'linked').symlink_to(outside, target_is_directory=True)
        name = 'linked/metrics.jsonl'
    elif kind == 'hardlink':
        os.link(source, target)
    else:
        os.mkfifo(target)
    with pytest.raises((OSError, ValueError)):
        TrainingLogMonitor(tmp_path, name)


@pytest.mark.parametrize('change', ['truncate', 'replace', 'rewrite_prefix'])
def test_source_changes_are_explicit_failure_without_following_replacements(tmp_path, change):
    path = log(tmp_path, [{'step': 1, 'loss': 2}])
    monitor = TrainingLogMonitor(tmp_path, path.name)
    try:
        assert monitor.poll()['points']
        if change == 'truncate':
            path.write_text('')
        elif change == 'replace':
            path.rename(tmp_path / 'retained.jsonl')
            log(tmp_path, [{'step': 2, 'loss': 1}])
        else:
            path.write_text('{"step":9,"loss":9}\n' + '{"step":10,"loss":8}\n')
        result = monitor.poll()
        assert result['status'] == 'failed'
        assert result['points'] == []
        assert result['reason']
    finally:
        monitor.close()


@pytest.mark.parametrize('record', [
    '{"step":true,"loss":1}', '{"step":1,"loss":NaN}',
    '{"step":1,"loss":1e999}', '{"step":1,"loss":"private text"}',
    '{"step":1,"loss":2,"loss":3}', '{"step":1,"eval_success_rate":2}',
])
def test_invalid_numeric_telemetry_fails_without_echoing_source(tmp_path, record):
    path = tmp_path / 'metrics.jsonl'
    path.write_text(record + '\n')
    monitor = TrainingLogMonitor(tmp_path, path.name)
    try:
        result = monitor.poll()
        assert result['status'] == 'failed'
        assert 'private text' not in json.dumps(result)
    finally:
        monitor.close()


def test_each_poll_is_bounded_and_all_observed_steps_remain_available(tmp_path):
    path = log(tmp_path, [{'step': i, 'loss': 1 / (i + 1)} for i in range(600)])
    monitor = TrainingLogMonitor(tmp_path, path.name)
    try:
        points = []
        for _ in range(4):
            result = monitor.poll()
            assert len(result['points']) <= 256
            points.extend(result['points'])
        assert [point['step'] for point in points] == list(range(600))
    finally:
        monitor.close()


def test_failed_run_and_backwards_steps_are_reported_not_scored(tmp_path):
    path = log(tmp_path, [{'event': 'failed', 'message': 'private stack trace'}])
    monitor = TrainingLogMonitor(tmp_path, path.name)
    assert monitor.poll()['status'] == 'failed'
    monitor.close()
    log(tmp_path, [{'step': 3, 'reward': 0.5}, {'step': 2, 'reward': 1}])
    monitor = TrainingLogMonitor(tmp_path, path.name)
    try:
        result = monitor.poll()
        assert result['status'] == 'failed'
        assert result['points'] == [{'step': 3, 'reward': 0.5}]
    finally:
        monitor.close()


def test_concurrent_polls_do_not_duplicate_observed_metrics(tmp_path):
    path = log(tmp_path, [{'step': i, 'loss': 1} for i in range(600)])
    monitor = TrainingLogMonitor(tmp_path, path.name)
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: monitor.poll(), range(3)))
        points = [point['step'] for result in results for point in result['points']]
        assert sorted(points) == list(range(600))
        assert len(points) == len(set(points))
    finally:
        monitor.close()
