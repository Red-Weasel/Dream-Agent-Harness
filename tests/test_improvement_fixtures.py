"""Host grading rejects plausible-looking but wrong or unsafe model output."""
import json
import os

import pytest

from dream.improvement_fixtures import fixture_version, fixtures, grade_fixture, read_artifact, strict_json


def answer(fixture):
    """Scripted fixture solution; never inference or execution of generated code."""
    if fixture['output'].endswith('.py'):
        return next(iter(fixture['files'].values())).replace(' > ', ' >= ')
    if fixture['output'] == 'totals.json':
        import csv
        import io
        from decimal import Decimal
        totals, rows, excluded = {}, 0, 0
        for row in csv.DictReader(io.StringIO(fixture['files']['sales.csv'])):
            rows += 1
            if not row['amount']:
                excluded += 1
                continue
            totals[row['region']] = totals.get(row['region'], Decimal(0)) + Decimal(row['amount'])
        return json.dumps({'totals': {key: f'{value:.2f}' for key, value in totals.items()},
                           'rows': rows, 'excluded': excluded})
    name, deadline, metrics = fixture['files']['brief.txt'].splitlines()
    cells = ''.join('<tr><td>' + item.strip().rsplit(' ', 1)[0] + '</td><td>'
                    + item.strip().rsplit(' ', 1)[1] + '</td></tr>' for item in metrics.split(': ', 1)[1].split(';'))
    return ('<html lang="en"><h1>' + name.split(': ', 1)[1] + '</h1><table>'
            '<tr><th>Metric</th><th>Value</th></tr>' + cells + '</table><p>' + deadline + '</p></html>')


@pytest.mark.parametrize('split', ['development', 'heldout'])
def test_exact_outputs_pass_and_wrong_outputs_fail(tmp_path, split):
    for fixture in fixtures(split):
        path = tmp_path / fixture['output']
        path.write_text(answer(fixture))
        checks, artifact = grade_fixture(split, fixture['id'], tmp_path, fixture['output'])
        assert all(check['passed'] for check in checks), checks
        assert artifact['bytes'] > 0 and len(artifact['sha256']) == 64
        path.write_text('Everything passed!')
        checks, _ = grade_fixture(split, fixture['id'], tmp_path, fixture['output'])
        assert not all(check['passed'] for check in checks)


def test_splits_are_different_and_public_tasks_have_no_answer_keys():
    dev, heldout = fixtures('development'), fixtures('heldout')
    assert len(dev) == len(heldout) == 3
    assert all(left['files'] != right['files'] for left, right in zip(dev, heldout))
    assert all(set(row) == {'id', 'title', 'goal', 'files', 'output'} for row in dev + heldout)
    assert '12.30' not in json.dumps(dev) and '1.85' not in json.dumps(heldout)
    dev[0]['files'].clear()
    assert fixtures('development')[0]['files']
    assert len(fixture_version()) == 64


@pytest.mark.parametrize('bad', ['{"a":1,"a":2}', '{"a":NaN}', '{"a":Infinity}', '{"a":-Infinity}'])
def test_strict_json_rejects_ambiguous_values(bad):
    with pytest.raises(ValueError):
        strict_json(bad)


@pytest.mark.parametrize('change', [
    lambda html: html.replace('12</td>', '312</td>'),
    lambda html: html.replace('<th>Metric</th>', '<td>Metric</td>'),
    lambda html: html + '<script>alert(1)</script>',
    lambda html: html + '<img srcset="https://external/image 2x">',
    lambda html: html + '<img src="https://external/image" src="#local">',
    lambda html: html + '<a href="#ok" ping="https://external">x</a>',
    lambda html: html + '<style>@import "https://external/style";</style>',
    lambda html: html + '<div style="background: u\\72l(https://external)"></div>',
    lambda html: html.replace('</table>', '<tr><td>Other</td><td>9</td></tr></table>'),
])
def test_html_deceptive_or_active_outputs_fail(tmp_path, change):
    fixture = fixtures('development')[2]
    (tmp_path / 'report.html').write_text(change(answer(fixture)))
    checks, _ = grade_fixture('development', 'artifact', tmp_path, 'report.html')
    assert not all(check['passed'] for check in checks)


def test_old_split_answer_cannot_pass_heldout(tmp_path):
    for left, right in zip(fixtures('development'), fixtures('heldout')):
        (tmp_path / right['output']).write_text(answer(left))
        checks, _ = grade_fixture('heldout', right['id'], tmp_path, right['output'])
        assert not all(check['passed'] for check in checks)


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'fifo', 'oversize'])
def test_unsafe_artifact_reads_refused(tmp_path, kind):
    original = tmp_path / 'source'
    original.write_text('private')
    output = tmp_path / 'output'
    if kind == 'symlink':
        output.symlink_to(original)
    elif kind == 'hardlink':
        os.link(original, output)
    elif kind == 'fifo':
        os.mkfifo(output)
    else:
        output.write_bytes(b'x' * 20)
    with pytest.raises((ValueError, OSError)):
        read_artifact(tmp_path, 'output', 'case', maximum=10)
