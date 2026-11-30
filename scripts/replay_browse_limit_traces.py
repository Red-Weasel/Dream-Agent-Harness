"""Replay browse length-limit validation, never the browser or the conversation.

From the repo: .venv/bin/python -m scripts.replay_browse_limit_traces data/sessions/202611*.jsonl
One JSON row per matching adjacent call/receipt. No captured URL is fetched.
"""
import argparse
import json
from pathlib import Path

from dream.core.backends.openai_compat import _typed_text
from dream.core.tool_validation import validate_arguments
from dream.tools.web import _BROWSE_SCHEMA


PREFIX = '[tool error] Invalid arguments for browse: Invalid tool arguments at max_chars: expected integer.'


def replay(path):
    previous = {}
    with path.open(encoding='utf-8') as stream:
        for line, text in enumerate(stream, 1):
            row = json.loads(text)
            if (row.get('role') == 'tool_result' and row.get('tool') == 'browse'
                    and str(row.get('content', '')).startswith(PREFIX)
                    and previous.get('role') == 'tool_use' and previous.get('tool') == 'browse'):
                args = json.loads(previous['content'])
                current = _typed_text(_BROWSE_SCHEMA, args)
                yield {'source': str(path), 'call_line': line - 1, 'receipt_line': line,
                       'raw_valid': validate_arguments(_BROWSE_SCHEMA, args) is None,
                       'current_valid': validate_arguments(_BROWSE_SCHEMA, current) is None,
                       'same_limit': (type(current.get('max_chars')) is int and
                                      str(current['max_chars']) == args.get('max_chars')),
                       'other_args_unchanged': {k: v for k, v in current.items() if k != 'max_chars'} ==
                                               {k: v for k, v in args.items() if k != 'max_chars'}}
            previous = row


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sessions', nargs='+', type=Path)
    for session in parser.parse_args().sessions:
        for result in replay(session):
            print(json.dumps(result))
