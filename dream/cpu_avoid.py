"""DREAM-457: keep Dream off processor cores that are known to fault.

On one machine a short Python loop pinned to two of its processor cores died of SIGSEGV again and again with the
fault of DREAM-455 (a write landing at the wrong address), while the same loop on the other cores ran clean. A conversation process that lands on such a core dies mid-turn, whatever it is doing.

The cores to avoid are listed in `data/avoid-cpus.json` (`{"cpus": [6, 7]}`) or in DREAM_AVOID_CPUS
(`6,7`; an empty value means none). Every Dream process drops them from its own CPU set when the package is
imported, and everything it starts inherits that: the window, conversations, the commands a model runs. No list,
no change. This is a way round a faulty machine, not a repair of it.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ENV = 'DREAM_AVOID_CPUS'
FILE = 'avoid-cpus.json'


def avoided() -> set[int]:
    """The CPUs this installation was told to keep off."""
    listed = os.environ.get(ENV)
    try:
        if listed is not None:
            return {int(part) for part in listed.replace(' ', '').split(',') if part}
        root = Path(os.environ.get('DREAM_ROOT') or Path(__file__).resolve().parent.parent)
        data = json.loads((root / 'data' / FILE).read_text(encoding='utf-8'))
        return {int(cpu) for cpu in data.get('cpus', []) if isinstance(cpu, int) and not isinstance(cpu, bool)}
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def apply() -> set[int] | None:
    """Drop the avoided CPUs from this process's set. Returns the new set when it changed, else None. Never
    raises, and never leaves the process with no CPU."""
    try:
        skip = avoided()
        if not skip or not hasattr(os, 'sched_setaffinity'):
            return None
        now = os.sched_getaffinity(0)
        keep = now - skip
        if not keep or keep == now:
            return None
        os.sched_setaffinity(0, keep)
        return keep
    except (OSError, ValueError):
        return None
