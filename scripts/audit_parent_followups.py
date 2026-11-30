"""Index parent actions after matching worker receipts. Never execute trace contents."""
import argparse
import json
from pathlib import Path


def prompt(event):
    try:
        obj = json.loads(event.get('content', ''))
    except (TypeError, ValueError):
        return None
    return obj.get('prompt') if isinstance(obj, dict) and isinstance(obj.get('prompt'), str) else None


def cases(path, prefix):
    # Follow each failure independently: overlapping windows are not independent trials.
    rows = [json.loads(line) for line in path.open(encoding='utf-8')]
    for i, row in enumerate(rows):
        if (row.get('role'), row.get('tool')) != ('tool_result', 'task') or not str(row.get('content')).startswith(prefix):
            continue
        prev = rows[i-1] if i else {}
        original = prompt(prev) if (prev.get('role'), prev.get('tool')) == ('tool_use', 'task') else None
        first = None
        later = []
        for j in range(i+1, len(rows)):
            event = rows[j]
            if event.get('role') == 'user':
                break
            if event.get('role') != 'tool_use':
                continue
            if first is None:
                first = {'line': j+1, 'tool': event.get('tool')}
            if event.get('tool') == 'task':
                p = prompt(event)
                later.append({'line': j+1, 'same_prompt': p == original if original is not None and p is not None else None})
        yield {'file': str(path), 'receipt': i+1, 'first': first, 'later_tasks': later}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('paths', type=Path, nargs='+')
    parser.add_argument('--prefix', default='[tool error] Worker observation storage failed')
    args = parser.parse_args()
    for path in args.paths:
        for result in cases(path, args.prefix):
            print(json.dumps(result))
