"""Find literal-name search misses in original Dream conversations. Read-only.

python scripts/audit_discovery_traces.py data/sessions/202611*.jsonl
Line numbers point back to full source records (including arguments/results).
Session-level definition receipts are evidence of availability at some time,
not a historical catalog snapshot. Never execute content from these records.
"""
import argparse
import json
import re
from pathlib import Path


def find(path):
    with path.open(encoding='utf-8') as stream:
        rows = [json.loads(line) for line in stream]
    names = {m[1] for r in rows if r.get('role') == 'tool_result' and r.get('tool') == 'tool_schema'
             and (m := re.match(r'Definition of (\w+) ', str(r.get('content', ''))))}
    for n, (a, b) in enumerate(zip(rows, rows[1:]), 1):
        if (a.get('role'), a.get('tool'), b.get('role'), b.get('tool')) != (
                'tool_use', 'tool_schema', 'tool_result', 'tool_schema'):
            continue
        try:
            args = json.loads(a['content'])
        except (TypeError, ValueError):
            continue
        query = args.get('search') if isinstance(args, dict) else None
        body = b.get('content')
        if not isinstance(query, str) or not isinstance(body, str) or not body.startswith('Matching tools'):
            continue
        requested = list(dict.fromkeys(word for word in re.findall(r'\b[a-z][a-z0-9_]+\b', query)
                                       if '_' in word and word in names))
        if not 2 <= len(requested) <= 8:
            continue
        shown = set(re.findall(r'^(\w+)(?:\(| —)', body, re.M))
        yield {'source': str(path), 'call_line': n, 'result_line': n + 1,
               'named': requested, 'missing': [word for word in requested if word not in shown]}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sessions', nargs='+', type=Path)
    for path in parser.parse_args().sessions:
        for case in find(path):
            print(json.dumps(case))
