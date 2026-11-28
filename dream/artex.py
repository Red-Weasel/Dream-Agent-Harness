"""DREAM-776 (the owner, 2026-11-27: [feedback]): ARTEX, the self-hosted pentest platform, run from
Dream. ARTEX runs in Docker from a folder of its own (its docker-compose.yml: a database and the ARTEX server, its tools
inside the box). Dream starts and stops that box, points it at the model Dream has loaded, and shows its page on
Dream's ARTEX page (in the menu after Sleepwalk). Dream never loads a model for it: ARTEX uses the one Dream has loaded, through the forwarder container
(`machx-forward`, 172.17.0.1:80 -> the engine's 127.0.0.1:11435), which the box reaches as host.docker.internal.

Where the folder is lives in the private data folder (data/config/artex.json), never in Dream's source."""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.request
from pathlib import Path

from . import config

FORWARDER = "machx-forward"
MODEL_URL = "http://host.docker.internal/v1"     # the engine through the forwarder, as the box sees it


def _file() -> Path:
    return Path(config.DATA_DIR) / "config" / "artex.json"


def settings() -> dict:
    try:
        saved = json.loads(_file().read_text())
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def _port(folder: Path) -> int:
    """The host port of ARTEX's page in its compose file ("127.0.0.1:18787:8787"); 8787 when it does not say."""
    try:
        text = (folder / "docker-compose.yml").read_text()
    except OSError:
        return 8787
    found = re.search(r'(\d+):8787"', text)
    return int(found.group(1)) if found else 8787


def save_folder(folder: str) -> dict:
    path = Path(str(folder or "").strip()).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("That folder was not found. Give the full path of your ARTEX folder.")
    if not (path / "docker-compose.yml").is_file():
        raise ValueError("That folder has no docker-compose.yml, so it is not an ARTEX folder.")
    target = _file()
    target.parent.mkdir(parents=True, exist_ok=True)
    scratch = target.with_name(target.name + f".{os.getpid()}.tmp")
    scratch.write_text(json.dumps({"folder": str(path.resolve()), "port": _port(path)}, indent=1))
    os.replace(scratch, target)
    return status()


def _docker(*args: str, folder: Path | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["docker", *args], cwd=folder, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise ValueError("Docker is not installed on this computer.") from None
    except subprocess.TimeoutExpired:
        raise ValueError("Docker did not answer in time. Try again in a moment.") from None


def _services(folder: Path) -> dict[str, str]:
    """Each service of the box and its state ("running", "exited", ...)."""
    done = _docker("compose", "ps", "-a", "--format", "json", folder=folder, timeout=30)
    if done.returncode:
        return {}
    text = done.stdout.strip()
    rows = []
    try:
        parsed = json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines() if line.strip()]
        rows = parsed if isinstance(parsed, list) else [parsed]
    except ValueError:
        return {}
    return {str(r.get("Service")): str(r.get("State")) for r in rows if isinstance(r, dict)}


def _forwarder() -> str:
    """'running', 'stopped' or 'missing'."""
    done = _docker("inspect", "-f", "{{.State.Running}}", FORWARDER, timeout=15)
    if done.returncode:
        return "missing"
    return "running" if done.stdout.strip() == "true" else "stopped"


def _page_up(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as answer:
            return answer.status < 500
    except Exception:
        return False


def _needs_setup(port: int) -> bool:
    """ARTEX's first run: no admin password yet (its /api/auth/status says initialized false)."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/auth/status", timeout=2) as answer:
            return json.loads(answer.read(2000)).get("initialized") is False
    except Exception:
        return False


def _setup_token(folder: Path) -> str | None:
    """The one-time setup token ARTEX prints in its log while no password is set; Dream shows it, so the owner need
    not read the log. ARTEX makes a new one at each start, so the last one printed is the one that works."""
    done = _docker("compose", "logs", "--no-log-prefix", "artex", folder=folder, timeout=30)
    found = re.findall(r"Setup token for the /setup page: ([0-9a-fA-F]{16,128})", done.stdout + done.stderr)
    return found[-1] if found else None


def _env(folder: Path) -> dict[str, str]:
    values = {}
    try:
        for line in (folder / ".env").read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.lstrip().startswith("#"):
                values[key.strip()] = value.strip()
    except OSError:
        pass
    return values


def _set_env(folder: Path, model: str) -> None:
    """Point the box at the model Dream has loaded: ARTEX_LLM_* in its .env (the rest kept; a copy of the first .env
    Dream changed is kept as .env.before-dream). ARTEX's openai format wants a key; the engine takes none."""
    path = folder / ".env"
    lines = path.read_text().splitlines() if path.exists() else []
    if path.exists() and not (folder / ".env.before-dream").exists():
        (folder / ".env.before-dream").write_text(path.read_text())
    wanted = {"ARTEX_LLM_PROVIDER": "openai", "ARTEX_LLM_BASE_URL": MODEL_URL, "ARTEX_LLM_MODEL": model}
    if not _env(folder).get("OPENAI_API_KEY"):
        wanted["OPENAI_API_KEY"] = "local"
    out = []
    for line in lines:
        key = line.partition("=")[0].strip()
        if key in wanted:
            out.append(f"{key}={wanted.pop(key)}")
        else:
            out.append(line)
    out += [f"{key}={value}" for key, value in wanted.items()]
    scratch = path.with_name(".env.dream.tmp")
    scratch.write_text("\n".join(out) + "\n")
    os.replace(scratch, path)


def _folder() -> Path | None:
    folder = settings().get("folder")
    return Path(folder) if isinstance(folder, str) and Path(folder).is_dir() else None


def status() -> dict:
    from .local import machx
    folder = _folder()
    if folder is None:
        return {"folder": None, "model": machx.served_model_id()}
    port = int(settings().get("port") or _port(folder))
    services = _services(folder)
    running = services.get("artex") == "running"
    page = running and _page_up(port)
    env = _env(folder)
    linked = env.get("ARTEX_LLM_BASE_URL") == MODEL_URL and env.get("ARTEX_LLM_PROVIDER") == "openai"
    return {"folder": str(folder), "port": port, "url": f"http://127.0.0.1:{port}/", "running": running,
            "page": page, "services": services, "forwarder": _forwarder(), "model": machx.served_model_id(),
            "uses": env.get("ARTEX_LLM_MODEL") or None, "linked": linked,
            "setup_token": _setup_token(folder) if page and _needs_setup(port) else None}


def start() -> dict:
    from .local import machx
    folder = _folder()
    if folder is None:
        raise ValueError("Choose the folder of your ARTEX copy first.")
    model = machx.served_model_id()
    if not model:
        raise ValueError("Load a model in Dream first: ARTEX uses the model Dream has loaded.")
    forwarder = _forwarder()
    if forwarder == "missing":
        raise ValueError("The link from Docker to the model (the machx-forward container) is missing, so ARTEX "
                         "could not reach the model. Nothing was started.")
    if forwarder == "stopped":
        done = _docker("start", FORWARDER, timeout=60)
        if done.returncode:
            raise ValueError("The link from Docker to the model (machx-forward) would not start: "
                             + (done.stderr.strip().splitlines() or ["no reason given"])[-1][:200])
    _set_env(folder, model)
    done = _docker("compose", "up", "-d", folder=folder, timeout=1800)
    if done.returncode:
        raise ValueError("ARTEX would not start: " + (done.stderr.strip().splitlines() or ["no reason given"])[-1][:300])
    return status()


def stop() -> dict:
    folder = _folder()
    if folder is None:
        raise ValueError("Choose the folder of your ARTEX copy first.")
    done = _docker("compose", "stop", folder=folder, timeout=180)
    if done.returncode:
        raise ValueError("ARTEX would not stop: " + (done.stderr.strip().splitlines() or ["no reason given"])[-1][:300])
    return status()
