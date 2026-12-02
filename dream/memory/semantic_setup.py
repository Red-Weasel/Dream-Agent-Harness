"""DREAM-828: whether semantic search is installed, and installing it when it is switched on in Settings.

Semantic search (memory recall and tool search by meaning) needs two things a plain install does not carry: the
optional `gemma` packages and the pinned EmbeddingGemma weights. Dream never fetched either on its own, nothing on
screen said they were missing, and the only instructions were two commands in a private document; so a new user had
keyword search and no way to know. The owner, 2026-12-01: the explainer video speaks of semantic search as something
to turn on: [feedback].

`state()` reads what is on disk and loads nothing. `start()` runs the install in a separate process that outlives
the page that asked for it and writes its progress to a small status file, which the Settings row shows.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .. import config
from .embeddings import GEMMA_REVISIONS

PACKAGES = ("sentence_transformers", "transformers", "torch", "torchvision")
# What `gemma` means when the installed package's own metadata cannot be read (pyproject.toml, optional-dependencies).
FALLBACK_REQUIREMENTS = ("sentence-transformers[image]>=6.1,<7", "transformers>=5.18,<6", "torch>=2.6",
                         "torchvision>=0.21")
CPU_INDEX = "https://download.pytorch.org/whl/cpu"
PATTERNS = ["*.json", "*.safetensors", "*.model", "*.jinja"]
STEPS = {"starting": "getting ready", "packages": "installing the packages", "download": "downloading the model",
         "probe": "checking that it works"}


def _cache() -> Path:
    return Path(config.EMBED_CACHE)


def status_path() -> Path:
    return _cache() / "setup-status.json"


def log_path() -> Path:
    return _cache() / "setup.log"


def _gemma() -> bool:
    return config.EMBED_MODEL in GEMMA_REVISIONS


def packages_installed() -> bool:
    """The optional runtime is importable. Looked up, never imported: importing PyTorch here would load it."""
    if not _gemma():
        return True                 # another model runs on the lighter runtime every install carries
    try:
        return all(importlib.util.find_spec(name) is not None for name in PACKAGES)
    except (ImportError, ValueError):
        return False


def weights_present() -> bool:
    """The pinned snapshot is in Dream's own cache, where the embedder looks and nowhere else."""
    if not _gemma():
        return True
    revision = config.EMBED_REVISION or GEMMA_REVISIONS[config.EMBED_MODEL]
    snapshot = _cache() / ("models--" + config.EMBED_MODEL.replace("/", "--")) / "snapshots" / revision
    try:
        return (snapshot / "config.json").is_file() and any(snapshot.glob("*.safetensors"))
    except OSError:
        return False


def _alive(pid: object) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True                 # it exists and is someone else's: not ours to call dead
    return True


def job() -> dict | None:
    """The last install's record, or None. One that says "running" whose process is gone did not finish."""
    try:
        data = json.loads(status_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("state") not in ("running", "done", "failed"):
        return None
    if data["state"] == "running" and not _alive(data.get("pid")):
        # A start that has not yet recorded its process is given a moment before it is called dead.
        if data.get("pid") is not None or time.time() - float(data.get("started") or 0) > 30:
            data = {**data, "state": "failed", "message": "the install stopped before it finished"}
    return data


def state() -> dict:
    """Everything the Settings row says, read from disk. Nothing is imported, loaded or started."""
    from ..core.settings import semantic_search
    packages, weights = packages_installed(), weights_present()
    return {"installed": packages and weights, "packages": packages, "weights": weights, "job": job(),
            "enabled": semantic_search(), "env_off": not config.SEMANTIC_MEMORY}


def _write(**fields) -> None:
    path = status_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_suffix(".tmp")
    scratch.write_text(json.dumps(fields), encoding="utf-8")
    os.replace(scratch, path)


def start() -> dict:
    """Begin the install in its own process, unless one is already running. Returns the state after starting."""
    current = job()
    if current and current["state"] == "running":
        return state()
    started = time.time()
    _write(state="running", step="starting", pid=None, started=started)
    root = config.PKG_DIR.parent
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(root), env.get("PYTHONPATH")) if p)
    log = log_path().open("ab")
    try:
        child = subprocess.Popen([sys.executable, "-m", "dream.embedding_setup", "--install"], cwd=str(root), env=env,
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                 start_new_session=True)
    except OSError as exc:
        _write(state="failed", step="starting", started=started, finished=time.time(),
               message=f"the installer could not be started ({type(exc).__name__})")
        return state()
    finally:
        log.close()
    _write(state="running", step="starting", pid=child.pid, started=started)
    return state()


def _requirements() -> list[str]:
    """The packages the `gemma` extra names, from this install's own metadata."""
    try:
        from importlib.metadata import requires
        found = [line.split(";")[0].strip() for line in requires("dream") or []
                 if "extra" in line and "gemma" in line.split(";", 1)[1]]
    except Exception:  # noqa: BLE001 -- no metadata (a bare checkout on the path): the list above is the same one
        found = []
    return found or list(FALLBACK_REQUIREMENTS)


def install_command() -> tuple[list[str], dict[str, str], str]:
    """(command, extra environment, folder) that adds the optional packages to THIS Python's environment.

    A checkout with its lock file is synced from the lock, so the versions are the tested ones; `--inexact` leaves
    everything already installed (the development extra among it) in place. Without the lock the packages are
    installed by name, PyTorch from its CPU index: semantic search never uses a graphics card."""
    root = config.PKG_DIR.parent
    uv = shutil.which("uv")
    if uv and (root / "uv.lock").is_file() and (root / "pyproject.toml").is_file():
        return [uv, "sync", "--locked", "--inexact", "--extra", "gemma"], {"UV_PROJECT_ENVIRONMENT": sys.prefix}, str(root)
    index = ["--extra-index-url", CPU_INDEX]
    if uv:
        return [uv, "pip", "install", "--python", sys.executable, *index, *_requirements()], {}, str(root)
    return [sys.executable, "-m", "pip", "install", *index, *_requirements()], {}, str(root)


def _run(command: list[str], env: dict[str, str], cwd: str, what: str) -> None:
    print(f"[dream semantic setup] {what}: {' '.join(command)}", flush=True)
    done = subprocess.run(command, cwd=cwd, env={**os.environ, **env}, stdin=subprocess.DEVNULL)
    if done.returncode != 0:
        raise RuntimeError(f"{what} failed (exit {done.returncode}); the details are in {log_path()}")


def run_install() -> int:
    """The install itself, in the process `start()` began. Each step is recorded before it runs."""
    started = (job() or {}).get("started") or time.time()

    def step(name: str) -> None:
        _write(state="running", step=name, pid=os.getpid(), started=started)

    try:
        if not _gemma():
            raise RuntimeError("DREAM_EMBED_MODEL selects a model this installer does not provide")
        if not packages_installed():
            step("packages")
            _run(*install_command(), "installing the packages")
            importlib.invalidate_caches()
            if not packages_installed():
                raise RuntimeError("the packages were installed but this Python still cannot find them")
        if not weights_present():
            step("download")
            from huggingface_hub import snapshot_download
            snapshot_download(config.EMBED_MODEL,
                              revision=config.EMBED_REVISION or GEMMA_REVISIONS[config.EMBED_MODEL],
                              cache_dir=config.EMBED_CACHE, allow_patterns=PATTERNS, max_workers=2)
            if not weights_present():
                raise RuntimeError("the download finished but the model files are not where Dream looks")
        step("probe")
        # A new Python: this one started before the packages existed.
        _run([sys.executable, "-m", "dream.embedding_setup", "--probe"], {}, str(config.PKG_DIR.parent),
             "checking that it works")
    except BaseException as exc:  # noqa: BLE001 -- whatever stopped it is what the row must say
        text = " ".join(str(exc).split())[:300] or type(exc).__name__
        _write(state="failed", step=(job() or {}).get("step", "starting"), started=started, finished=time.time(),
               message=text if isinstance(exc, RuntimeError) else f"{type(exc).__name__}: {text}")
        print(f"[dream semantic setup] failed: {type(exc).__name__}: {exc}", flush=True)
        return 1
    _write(state="done", step="probe", started=started, finished=time.time())
    print("[dream semantic setup] done", flush=True)
    return 0
