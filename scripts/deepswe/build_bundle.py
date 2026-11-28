"""Build the self-contained Dream bundle a benchmark container runs (DREAM-716).

    python scripts/deepswe/build_bundle.py [--if-stale] [OUTPUT.tar.gz]

With --if-stale nothing is built when the archive there was made from Dream's code as it is now.

One archive holding everything a no-window Dream session needs, so a task container needs no network and no Python
of its own to run it, and every task of a run gets the same Dream:

    dream-bundle/python/          a standalone CPython 3.12 (python-build-standalone, fetched by uv)
    dream-bundle/site-packages/   the eleven packages such a session imports, and what they need
    dream-bundle/src/dream/       Dream's own code as it is in this checkout (no page assets, no caches)
    dream-bundle/dream            the launcher: runs `python -m dream.task_run` with the paths set
    dream-bundle/MANIFEST.json    what it was built from

The packages are the smallest set found by running a real session in an empty environment (2026-11-21); the
binary ones are manylinux wheels, so the bundle runs on any glibc Linux of the last several years (not on Alpine).
The default output is var/deepswe/dream-bundle.tar.gz under the checkout."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[2]
PACKAGES = ["httpx>=0.28", "anyio>=4", "rich>=14", "markdown-it-py>=2.2", "jsonschema>=4.26", "referencing>=0.36",
            "PyYAML>=6", "claude-agent-sdk>=0.2.110", "mcp>=1.28.1,<2", "Pillow>=10", "numpy>=1.26"]
LAUNCHER = """#!/bin/sh
# Dream, self-contained: one task, one session, no window (python -m dream.task_run).
here="$(cd "$(dirname "$0")" && pwd)"
PYTHONPATH="$here/src:$here/site-packages" PYTHONDONTWRITEBYTECODE=1 exec "$here/python/bin/python3.12" -m dream.task_run "$@"
"""


def run(*command, **more):
    done = subprocess.run(command, capture_output=True, text=True, **more)
    if done.returncode:
        sys.exit(f"{' '.join(command[:4])} ... failed:\n{(done.stdout + done.stderr)[-2000:]}")
    return done.stdout


def source_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" not in path.parts:
            digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def build(output: Path) -> dict:
    work = Path(tempfile.mkdtemp(prefix="dream-bundle-"))
    bundle = work / "dream-bundle"
    try:
        pythons = work / "pythons"
        run("uv", "python", "install", "3.12", env={**os.environ, "UV_PYTHON_INSTALL_DIR": str(pythons)})
        home = next(p for p in pythons.iterdir() if p.is_dir() and p.name.startswith("cpython-3.12"))
        shutil.copytree(home, bundle / "python", symlinks=True)
        python = bundle / "python" / "bin" / "python3.12"
        run("uv", "pip", "install", "--quiet", "--python", str(python), "--target", str(bundle / "site-packages"), *PACKAGES)
        shutil.rmtree(bundle / "site-packages" / "claude_agent_sdk" / "_bundled", ignore_errors=True)   # the 360 MB Claude program: unused
        shutil.rmtree(bundle / "site-packages" / "bin", ignore_errors=True)
        shutil.copytree(CHECKOUT / "dream", bundle / "src" / "dream",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "static", "avatars", "fonts"))
        (bundle / "dream").write_text(LAUNCHER)
        (bundle / "dream").chmod(0o755)
        for cache in list(bundle.rglob("__pycache__")):
            shutil.rmtree(cache, ignore_errors=True)
        version = run(str(python), "-c", "import sys; print(sys.version.split()[0])").strip()
        listed = run("uv", "pip", "list", "--python", str(python), "--format", "json",
                     env={**os.environ, "PYTHONPATH": str(bundle / "site-packages")})
        manifest = {"built": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "python": version, "requested": PACKAGES,
                    "dream_source_sha256": source_digest(CHECKOUT / "dream"),
                    "site_packages": sorted(p.name for p in (bundle / "site-packages").iterdir() if p.name.endswith(".dist-info")),
                    "uv_list": json.loads(listed) if listed.strip().startswith("[") else None}
        (bundle / "MANIFEST.json").write_text(json.dumps(manifest, indent=1))
        check = subprocess.run([str(bundle / "dream"), "--help"], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "HOME": str(work)})
        if check.returncode or "--workspace" not in check.stdout:
            sys.exit("the bundle does not start:\n" + (check.stdout + check.stderr)[-2000:])
        output.parent.mkdir(parents=True, exist_ok=True)
        partial = output.with_name(output.name + ".partial")
        def roots(member: tarfile.TarInfo) -> tarfile.TarInfo:
            # Dream starts its command supervisor only from a Python that is root's all the way up and that nobody
            # else may write (dream/core/execution.py): so every entry is root's, without group or other write.
            member.uid = member.gid = 0
            member.uname = member.gname = "root"
            member.mode &= ~0o022
            return member
        with tarfile.open(partial, "w:gz", compresslevel=6) as archive:
            archive.add(bundle, arcname="dream-bundle", filter=roots)
        os.replace(partial, output)
        manifest["archive"] = str(output)
        manifest["archive_bytes"] = output.stat().st_size
        manifest["archive_sha256"] = hashlib.sha256(output.read_bytes()).hexdigest()
        output.with_suffix("").with_suffix(".json").write_text(json.dumps(manifest, indent=1))
        return manifest
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    given = [value for value in sys.argv[1:] if value != "--if-stale"]
    target = Path(given[0]).expanduser().resolve() if given else CHECKOUT / "var" / "deepswe" / "dream-bundle.tar.gz"
    if "--if-stale" in sys.argv[1:] and target.is_file():
        try:
            was = json.loads(target.with_suffix("").with_suffix(".json").read_text())
        except (OSError, ValueError):
            was = {}
        if was.get("dream_source_sha256") == source_digest(CHECKOUT / "dream") and was.get("requested") == PACKAGES:
            print(json.dumps({"archive": str(target), "fresh": True}))
            sys.exit(0)
    made = build(target)
    print(json.dumps({key: made[key] for key in ("archive", "archive_bytes", "archive_sha256", "python", "dream_source_sha256")}, indent=1))
