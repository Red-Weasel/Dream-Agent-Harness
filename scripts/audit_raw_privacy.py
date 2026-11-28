"""Reject private raw capture paths in the Git index before a public release.

Read-only: checks current tracked/staged names, including force-added files. It
does not inspect capture contents, certify Git history, or detect renamed secrets.
Run on the release repository root, not a subdirectory. Diagnostics never print
private paths or contents.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import subprocess


def private_raw_path(name: str) -> bool:
    """One policy for Git, wheels and source archives; source raw_trace.py is safe."""
    parts = PurePosixPath(name.replace("\\", "/")).parts
    return any(part.casefold() == "raw" for part in parts) or (
        bool(parts) and parts[-1].casefold() == "raw-trace.json"
    )


def audit(root: Path) -> dict:
    root = root.resolve()
    # A caller's inherited Git directory/index must not redirect this audit to
    # an unrelated index or conceal the checkout that will be published.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"

    def git(*args):
        try:
            result = subprocess.run(["git", "-C", str(root), *args], env=env,
                                    capture_output=True, timeout=15, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("Raw privacy audit could not read the release index") from None
        if result.returncode:
            raise ValueError("Raw privacy audit requires an accessible Git checkout root")
        return result.stdout

    actual = Path(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve()
    if actual != root:
        raise ValueError("Raw privacy audit must run on the release Git checkout root")
    names = [os.fsdecode(name) for name in git("ls-files", "--cached", "-z").split(b"\0") if name]
    if any(private_raw_path(name) for name in names):
        raise ValueError("Private raw captures or raw-trace configuration are tracked/staged; release blocked")
    return {"raw_privacy_audit": "passed", "indexed_paths": len(names),
            "scope": "current Git index only; history and renamed content not inspected"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        report = audit(args.root)
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
