"""DeepSWE through real Dream, started and watched from the Evaluations tab (DREAM-717).

DeepSWE is a benchmark of real repository tasks; each runs in a container of its own, driven by its runner, Pier.
Dream is the agent inside the container (scripts/deepswe/dream_pier_agent.py starts `python -m dream.task_run` there),
talking to the model served on this computer. This module is the part outside the containers:

  - a run is a folder under the benchmark's jobs folder, `dream-<run id>`: `run.json` (what the tab shows), one Pier
    job folder per task, the logs. The tasks run ONE AT A TIME, each by its own `pier run`, in a process of its own
    (`python -m dream.deepswe_eval run <folder>`) so a run outlives the page and the window;
  - what a task's session is doing is read from the live lines Dream writes inside the container into the trial's
    log folder, which the container shares with this computer: the same lines the coding quiz writes, so the agent
    list shows a task exactly as it shows a quiz problem;
  - whether a task passed is Pier's own verdict (the trial's verifier), never Dream's opinion.

Where the benchmark is: DREAM_DEEPSWE_HOME, else "home" in data/deepswe.json: a folder holding `deep-swe/tasks` and
`jobs`. Nothing here starts a model or a container by itself: a run begins only on the owner's Run."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from . import config
from .quiz_eval import LIVE_CHUNK, LIVE_FILE, RUN_ID, SPEED_KEYS, _alive, _read, _write

TASK_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,120}")
LIVE = ("starting", "running")
ENDED = ("passed", "failed", "error", "stopped")          # a task that has its outcome
GOING = ("preparing", "running", "paused", "checking")
CHECKOUT = Path(__file__).resolve().parents[1]
ENGINE_URL = "http://172.17.0.1/v1"                        # the engine as a task container reaches it (Docker's bridge)
AGENT = "dream_pier_agent:DreamAgent"
# DREAM-718: the benchmark's published sampling (the model's card and the published run of this benchmark), in full.
SAMPLING = {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0, "repeat_penalty": 1.0,
            "presence_penalty": 0.0, "frequency_penalty": 0.0, "thinking": True}
EFFORTS = ("xhigh", "high", "medium", "low")              # DREAM-723: the local model's levels; the first is the published runs'
ROOM_GB = 12                                               # less than this free where Docker keeps its images: the run stops
FULL_CONTEXT = 200000                                      # below this a task has less room than the benchmark assumes
_SHAPE = {"at": -1e9, "value": None}
_spawn = subprocess.Popen                                  # the processes this module starts (a test stands in here)
_LISTED = {"key": None, "rows": []}


def _settings() -> dict:
    return _read(Path(config.DATA_DIR) / "deepswe.json") or {}


def home() -> Path | None:
    chosen = os.environ.get("DREAM_DEEPSWE_HOME") or _settings().get("home")
    if not isinstance(chosen, str) or not chosen:
        return None
    folder = Path(chosen).expanduser()
    return folder if (folder / "deep-swe" / "tasks").is_dir() else None


def engine_url() -> str:
    chosen = os.environ.get("DREAM_DEEPSWE_ENGINE_URL") or _settings().get("engine_url")
    return chosen.rstrip("/") if isinstance(chosen, str) and chosen.startswith("http") else ENGINE_URL


def pier() -> str | None:
    found = shutil.which("pier")
    if found:
        return found
    usual = Path.home() / ".local" / "bin" / "pier"
    return str(usual) if usual.is_file() else None


def runs_root() -> Path | None:
    base = home()
    return None if base is None else base / "jobs"


def _folder(run_id) -> Path | None:
    root = runs_root()
    if root is None or not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        return None
    return root / f"dream-{run_id}"


def tasks() -> list[dict]:
    """Every task of the benchmark: its name and its language. Read once, and again when the folder changes."""
    base = home()
    if base is None:
        return []
    folder = base / "deep-swe" / "tasks"
    try:
        key = (str(folder), folder.stat().st_mtime_ns)
    except OSError:
        return []
    if _LISTED["key"] != key:
        rows = []
        for entry in sorted(folder.iterdir()):
            if not TASK_ID.fullmatch(entry.name) or not (entry / "task.toml").is_file():
                continue
            language = ""
            try:
                found = re.search(r'^language\s*=\s*"([^"\n]{1,40})"', (entry / "task.toml").read_text(), re.M)
                language = found.group(1) if found else ""
            except OSError:
                pass
            rows.append({"id": entry.name, "language": language})
        _LISTED.update(key=key, rows=rows)
    return [dict(row) for row in _LISTED["rows"]]


def trio(rows: list[dict]) -> list[str]:
    """Three tasks for a first look: one each of Python, Go and TypeScript."""
    chosen = []
    for language, preferred in (("python", "vulture-persistent-analysis-cache"), ("go", None), ("typescript", None)):
        mine = [row["id"] for row in rows if row["language"] == language]
        if preferred in mine:
            chosen.append(preferred)
        elif mine:
            chosen.append(mine[0])
    return chosen


def _speeds(used) -> dict:
    """A session's speeds from its result, when it has them: numbers only."""
    return {key: used[key] for key in SPEED_KEYS
            if isinstance(used, dict) and isinstance(used.get(key), (int, float))}


def _with_speeds(folder: Path, run: dict) -> dict:
    """DREAM-724: a task's tok/s and prefill, read from its session's result when the run's own record lacks them:
    a runner started before this did not copy them, and its run is still shown. Read once per finished task."""
    for row in run.get("tasks") or []:
        if "gen_seconds" in row or "prefill_seconds" in row or row.get("state") in ("waiting", "preparing", "running", "paused"):
            continue
        key = (str(folder), row.get("id"))
        found = _SPEEDS.get(key)
        if found is None:
            trial = _trial(folder, row["id"]) if isinstance(row.get("id"), str) else None
            used = _read(trial / "agent" / "dream" / "result.json") if trial is not None else None
            found = _speeds(used)
            if used is not None or row.get("state") in ENDED:
                _SPEEDS[key] = found
        row.update(found)
    return run


_SPEEDS: dict = {}


def load(run_id: str) -> dict | None:
    folder = _folder(run_id)
    run = _read(folder / "run.json") if folder is not None else None
    if run is None:
        return None
    try:
        _with_speeds(folder, run)
    except Exception:                                        # a display figure must never cost the run its page
        pass
    if run.get("status") in LIVE and not _alive(run.get("runner_pid")):
        # The runner is gone without finishing (the computer restarted, or it was killed): say so, change nothing.
        run = {**run, "status": "stopped", "message": "This run was cut off before it finished."}
    return run


def summary(run: dict) -> dict:
    rows = run.get("tasks") or []
    return {"id": run.get("id"), "created": run.get("created"), "status": run.get("status"),
            "message": run.get("message", ""), "model": (run.get("settings") or {}).get("model"),
            "effort": (run.get("settings") or {}).get("effort"),
            "passed": sum(row.get("pass") is True for row in rows), "of": len(rows),
            "ran": sum(row.get("state") in ("passed", "failed") for row in rows),
            "finished": sum(row.get("state") in ENDED for row in rows),
            "input_tokens": sum(row.get("input_tokens") or 0 for row in rows),
            "output_tokens": sum(row.get("output_tokens") or 0 for row in rows),
            **_average(rows),
            "seconds": run.get("seconds")}


def _average(rows: list) -> dict:
    """DREAM-724: a run's speeds: all the tokens over all the time, not the mean of its tasks' speeds."""
    def total(key):
        return sum(row.get(key) or 0 for row in rows if isinstance(row.get(key), (int, float)))
    out = {}
    if total("gen_seconds") > 0:
        out["gen_tps"] = round(total("gen_tokens") / total("gen_seconds"), 1)
    if total("prefill_seconds") > 0:
        out["prefill_tps"] = round(total("prefill_tokens") / total("prefill_seconds"))
    return out


def runs(limit: int = 30) -> list[dict]:
    root = runs_root()
    if root is None or not root.is_dir():
        return []
    names = sorted((e.name[6:] for e in root.iterdir() if e.name.startswith("dream-") and RUN_ID.fullmatch(e.name[6:])),
                   reverse=True)
    found = []
    for name in names[:limit]:
        run = load(name)
        if run is not None:
            found.append(summary(run))
    return found


def active() -> dict | None:
    for row in runs(limit=5):
        if row["status"] in LIVE:
            return load(row["id"])
    return None


def standing() -> dict:
    """Each task's latest result that counts, over every run: {task: True | False}. A result counts when the task
    was checked after its session ran to its own end; one whose session broke off, or that was stopped, does not."""
    root = runs_root()
    found: dict[str, bool] = {}
    if root is None or not root.is_dir():
        return found
    names = sorted(e.name for e in root.iterdir() if e.name.startswith("dream-") and RUN_ID.fullmatch(e.name[6:]))
    for name in names:                                         # oldest first: a later run's result replaces an earlier
        run = _read(root / name / "run.json") or {}
        for row in run.get("tasks") or []:
            if (row.get("state") in ("passed", "failed") and isinstance(row.get("pass"), bool)
                    and row.get("session") in ("finished", "time_limit") and isinstance(row.get("id"), str)):
                found[row["id"]] = row["pass"]
    return found


def _reachable(url: str) -> bool:
    """Is the engine answering at the address the containers use? Asked directly, never through a proxy."""
    try:
        with build_opener(ProxyHandler({})).open(url + "/models", timeout=3) as answer:
            return answer.status == 200
    except Exception:
        return False


def _served_model() -> str:
    try:
        from .local import machx
        return machx.served_model_id() or ""
    except Exception:
        return ""


def served_shape() -> dict | None:
    """How the local model is loaded, as it says itself: its lanes and the context one request gets. Asked at most
    every ten seconds."""
    if time.monotonic() - _SHAPE["at"] < 10:
        return _SHAPE["value"]
    value = None
    try:
        from .local.machx import HOST, PORT
        with build_opener(ProxyHandler({})).open(f"http://{HOST}:{PORT}/props", timeout=3) as reply:
            props = json.loads(reply.read(65536) or b"{}")
        lanes = props.get("total_slots") if type(props.get("total_slots")) is int else None
        whole = (props.get("default_generation_settings") or {}).get("n_ctx")
        each = props.get("slot_ctx") if type(props.get("slot_ctx")) is int and props.get("slot_ctx") > 0 else None
        if each is None and type(whole) is int:
            each = whole if not lanes or lanes == 1 else whole // lanes
        value = {"lanes": lanes, "context": each}
    except Exception:
        value = None
    _SHAPE.update(at=time.monotonic(), value=value)
    return value


def status() -> dict:
    """What the tab shows when it opens: whether the benchmark is here, its tasks, the model that would be measured,
    a run in progress, past runs, and the latest finished run in full."""
    base, rows = home(), tasks()
    why = ""
    if base is None:
        why = "The DeepSWE benchmark is not set up on this computer."
    elif pier() is None:
        why = "Pier, the program that runs the DeepSWE tasks, is not installed on this computer."
    elif not rows:
        why = "The DeepSWE tasks could not be read."
    past = runs()
    latest = next((load(row["id"]) for row in past if row["status"] in ("done", "stopped") and row["of"]), None)
    model = _served_model()
    stands = standing()
    known = {row["id"] for row in rows}
    stands = {name: passed for name, passed in stands.items() if name in known}
    return {"available": not why, "why": why, "tasks": rows, "trio": trio(rows), "model": model,
            # DREAM-722: over every run: what is done, what passed, and the tasks still to run (or to run again)
            "overall": {"done": len(stands), "passed": sum(stands.values()), "of": len(rows)},
            "remaining": [row["id"] for row in rows if row["id"] not in stands],
            "served": served_shape() if model else None, "full_context": FULL_CONTEXT, "sampling": dict(SAMPLING),
            "efforts": list(EFFORTS),
            "active": active(), "runs": past, "latest": latest}


def start(settings: dict) -> dict:
    """Begin a run. One at a time, and its tasks one at a time: they all ask the one local model."""
    base, program = home(), pier()
    if base is None or program is None:
        raise ValueError(status()["why"] or "The DeepSWE benchmark is not set up on this computer.")
    if active() is not None:
        raise ValueError("A DeepSWE run is already going. Wait for it, or stop it first.")
    known = {row["id"]: row for row in tasks()}
    wanted = settings.get("tasks")
    if not isinstance(wanted, list) or not wanted or any(not isinstance(name, str) for name in wanted):
        raise ValueError("Choose at least one task.")
    if not set(wanted) <= set(known) or len(set(wanted)) != len(wanted):
        raise ValueError("One of the chosen tasks is not in the benchmark.")
    model = settings.get("model") or _served_model()
    if not isinstance(model, str) or not model:
        raise ValueError("No local model is being served. Load a model first.")
    address = engine_url()
    if not _reachable(address):
        raise ValueError("The task containers reach your model through a small forwarding container, and it is not "
                         "answering. It does not come back by itself after a restart of the computer; it has to be "
                         "started again before a run.")
    effort = settings.get("effort", EFFORTS[0])
    if effort not in EFFORTS:
        raise ValueError("The thinking effort must be one of: " + ", ".join(EFFORTS) + ".")
    sampling = {**SAMPLING, **{key: settings[key] for key in SAMPLING if key in settings}}
    for key, low, high in (("temperature", 0, 2), ("top_p", 0, 1), ("top_k", 0, 1024), ("min_p", 0, 1),
                           ("repeat_penalty", 0, 10), ("presence_penalty", -2, 2), ("frequency_penalty", -2, 2)):
        value = sampling[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(f"The setting {key} must be between {low} and {high}.")
    run_id = time.strftime("%Y%m%d-%H%M%S-") + os.urandom(3).hex()
    folder = _folder(run_id)
    folder.mkdir(parents=True)
    run = {"id": run_id, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "status": "starting", "message": "",
           "settings": {"provider": "machx", "model": model, "engine_url": address,
                        **{key: (bool(value) if key == "thinking" else int(value) if key == "top_k" else float(value))
                           for key, value in sampling.items()},
                        "effort": effort,
                        "keep_images": bool(settings.get("keep_images", _settings().get("keep_images", False))),
                        "served": served_shape()},
           "tasks": [{"id": name, "language": known[name]["language"], "state": "waiting"} for name in wanted]}
    _write(folder / "run.json", run)
    runner = _spawn([sys.executable, "-m", "dream.deepswe_eval", "run", str(folder)], stdin=subprocess.DEVNULL,
                    stdout=open(folder / "runner.log", "ab"), stderr=subprocess.STDOUT, start_new_session=True,
                    cwd=str(CHECKOUT))
    run["runner_pid"] = runner.pid
    _write(folder / "run.json", run)
    return run


def stop(run_id: str) -> dict | None:
    run, folder = load(run_id), _folder(run_id)
    if run is None:
        return None
    if run.get("status") in LIVE:
        (folder / "stop").write_text("stop\n")               # the runner sees it within a second
    return run


def _trial(folder: Path, task: str) -> Path | None:
    """The folder Pier made for this task's one trial: `<task, shortened>__<letters>` inside the task's job folder."""
    job = folder / task
    try:
        found = sorted(entry for entry in job.iterdir() if entry.is_dir() and "__" in entry.name)
    except OSError:
        return None
    return found[-1] if found else None


def control(run_id: str, task: str, action: str) -> dict | None:
    """Pause, resume or stop ONE task that is working. Pause takes effect between requests; stop ends its session
    within a second, and what it had committed is still checked."""
    run, folder = load(run_id), _folder(run_id)
    if run is None or not isinstance(task, str) or not TASK_ID.fullmatch(task):
        return None
    row = next((r for r in run.get("tasks") or [] if r.get("id") == task), None)
    if row is None:
        return None
    if run.get("status") not in LIVE or row.get("state") not in ("running", "paused"):
        raise ValueError("That task is not working right now.")
    if action not in ("pause", "resume", "stop"):
        raise ValueError("That request was not understood.")
    trial = _trial(folder, task)
    if trial is None:
        raise ValueError("That task is not working right now.")
    orders = trial / "agent" / "dream-control"
    try:
        orders.mkdir(exist_ok=True)
        if action == "resume":
            (orders / "pause").unlink(missing_ok=True)
        else:
            (orders / action).write_text(action + "\n")
    except OSError:
        raise ValueError("That task's container could not be reached from here.") from None
    return {"id": run_id, "task": task, "action": action}


def transcript(run_id: str, task: str) -> dict | None:
    folder = _folder(run_id)
    if folder is None or not folder.is_dir() or not isinstance(task, str) or not TASK_ID.fullmatch(task):
        return None
    trial = _trial(folder, task)
    return _read(trial / "agent" / "dream" / "session.json") if trial is not None else None


def _verdict(row: dict) -> dict:
    state = row.get("state")
    tests = " · ".join(text for text in (
        f"{row['f2p_passed']} of {row['f2p_total']} new tests pass" if row.get("f2p_total") else "",
        f"{row['p2p_passed']} of {row['p2p_total']} existing tests still pass" if row.get("p2p_total") else "") if text)
    if state == "passed":
        return {"kind": "status", "status": "completed", "text": "Passed" + (" · " + tests if tests else "")}
    if state == "failed":
        return {"kind": "status", "status": "failed", "text": "Did not pass" + (" · " + tests if tests else "")}
    if state == "stopped":
        return {"kind": "status", "status": "interrupted", "text": "Stopped before it was checked."}
    return {"kind": "status", "status": "failed", "text": "The task could not be run: " + str(row.get("detail") or "no reason given")[:300]}


def live(run_id: str, after="") -> dict | None:
    """The run's live lines from a place on, and where to ask from next. The place is `<task number>.<position in that
    task's live file>`: the tasks run one after another, so their lines are read one file after another. A session
    that ended is shown as waiting to be checked; the line after its last says what the check found."""
    run, folder = load(run_id), _folder(run_id)
    if run is None:
        return None
    rows = run.get("tasks") or []
    found = re.fullmatch(r"(\d{1,6})\.(\d{1,15})", after if isinstance(after, str) else "")
    index, offset = (int(found.group(1)), int(found.group(2))) if found else (0, 0)
    events, going, read = [], run.get("status") in LIVE, 0
    while index < len(rows) and read < LIVE_CHUNK:
        row = rows[index]
        trial = _trial(folder, row["id"]) if row.get("state") != "waiting" else None
        block = b""
        if trial is not None:
            try:
                with open(trial / "agent" / "dream" / LIVE_FILE, "rb") as handle:
                    if offset > os.fstat(handle.fileno()).st_size:
                        offset = 0
                    handle.seek(offset)
                    block = handle.read(LIVE_CHUNK)
            except OSError:
                block = b""
        end = block.rfind(b"\n")
        if end >= 0:
            for line in block[:end].split(b"\n"):
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("kind") == "status" and event.get("status") == "completed":
                    event = {**event, "status": "unknown", "text": str(event.get("text") or "Finished") + " · waiting to be checked"}
                events.append({**event, "p": row["id"]})
            offset += end + 1
            read += end + 1
        elif len(block) == LIVE_CHUNK:
            offset += len(block)                             # one line longer than a whole read: never produced; skipped
        if len(block) == LIVE_CHUNK:
            break                                            # more of this task's file is waiting: next time
        if row.get("state") in ENDED:
            if trial is not None or row.get("state") != "stopped":
                events.append({"p": row["id"], "at": int(time.time() * 1000), **_verdict(row)})
        elif going:
            break                                            # this task is still to come or still working: wait here
        index, offset = index + 1, 0
    return {"run": run_id, "status": run.get("status"), "model": (run.get("settings") or {}).get("model"),
            "events": events, "next": f"{index}.{offset}"}


# --- the runner: a process of its own, one task after another ------------------------------------------------------

def _look(folder: Path, row: dict) -> dict:
    """What can be read about a task while and after its trial: where it is, and what its session used."""
    seen = {}
    trial = _trial(folder, row["id"])
    if trial is None:
        return seen
    seen["trial"] = trial.name
    record = trial / "agent" / "dream"
    used = _read(record / "result.json")
    if used is not None:
        for key in ("tool_calls", "failed_tool_calls", "wrong_calls", "nonzero_exits", "recovered_calls", "requests",
                    "input_tokens", "cached_tokens", "output_tokens", "peak_prompt_tokens"):
            if type(used.get(key)) is int:
                seen[key] = used[key]
        seen.update(_speeds(used))                           # DREAM-724
        seen["session"] = used.get("ended")
        if used.get("error"):
            seen["session_error"] = str(used["error"])[:300]
        seen["state"] = "checking"
    elif (record / LIVE_FILE).is_file():
        seen["state"] = "running"
        try:
            with open(record / LIVE_FILE, "rb") as handle:
                handle.seek(max(0, os.fstat(handle.fileno()).st_size - 4000))
                tail = handle.read().decode("utf-8", "replace")
            last = [m for m in re.finditer(r'"kind": "status", "status": "(\w+)"', tail)]
            if last and last[-1].group(1) == "paused":
                seen["state"] = "paused"
        except OSError:
            pass
    done = _read(trial / "result.json")
    if done is not None and done.get("finished_at"):
        rewards = ((done.get("verifier_result") or {}).get("rewards") or {}) if isinstance(done.get("verifier_result"), dict) else {}
        problem = done.get("exception_info") if isinstance(done.get("exception_info"), dict) else None
        for key in ("f2p_passed", "f2p_total", "p2p_passed", "p2p_total"):
            if isinstance(rewards.get(key), (int, float)):
                seen[key] = int(rewards[key])
        if isinstance(rewards.get("reward"), (int, float)):
            seen["reward"] = rewards["reward"]
            seen["pass"] = rewards["reward"] == 1
            seen["state"] = "passed" if seen["pass"] else "failed"
        else:
            seen["state"] = "error"
        if problem:
            seen["detail"] = " · ".join(str(problem.get(key))[:300] for key in ("exception_type", "exception_message") if problem.get(key))
    return seen


def _task_image(base: Path, task: str) -> str | None:
    """The base image a task names for itself in its task.toml: one per task, pulled for it alone."""
    try:
        found = re.search(r'^docker_image\s*=\s*"([^"\s]{1,300})"', (base / "deep-swe" / "tasks" / task / "task.toml").read_text(), re.M)
    except OSError:
        return None
    return found.group(1) if found else None


def clean_images(base: Path, folder: Path, task: str) -> list[str]:
    """Remove the container images ONE finished task left: the two Pier built for its trial (named after the
    trial) and the task's own base image. By exact name, never forced: an image in use stays, and nothing that is
    not this task's is named. Returns the names that were removed."""
    names = []
    job = folder / task
    try:
        trials = [entry.name for entry in job.iterdir() if entry.is_dir() and "__" in entry.name]
    except OSError:
        trials = []
    for trial in trials:
        names += [f"{trial.lower()}-main", f"{trial.lower()}-pier-egress-proxy"]
    image = _task_image(base, task)
    if image:
        names.append(image)
    removed = []
    for name in names:
        try:
            done = subprocess.run(["docker", "rmi", name], capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            removed.append(name)
    return removed


def room_gb() -> float | None:
    """Free space, in GB, on the drive where Docker keeps its images; None when it cannot be told."""
    place = "/"
    try:
        asked = subprocess.run(["docker", "info", "--format", "{{.DockerRootDir}}"], capture_output=True, text=True, timeout=20)
        if asked.returncode == 0 and asked.stdout.strip().startswith("/"):
            place = asked.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    probe = Path(place)
    while True:
        try:
            return shutil.disk_usage(probe).free / 1e9
        except OSError:
            if probe.parent == probe:
                return None
            probe = probe.parent


def _end_group(process, patience: float = 90.0) -> None:
    """Ask Pier to stop as Ctrl-C would, so it takes its containers down; insist only if it does not."""
    for sig, wait in ((signal.SIGINT, patience), (signal.SIGTERM, 20.0), (signal.SIGKILL, 5.0)):
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, sig)
        except OSError:
            return
        try:
            process.wait(wait)
        except subprocess.TimeoutExpired:
            continue


def _run(folder: Path) -> None:
    run = _read(folder / "run.json")
    if run is None:
        return
    began = time.monotonic()
    settings, rows = run["settings"], run["tasks"]

    def save(**changes) -> None:
        run.update(changes, seconds=round(time.monotonic() - began))
        _write(folder / "run.json", run)

    def halted() -> bool:
        return (folder / "stop").exists()

    base, program = home(), pier()
    if base is None or program is None:
        return save(status="failed", message="The DeepSWE benchmark or Pier is no longer where it was.")
    save(status="starting", message="Getting Dream ready for the containers…")
    built = subprocess.run([sys.executable, str(CHECKOUT / "scripts" / "deepswe" / "build_bundle.py"), "--if-stale"],
                           capture_output=True, text=True)
    if built.returncode:
        (folder / "bundle.log").write_text(built.stdout + built.stderr)
        return save(status="failed", message="Dream could not be packed for the containers. The reason is in the run's bundle.log.")
    save(status="running", message="")
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [
        str(CHECKOUT / "scripts" / "deepswe"), os.environ.get("PYTHONPATH")]))}
    full = ""
    for row in rows:
        if halted():
            break
        free = room_gb()
        if free is not None and free < ROOM_GB:
            full = (f"Stopped: only {free:.0f} GB is free on the drive Docker uses, and a task needs several. "
                    "Nothing was lost; free some space and run the remaining tasks.")
            break
        row.update(state="preparing", started_at=time.time())
        save()
        command = [program, "run", "-p", str(base / "deep-swe" / "tasks" / row["id"]), "--agent-import-path", AGENT,
                   "--env", "docker", "-n", "1", "-o", str(folder), "--job-name", row["id"], "-y", "-q",
                   "-m", f"machx/{settings['model']}", "--ak", f"engine_url={settings['engine_url']}",
                   "--ak", f"thinking={'true' if settings.get('thinking', True) else 'false'}"]
        if settings.get("effort") in EFFORTS:               # a run recorded before DREAM-723 sent none: it stays so
            command += ["--ak", f"effort={settings['effort']}"]
        for key in ("temperature", "top_p", "top_k", "min_p", "repeat_penalty", "presence_penalty", "frequency_penalty"):
            command += ["--ak", f"{key}={settings.get(key, SAMPLING[key])}"]
        with open(folder / f"{row['id']}.pier.log", "ab") as log:
            process = _spawn(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, cwd=str(base), env=environment)
            cut = False
            while process.poll() is None:
                time.sleep(1.0)
                if halted() and not cut:
                    cut = True
                    _end_group(process)
                    break
                seen = _look(folder, row)
                if any(row.get(key) != value for key, value in seen.items()):
                    row.update(seen)
                    save()
        row.update(_look(folder, row))
        row["seconds"] = round(time.time() - row.get("started_at", time.time()))
        if row.get("state") not in ("passed", "failed"):
            if cut:
                row["state"] = "stopped"
            else:
                row["state"] = "error"
                row.setdefault("detail", f"Pier ended without a result for this task (its log: {row['id']}.pier.log).")
        if not settings.get("keep_images"):
            row["images_removed"] = len(clean_images(base, folder, row["id"]))      # DREAM-721: room for the next task
        save()
    cut = halted() or bool(full)
    for row in rows:
        if row.get("state") == "waiting":
            row["state"] = "stopped"
    scored = [row for row in rows if row.get("state") in ("passed", "failed")]
    save(status="stopped" if cut else "done",
         message=full or (f"Stopped after {len(scored)} of {len(rows)} tasks were checked." if cut else ""))


def main(argv=None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) == 2 and arguments[0] == "run":
        folder = Path(arguments[1])
        # Asked to end (the computer is shutting down): the same as Stop, so the task working is taken down cleanly.
        signal.signal(signal.SIGTERM, lambda *_: (folder / "stop").write_text("stop\n"))
        _run(folder)
        return 0
    if len(arguments) == 2 and arguments[0] == "clean":         # a run that has ended: remove its tasks' images
        folder, base = Path(arguments[1]), home()
        run = _read(folder / "run.json")
        if run is None or base is None or run.get("status") in LIVE and _alive(run.get("runner_pid")):
            print("That is not a run that has ended.", file=sys.stderr)
            return 2
        for row in run.get("tasks") or []:
            for name in clean_images(base, folder, row["id"]):
                print("removed", name)
        return 0
    print("usage: python -m dream.deepswe_eval run|clean <run folder>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
