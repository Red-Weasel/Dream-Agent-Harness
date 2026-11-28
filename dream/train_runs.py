"""Train a local model from a data file, from Dream (DREAM-747).

The owner, 2026-11-23: [feedback], and: [feedback].

Dream does not train anything itself. The engine has one command for it, `machx-train`, and this module is the
friendly side of that command: which models are on the computer, whether the engine can train a given one, a way
to pick a data file by looking through folders, one run at a time started by the owner's own press, the numbers of
a run as they are written, and Stop. The result is a new model folder beside the one it was made from; the original
is never changed.

The command, as the engine session specified it on 2026-11-23:

    machx-train --model <dir> --data <file.jsonl> [--eval <file.jsonl>] --out <new dir> --metrics <file.jsonl>
                [--max-steps N] [--max-examples N]
    machx-train --probe --model <dir>      one JSON line: {"arch", "supported", "reason", "needs_gib_per_card"}

Exit 0 means the new folder is complete and loadable; anything else failed, and the last line it wrote to stderr
says why; SIGTERM stops cleanly at the next step. The metrics file gets one JSON object a line: step, loss,
learning_rate, elapsed_seconds, eval_success_rate when a check ran, tokens_per_second, eta_seconds. The command
checks the graphics cards itself and refuses when it cannot have them.

A run is one folder under Dream's data, `train-runs/<id>/`: `run.json`, `metrics.jsonl`, `trainer.log`. It is
watched by a small process of its own (`python -m dream.train_runs run <folder>`), so closing Dream's window does
not end a training run.

Nothing here opens or shows what is inside a data file beyond counting its lines and checking that the first line
is a JSON object."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config

RUN_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")
LIVE = ("starting", "running")
TOOL_ENV = "DREAM_TRAIN_TOOL"
TOOL_NAME = "machx-train"
DATA_SUFFIXES = (".jsonl", ".ndjson")
METRICS = ("step", "loss", "reward", "learning_rate", "elapsed_seconds", "eval_loss", "eval_success_rate", "tokens_per_second",
           "eta_seconds", "groups_used", "groups", "cut_off")
UNIT = re.compile(r"[A-Za-z0-9:_.@-]{1,200}\.service")
UNIT_GOING = ("active", "activating", "reloading", "deactivating")
NO_TOOL = ("The engine's training command (machx-train) is not installed on this computer yet. "
           "Training starts working here as soon as it is.")
_spawn = subprocess.Popen          # the processes this module starts (a test stands in for them here)
_PROBED: dict[tuple, dict] = {}
_CARDS_LOCK = threading.Lock()
_cards_sampler = None
_cards_read: tuple[float, list] = (0.0, [])


def runs_root() -> Path:
    return Path(config.DATA_DIR) / "train-runs"


def _memory() -> Path:
    return Path(config.DATA_DIR) / "train.json"


def tool() -> str | None:
    """The engine's training command: named by DREAM_TRAIN_TOOL, else `machx-train` where commands are found."""
    named = os.environ.get(TOOL_ENV)
    if named:
        return named if Path(named).is_file() else None
    found = shutil.which(TOOL_NAME)
    if found:
        return found
    local = Path.home() / ".local" / "bin" / TOOL_NAME
    return str(local) if local.is_file() else None


def _tool_env() -> dict[str, str]:
    """The environment the engine's trainer starts in: Dream's own, without Dream's Python settings (DREAM-758). Dream's
    conversation process runs with PYTHONSAFEPATH=1 and PYTHONPATH=<Dream>; passed on, they stopped the trainer's checks
    of a model's Python answers from importing the answer itself."""
    return {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}


def _command(path: str) -> list[str]:
    """A Python file is run with this Python (the stand-in in tests, a script the engine ships); a program as it is."""
    return [sys.executable, path] if path.endswith(".py") else [path]


def _write(path: Path, data: dict) -> None:
    scratch = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    scratch.write_text(json.dumps(data, indent=1) + "\n")
    os.replace(scratch, path)


def _read(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


# ------------------------------------------------------------------------------------------------- what can be picked

def models() -> list[dict]:
    """The local models on this computer, as the model picker finds them: name, where it is, its size."""
    try:
        from .local.machx import list_models_detailed
        found = list_models_detailed()
    except Exception:
        return []
    rows = []
    for model in found:
        # The engine is given the model as the picker knows it: a model's folder, or the one file a model is.
        path = Path(model.path)
        rows.append({"name": model.name, "path": str(path), "folder": str(path),
                     "size_gb": round(float(model.size_gb), 1), "volume": model.volume})
    return sorted(rows, key=lambda row: row["name"].lower())


def _described(rows: list[dict]) -> list[dict]:
    """What each entry is, from what its folder holds, so near-identical names can be told apart (DREAM-750). The
    trainer leaves EXPORT_INFO.json in every model it makes, naming the model it started from; a run of this tab
    knows the folder it made."""
    made_here = {str(row.get("out")): bool(row.get("external")) for row in runs(limit=10 ** 6)}
    described = []
    for row in rows:
        folder = Path(row["path"])
        kind, what = "model", ""
        if folder.is_dir():
            made = _read(folder / "EXPORT_INFO.json")
            base = Path(str((made or {}).get("base") or "")).name or "another model"
            if str(folder) in made_here:
                where = "Trained" if made_here[str(folder)] else "Trained in Dream"     # DREAM-752: a run Dream only watched
                kind, what = "trained", f"{where} from {base}" if made else where
            elif made is not None:
                kind, what = "outside", f"Trained outside Dream from {base}"
            elif (folder / "ie_ablation.json").is_file():
                what = "Abliterated"
            else:
                what = "Original"
        described.append({**row, "label": row["name"].removesuffix(" · Safetensors"), "kind": kind, "what": what})
    return described


def choices() -> dict:
    """The models the engine can train, and how many others there are. Asked only when the list is opened: the engine
    answers once per model, and its answers are remembered."""
    rows = _described(models())
    with ThreadPoolExecutor(max_workers=8) as pool:
        said = list(pool.map(lambda row: probe(row["folder"]), rows))
    can = [row for row, answer in zip(rows, said) if answer["supported"]]
    return {"rows": can, "others": len(rows) - len(can)}


def probe(path: str) -> dict:
    """Whether the engine can train this model, in its own words. Asked of the engine once per model and remembered
    until the model's folder or the command changes."""
    command = tool()
    if command is None:
        return {"supported": False, "reason": NO_TOOL, "arch": "", "needs_gib_per_card": None, "installed": False}
    target = Path(path)
    if not target.exists():
        return {"supported": False, "reason": "That model is no longer where it was.", "arch": "", "needs_gib_per_card": None, "installed": True}
    try:
        key = (command, os.stat(command).st_mtime_ns, str(target), target.stat().st_mtime_ns)
    except OSError:
        key = (command, 0, str(target), 0)
    if key in _PROBED:
        return _PROBED[key]
    said = {"supported": False, "reason": "The engine did not say whether it can train this model.", "arch": "",
            "needs_gib_per_card": None, "installed": True}
    try:
        done = subprocess.run([*_command(command), "--probe", "--model", str(target)], capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL, env=_tool_env())
        for line in reversed(done.stdout.splitlines()):
            try:
                answer = json.loads(line)
            except ValueError:
                continue
            if isinstance(answer, dict) and "supported" in answer:
                needs = answer.get("needs_gib_per_card")
                said = {"supported": answer.get("supported") is True,
                        "reason": " ".join(str(answer.get("reason") or "").split())[:400],
                        "arch": str(answer.get("arch") or "")[:80],
                        "needs_gib_per_card": needs if isinstance(needs, (int, float)) and not isinstance(needs, bool) else None,
                        "installed": True}
                break
        else:
            last = (done.stderr.strip().splitlines() or [""])[-1]
            if last:
                said["reason"] = " ".join(last.split())[:400]
    except subprocess.TimeoutExpired:
        said["reason"] = "The engine took too long to say whether it can train this model."
    except OSError:
        said["reason"] = "The engine's training command could not be started."
    if not said["supported"] and not said["reason"]:
        said["reason"] = "The engine cannot train this kind of model yet."
    _PROBED[key] = said
    return said


def browse(where: str | None = None) -> dict:
    """One folder, for picking a data file by looking: its folders and its data files (names, sizes), nothing hidden,
    nothing opened. With no folder named: the one a data file was last picked from, else the home folder."""
    remembered = (_read(_memory()) or {}).get("folder")
    start = Path(where) if where else Path(remembered) if isinstance(remembered, str) and Path(remembered).is_dir() else Path.home()
    try:
        folder = start.expanduser().resolve()
        if not folder.is_dir():
            folder = folder.parent if folder.parent.is_dir() else Path.home()
        entries = sorted(folder.iterdir(), key=lambda entry: entry.name.lower())
    except OSError:
        raise ValueError("That folder cannot be opened.") from None
    folders, files = [], []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_dir():
                folders.append(entry.name)
            elif entry.suffix.lower() in DATA_SUFFIXES and entry.is_file():
                files.append({"name": entry.name, "path": str(entry), "mb": round(entry.stat().st_size / 1048576, 1)})
        except OSError:
            continue
    places = [{"name": "Home", "path": str(Path.home())}]
    for root in (Path("/media") / Path.home().name, Path("/mnt")):
        try:
            places += [{"name": drive.name, "path": str(drive)} for drive in sorted(root.iterdir()) if drive.is_dir() and not drive.name.startswith(".")]
        except OSError:
            continue
    return {"path": str(folder), "parent": str(folder.parent) if folder.parent != folder else "", "folders": folders,
            "files": files, "places": places, "recent": recent()}


def recent() -> list[dict]:
    """Data files picked before that are still there, newest first."""
    held = (_read(_memory()) or {}).get("recent")
    return [{"name": Path(path).name, "path": path} for path in held if isinstance(path, str) and Path(path).is_file()][:8] if isinstance(held, list) else []


def _remember(*paths: str) -> None:
    memory = _read(_memory()) or {}
    held = [path for path in memory.get("recent") or [] if isinstance(path, str)]
    for path in paths:
        if path:
            held = [path] + [other for other in held if other != path]
    memory.update(recent=held[:12], folder=str(Path(paths[0]).parent) if paths and paths[0] else memory.get("folder"))
    try:
        _memory().parent.mkdir(parents=True, exist_ok=True)
        _write(_memory(), memory)
    except OSError:
        pass


def look(path: str) -> dict:
    """What can be said of a data file without showing it: how many examples (lines) it has, and whether its first
    line is a JSON object, which is the only shape the engine's trainer reads."""
    target = Path(path)
    if target.suffix.lower() not in DATA_SUFFIXES or not target.is_file():
        raise ValueError("Choose a data file that ends in .jsonl.")
    examples, first_ok = 0, None
    try:
        with open(target, "rb") as handle:
            for raw in handle:
                if not raw.strip():
                    continue
                if first_ok is None:
                    try:
                        first_ok = isinstance(json.loads(raw), dict)
                    except ValueError:
                        first_ok = False
                examples += 1
    except OSError:
        raise ValueError("That data file cannot be read.") from None
    if not examples:
        return {"path": str(target), "name": target.name, "examples": 0, "ok": False, "why": "This file is empty."}
    return {"path": str(target), "name": target.name, "examples": examples, "ok": bool(first_ok),
            "why": "" if first_ok else "This does not look like training data: each line has to be one example."}


# --------------------------------------------------------------------------------------------------------------- runs

def load(run_id: str) -> dict | None:
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        return None
    run = _read(runs_root() / run_id / "run.json")
    if run is None:
        return None
    if run.get("external"):
        return _followed(run_id, run)
    if run.get("status") in LIVE and not _alive(run.get("runner_pid")):
        # Its watcher is gone without a last word (the computer restarted, or it was killed): say so once, plainly.
        run.update(status="failed", message="The training stopped without finishing: the computer restarted or it was ended from outside.")
        try:
            _write(runs_root() / run_id / "run.json", run)
        except OSError:
            pass
    return run


def summary(run: dict) -> dict:
    last = run.get("last") if isinstance(run.get("last"), dict) else {}
    return {"id": run.get("id"), "created": run.get("created"), "status": run.get("status"), "message": run.get("message", ""),
            "model": (run.get("model") or {}).get("name"), "data": Path(str(run.get("data") or "")).name,
            "examples": run.get("examples"), "out": run.get("out"), "out_name": Path(str(run.get("out") or "")).name,
            "settings": run.get("settings") or {}, "seconds": run.get("seconds"), "last": last,
            "external": bool(run.get("external"))}


# ---------------------------------------------------------------------------------- a run started outside Dream (DREAM-752)

def _systemctl(*args: str):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)


def _unit_state(unit: str) -> str | None:
    """The service's state, or None when it cannot be read just now (which says nothing about the run)."""
    try:
        return _systemctl("is-active", unit).stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _unit_pid(unit: str) -> int | None:
    try:
        return int(_systemctl("show", "-p", "MainPID", "--value", unit).stdout.strip()) or None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _stop_unit(unit: str) -> None:
    """Ask the service to stop and do not wait: the trainer stops at its next step and writes what it has learned."""
    if not UNIT.fullmatch(unit):
        raise ValueError("That training run cannot be stopped from here.")
    try:
        done = _systemctl("stop", "--no-block", unit)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("The training could not be asked to stop.") from None
    if done.returncode:
        raise ValueError("The training could not be asked to stop.")


def _last_point(path: Path) -> dict:
    after, last = 0, {}
    while True:
        points, upto = _points(path, after)
        if upto == after:
            return last
        last = points[-1] if points else last
        after = upto


def _followed(run_id: str, run: dict) -> dict:
    """A run Dream only watches: it is going while its service is. How it ended is written once."""
    if run.get("external_ended"):
        return run
    info = run["external"]
    state = _unit_state(info["unit"])
    if state is None or state in UNIT_GOING:
        if run.get("status") not in LIVE:                  # a Dream still on older code took it for dead
            run.update(status="running", message="")
        return run
    folder = runs_root() / run_id
    last = _last_point(folder / "metrics.jsonl")
    if last:
        run["last"] = last
        if isinstance(last.get("elapsed_seconds"), (int, float)):
            run["seconds"] = round(last["elapsed_seconds"])
    made = Path(run["out"]).is_dir()
    if (folder / "stop-asked").exists():
        run.update(status="stopped", message="Stopped. " + ("What it had learned so far is in the new model's folder."
                                                             if made else "No new model was made."))
    elif state == "failed":
        why = _last_line(Path(info["err"])) if info.get("err") else ""
        run.update(status="failed", message="The training did not finish" + (": " + why if why else "."))
    elif made:
        run.update(status="finished", message="")
    else:
        run.update(status="failed", message="The training ended without writing a new model.")
    run["external_ended"] = True
    try:
        _write(folder / "run.json", run)
    except OSError:
        pass
    return run


def attach(unit: str, metrics: str, model: str, data: str, out: str, held_out: str = "", max_steps=None, err: str = "") -> dict:
    """Follow a run that is already going. Nothing is started, and the data files are only named, never opened."""
    if not UNIT.fullmatch(unit):
        raise ValueError("Name the run's service, ending in .service.")
    if active() is not None:
        raise ValueError("A training run is already going. Wait for it, or stop it first.")
    if _unit_state(unit) not in ("active", "activating"):
        raise ValueError(f"{unit} is not running.")
    source = Path(metrics).expanduser().resolve()
    if not source.is_file():
        raise ValueError("That run's metrics file is not there.")
    run_id = time.strftime("%Y%m%d-%H%M%S-") + os.urandom(3).hex()
    folder = runs_root() / run_id
    folder.mkdir(parents=True, mode=0o700)
    (folder / "metrics.jsonl").symlink_to(source)           # the run's numbers are read where every run's are
    run = {"id": run_id, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "status": "running", "message": "",
           "model": {"name": Path(model).name, "path": model, "folder": model, "arch": ""}, "data": data, "examples": None,
           "eval": held_out, "out": out, "tool": "", "settings": {"max_steps": _count(max_steps, "Stop after steps"), "max_examples": None},
           "last": {}, "runner_pid": _unit_pid(unit), "external": {"unit": unit, "metrics": str(source), "err": err}}
    _write(folder / "run.json", run)
    return run


def runs(limit: int = 20) -> list[dict]:
    root = runs_root()
    if not root.is_dir():
        return []
    found = []
    for entry in sorted((e for e in root.iterdir() if RUN_ID.fullmatch(e.name)), reverse=True)[:limit]:
        run = load(entry.name)
        if run is not None:
            found.append(summary(run))
    return found


def active() -> dict | None:
    for row in runs(limit=5):
        if row["status"] in LIVE:
            return load(row["id"])
    return None


def _serving() -> str | None:
    """The local model Dream has loaded now, or None. Training needs the cards that model is on."""
    try:
        from .local import machx
        return (machx.served_model_id() or "a model") if machx.is_serving(timeout=1.0) else None
    except Exception:
        return None


def _serving_path(rows: list[dict]) -> str | None:
    """Which listed model is the loaded one, or None when that cannot be said for certain."""
    try:
        from .local import machx
        served = machx.served_model_path()
        if served is None:
            return None
        served = Path(served).resolve()
        return next((row["path"] for row in rows if Path(row["path"]).resolve() == served), None)
    except Exception:
        return None


def _stop_engine() -> dict:
    """Dream's own Unload model: asks the engine to stop and waits for it, never forces it, and leaves alone an engine
    Dream did not start."""
    from .desktop.startup import unload as stop_loaded
    return stop_loaded()


def unload(expected) -> dict:
    """Unload the loaded model named by the caller (DREAM-756: his Start training on it). If another model has been
    loaded since, nothing is unloaded."""
    loaded = _serving()
    if not loaded:
        return {"unloaded": False, "model": None}
    if expected != loaded:
        raise ValueError(f"{loaded} is the model loaded now, so nothing was unloaded. Look again and choose.")
    done = _stop_engine()
    if not done.get("stopped"):
        said = str(done.get("message") or f"{loaded} could not be unloaded.").split(" Use `ie stop`")[0]
        raise ValueError(said)
    return {"unloaded": True, "model": loaded}


def status() -> dict:
    command = tool()
    going = active()
    rows = _described(models())
    loaded = _serving()
    return {"available": command is not None, "why": "" if command else NO_TOOL, "models": rows, "recent": recent(),
            "loaded": loaded, "loaded_path": _serving_path(rows) if loaded else None,
            "active": summary(going) if going else None, "runs": runs()}


def _count(value, name: str):
    if value in (None, ""):
        return None
    if type(value) is not int or not 1 <= value <= 10 ** 9:
        raise ValueError(f"{name} has to be a whole number, or left empty.")
    return value


def _out_folder(model_folder: Path, name: str) -> Path:
    """The new model's folder: beside the one it is made from, named after it and the time, and not there yet."""
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "model"
    stamp = time.strftime("%Y%m%d-%H%M")
    out = model_folder.parent / f"{base}-trained-{stamp}"
    extra = 1
    while out.exists():
        extra += 1
        out = model_folder.parent / f"{base}-trained-{stamp}-{extra}"
    return out


def start(settings: dict, unload_first=None) -> dict:
    """Begin a training run. One at a time: a run takes the graphics cards whole. `unload_first` is the name of the
    loaded model he pressed Start on; everything else is checked before that model is touched."""
    command = tool()
    if command is None:
        raise ValueError(NO_TOOL)
    if active() is not None:
        raise ValueError("A training run is already going. Wait for it, or stop it first.")
    model = settings.get("model")
    if not isinstance(model, str) or not model:
        raise ValueError("Choose a model first.")
    chosen = next((row for row in models() if row["path"] == model), None)
    if chosen is None:
        raise ValueError("That model is not one of the models on this computer.")
    data = settings.get("data")
    if not isinstance(data, str) or not data:
        raise ValueError("Choose the training data first.")
    seen = look(data)
    if not seen["ok"]:
        raise ValueError(seen["why"])
    held_out = settings.get("eval") or ""
    if held_out:
        if not isinstance(held_out, str):
            raise ValueError("Choose a held-out data file, or none.")
        checked = look(held_out)
        if not checked["ok"]:
            raise ValueError("The held-out file: " + checked["why"])
    max_steps = _count(settings.get("max_steps"), "Stop after steps")
    max_examples = _count(settings.get("max_examples"), "Use at most examples")
    can = probe(chosen["folder"])
    if not can["supported"]:
        raise ValueError("This model cannot be trained yet: " + can["reason"])
    loaded = _serving()
    if loaded:
        if unload_first != loaded:
            raise ValueError(f"{loaded} is loaded in Dream and is using the graphics cards. Unload it, then start the training.")
        unload(loaded)
    run_id = time.strftime("%Y%m%d-%H%M%S-") + os.urandom(3).hex()
    folder = runs_root() / run_id
    folder.mkdir(parents=True, mode=0o700)
    out = _out_folder(Path(chosen["folder"]), chosen["name"])
    run = {"id": run_id, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "status": "starting", "message": "",
           "model": {"name": chosen["name"], "path": chosen["path"], "folder": chosen["folder"], "arch": can["arch"]},
           "data": seen["path"], "examples": seen["examples"], "eval": held_out, "out": str(out), "tool": command,
           "settings": {"max_steps": max_steps, "max_examples": max_examples}, "last": {}}
    _write(folder / "run.json", run)
    _remember(seen["path"], held_out)
    runner = _spawn([sys.executable, "-m", "dream.train_runs", "run", str(folder)], stdin=subprocess.DEVNULL,
                    stdout=open(folder / "runner.log", "ab"), stderr=subprocess.STDOUT, start_new_session=True,
                    cwd=str(Path(__file__).resolve().parents[1]))
    run["runner_pid"] = runner.pid
    _write(folder / "run.json", run)
    return run


def stop(run_id: str) -> dict | None:
    run = load(run_id)
    if run is None:
        return None
    if run.get("status") in LIVE and run.get("external"):
        _stop_unit(run["external"]["unit"])
        (runs_root() / run_id / "stop-asked").write_text("stop\n")
        run["message"] = "Stopping at the next step…"
        _write(runs_root() / run_id / "run.json", run)
    elif run.get("status") in LIVE:
        (runs_root() / run_id / "stop").write_text("stop\n")           # the watcher sees it within a second
    return run


def _points(path: Path, after: int) -> tuple[list[dict], int]:
    """The metric lines written since byte `after`: whole lines only, numbers only, the known names only."""
    points = []
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, after))
            chunk = handle.read(4 * 1024 * 1024)
    except OSError:
        return [], after
    end = chunk.rfind(b"\n")
    if end < 0:
        return [], after
    for raw in chunk[:end].splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict) or type(row.get("step")) is not int:
            continue
        point = {key: row[key] for key in METRICS
                 if isinstance(row.get(key), (int, float)) and not isinstance(row.get(key), bool) and row[key] == row[key]}
        if len(point) > 1:
            points.append(point)
    return points, after + end + 1


def _cards() -> list[dict]:
    """The graphics cards as their sensors read now (DREAM-753): reading only, at most once in three seconds."""
    global _cards_sampler, _cards_read
    with _CARDS_LOCK:
        now = time.monotonic()
        if _cards_read[0] and now - _cards_read[0] < 3.0:
            return _cards_read[1]
        try:
            if _cards_sampler is None:
                from .telemetry import GpuSampler
                _cards_sampler = GpuSampler()
                _cards_sampler.sample_once()
            rows = [{"name": device.name, "util": device.util_pct, "used_gb": round(device.vram_used_mib / 1024, 1) if device.vram_used_mib is not None else None,
                     "total_gb": round(device.vram_total_mib / 1024, 1) if device.vram_total_mib else None,
                     "temp_c": device.temp_c, "power_w": device.power_w}
                    for device in _cards_sampler.sample_once().devices if not device.integrated]
        except Exception:
            rows = []
        _cards_read = (now, rows)
        return rows


# DREAM-757: what the left column of Lucid Dream tells while a run goes. Each file is read from where the page last read,
# whole lines only; a line still being written waits for the next read. The page keeps what it was given.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-Za-z]")
ATTEMPT_KEYS = ("type", "step", "phase", "task_id", "family", "attempt", "of", "reward", "reason", "finish_reason", "tokens",
                "content", "reasoning", "advantage", "mean_reward", "groups_used", "groups", "cut_off", "heldout_pass",
                "heldout_step", "seconds", "t")


def _offset(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _lines_since(path: Path | None, after: int) -> tuple[list[str], int]:
    """The whole lines written to `path` since byte `after`, and the byte they end at."""
    if path is None:
        return [], after
    try:
        size = path.stat().st_size
    except OSError:
        return [], after
    if after > size:                                         # the file was started again
        after = 0
    data = b""
    try:
        with open(path, "rb") as handle:
            handle.seek(after)
            while True:
                piece = handle.read(1 << 20)
                if not piece:
                    break
                data += piece
                if b"\n" in piece:
                    break
    except OSError:
        return [], after
    end = data.rfind(b"\n")
    if end < 0:
        return [], after
    return data[:end].decode("utf-8", "replace").split("\n"), after + end + 1      # not splitlines: a \r is not a new line


def _shown(raw: str) -> str:
    """A printed line as a person saw it: a progress bar redrawn with carriage returns is its last drawing; no colour codes."""
    drawn = [part for part in raw.split("\r") if part.strip()]
    return _ANSI.sub("", drawn[-1]).rstrip() if drawn else ""


def _output(run: dict, folder: Path, out_after: int, err_after: int) -> dict:
    """What the trainer has printed since the page last read: its output, then its error output."""
    outside = run.get("external") or {}
    out_path = Path(outside["out"]) if outside.get("out") else None if outside else folder / "trainer.log"
    err_path = Path(outside["err"]) if outside.get("err") else None if outside else folder / "trainer.err"
    out_rows, out_after = _lines_since(out_path, out_after)
    err_rows, err_after = _lines_since(err_path, err_after)
    lines = [line for line in map(_shown, out_rows + err_rows) if line]
    return {"lines": lines, "out_after": out_after, "err_after": err_after}


def _attempts(run: dict, folder: Path, after: int) -> dict:
    """A reinforcement run's attempts, steps and phases since the page last read (attempts.jsonl beside the metrics)."""
    outside = run.get("external") or {}
    beside = Path(outside["metrics"]).parent if outside.get("metrics") else folder
    rows, after = _lines_since(beside / "attempts.jsonl", after)
    kept = []
    for raw in rows:
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("type") in ("attempt", "step", "phase"):
            kept.append({key: row[key] for key in ATTEMPT_KEYS
                         if key in row and (row[key] is None or isinstance(row[key], (str, int, float)))})
    return {"rows": kept, "after": after}


def live(run_id: str, after=0, out_after=None, err_after=None, attempts_after=None) -> dict | None:
    """A run as it stands, and the numbers written since `after` (the place the page read up to last time). Asked with
    the other places too, also what the trainer printed and the attempts it scored since then (DREAM-757)."""
    run = load(run_id)
    if run is None:
        return None
    after = _offset(after)
    points, upto = _points(runs_root() / run_id / "metrics.jsonl", after)
    if run.get("external") and points:
        run["last"] = points[-1]
    if len(points) > 2000:                                   # a page catching up is given the shape, not every step
        stride = len(points) // 1000 + 1
        points = points[::stride] + points[-1:]
    try:
        quiet = round(max(0.0, time.time() - (runs_root() / run_id / "metrics.jsonl").stat().st_mtime), 1)
    except OSError:
        quiet = None
    said = {"run": summary(run), "points": points, "after": upto, "quiet_seconds": quiet,
            "cards": _cards() if run.get("status") in LIVE else []}
    folder = runs_root() / run_id
    if out_after is not None or err_after is not None:
        said["output"] = _output(run, folder, _offset(out_after), _offset(err_after))
    if attempts_after is not None:
        said["attempts"] = _attempts(run, folder, _offset(attempts_after))
    return said


def _last_line(path: Path) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 8192))
            lines = [line for line in handle.read().decode("utf-8", "replace").splitlines() if line.strip()]
    except OSError:
        return ""
    return " ".join(lines[-1].split())[:400] if lines else ""


def _end(process) -> None:
    """Ask the trainer to stop at its next step (it keeps its last checkpoint); only if it will not go, end it."""
    for sig, patience in ((signal.SIGTERM, 300), (signal.SIGKILL, 10)):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=patience)
            return
        except subprocess.TimeoutExpired:
            continue


def _run(folder: Path) -> None:
    """The watcher of one run: start the engine's trainer, keep the run's record current, and write how it ended."""
    path = folder / "run.json"
    run = _read(path)
    if run is None:
        return
    metrics, errors = folder / "metrics.jsonl", folder / "trainer.err"
    args = [*_command(run["tool"]), "--model", run["model"]["folder"], "--data", run["data"], "--out", run["out"],
            "--metrics", str(metrics)]
    if run.get("eval"):
        args += ["--eval", run["eval"]]
    for flag, key in (("--max-steps", "max_steps"), ("--max-examples", "max_examples")):
        if run["settings"].get(key):
            args += [flag, str(run["settings"][key])]
    began = time.monotonic()
    try:
        process = _spawn(args, stdin=subprocess.DEVNULL, stdout=open(folder / "trainer.log", "ab"),
                         stderr=open(errors, "ab"), start_new_session=True, env=_tool_env())
    except OSError as exc:
        run.update(status="failed", message=f"The engine's training command could not be started ({type(exc).__name__}).")
        _write(path, run)
        return
    run.update(status="running", trainer_pid=process.pid, command=args)
    _write(path, run)
    after, stopped = 0, False
    while process.poll() is None:
        time.sleep(1.0)
        points, after = _points(metrics, after)
        if points:
            run["last"] = points[-1]
            run["seconds"] = round(time.monotonic() - began)
            _write(path, run)
        if not stopped and (folder / "stop").exists():
            stopped = True
            run["message"] = "Stopping at the next step…"
            _write(path, run)
            _end(process)
    points, after = _points(metrics, after)
    if points:
        run["last"] = points[-1]
    run["seconds"] = round(time.monotonic() - began)
    made = Path(run["out"]).is_dir()
    if stopped:
        run.update(status="stopped", message="Stopped. " + ("What it had learned so far is in the new model's folder."
                                                             if made else "No new model was made."))
    elif process.returncode == 0 and made:
        run.update(status="finished", message="")
    elif process.returncode == 0:
        run.update(status="failed", message="The training said it finished, but the new model's folder is not there.")
    else:
        why = _last_line(errors) or f"the training command ended with code {process.returncode}"
        run.update(status="failed", message="The training did not finish: " + why)
    _write(path, run)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 2 and args[0] == "run":
        folder = Path(args[1])
        try:
            _run(folder)
        except Exception as exc:
            run = _read(folder / "run.json") or {}
            run.update(status="failed", message=f"The training stopped on an error in Dream: {type(exc).__name__}.")
            _write(folder / "run.json", run)
            raise
        return 0
    if args[:1] == ["attach"]:
        import argparse
        parser = argparse.ArgumentParser(prog="python -m dream.train_runs attach",
                                         description="Show a training run that is already going, started as a user service, in the Train tab.")
        for flag in ("--unit", "--metrics", "--model", "--data", "--out"):
            parser.add_argument(flag, required=True)
        parser.add_argument("--eval", default="")
        parser.add_argument("--err", default="")
        parser.add_argument("--max-steps", type=int)
        given = parser.parse_args(args[1:])
        try:
            run = attach(given.unit, given.metrics, given.model, given.data, given.out, given.eval, given.max_steps, given.err)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        print(run["id"])
        return 0
    print("usage: python -m dream.train_runs run <run folder>  |  attach --unit U --metrics F --model D --data F --out D", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
