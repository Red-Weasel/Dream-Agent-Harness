#!/usr/bin/env python3
"""Print the test files of one part of the suite, for running the suite as several jobs side by side.

The whole suite is over an hour on a hosted runner. `ci_shard.py 2 6` prints the second of six parts: the test
files in sorted order, dealt round-robin, so the parts stay even as files are added and every file is in exactly
one part. Usage: python scripts/ci_shard.py <part, from 1> <parts>"""
import sys
from pathlib import Path


def part(index: int, parts: int, root: Path) -> list[str]:
    if not 1 <= index <= parts:
        raise SystemExit(f"part must be 1 to {parts}")
    files = sorted(path.as_posix() for path in (root / "tests").glob("test_*.py"))
    return [name for place, name in enumerate(files) if place % parts == index - 1]


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    root = Path(__file__).resolve().parents[1]
    for name in part(int(sys.argv[1]), int(sys.argv[2]), root):
        print(Path(name).relative_to(root).as_posix())
