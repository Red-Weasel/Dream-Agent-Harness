#!/usr/bin/env python3
"""Print the tests named in scripts/ci_known_failing.txt, one per line: as they are (`ids`), or as pytest
`--deselect=` options (`deselect`). Used by the automatic run; see the list for what it is."""
import sys
from pathlib import Path

ids = [line.strip() for line in (Path(__file__).with_name('ci_known_failing.txt')).read_text().splitlines()
       if line.strip() and not line.lstrip().startswith('#')]
mode = sys.argv[1] if len(sys.argv) > 1 else ''
if mode not in ('ids', 'deselect') or not ids:
    sys.exit('usage: ci_known_failing.py ids|deselect  (and the list must name at least one test)')
print('\n'.join(('--deselect=' if mode == 'deselect' else '') + test for test in ids))
