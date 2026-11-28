"""The coding quiz, run through real Dream and graded by the engine's own grader (DREAM-697, the owner, 2026-11-21).

Each problem gets one fresh Dream session in its own process: its own empty Dream root (no memory, no notes, no
earlier conversation), the problem's kit folder as its workspace, the kit's prompt as the first message. Dream works
until it ends its turn; if it ends on a question it is told once to use its best judgment and finish. There is no
step limit beyond Dream's own: a wall-clock stop per problem is the only extra limit, and it is recorded when it fires.

Dream never sees the hidden tests or the answers. They stay in the engine's repository; this module only asks the
engine's `quiz.py` to write a kit (tasks and starting files) and, afterwards, to grade what Dream left there.

    start(settings)        -> the new run's record; a detached runner process does the work
    python -m dream.quiz_eval run <run folder>           the runner
    python -m dream.quiz_eval problem <run folder> <id>  one problem's session
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from . import config

RUN_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")
PROBLEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
LIVE = ("starting", "running", "grading")
FINISH = "Proceed with your best judgment and finish."
EXITED = re.compile(r"\(exit -?\d+\)")               # how run_bash begins the result of a command that exited non-zero
HIDDEN = re.compile(r"^(test_hidden|reference_tests|mutants)", re.I)       # never allowed in a kit folder
TOOL_ENV = "DREAM_QUIZ_PY"
_spawn = subprocess.Popen          # the two processes this module starts (a test stands in for them here)


def runs_root() -> Path:
    return Path(config.DATA_DIR) / "quiz-runs"


def quiz_tool() -> Path | None:
    """The engine's quiz.py: named by DREAM_QUIZ_PY, else in the engine checkout, else in its newest worktree."""
    named = os.environ.get(TOOL_ENV)
    if named:
        return Path(named) if Path(named).is_file() else None
    from .local.machx import MACHX_DIR
    direct = Path(MACHX_DIR) / "scripts" / "dream_bench" / "quiz.py"
    if direct.is_file():
        return direct
    found = sorted(Path(MACHX_DIR).glob(".claude/worktrees/*/scripts/dream_bench/quiz.py"),
                   key=lambda path: path.stat().st_mtime, reverse=True)
    return found[0] if found else None


def problems(tool: Path | None = None) -> list[dict]:
    """What the quiz holds: id, area, language and kind of each problem. Never the tests or the answers."""
    tool = tool or quiz_tool()
    if tool is None:
        return []
    try:
        done = subprocess.run([sys.executable, str(tool), "list", "--jsonl"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in done.stdout.splitlines() if done.returncode == 0 else []:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("id"), str) and PROBLEM_ID.fullmatch(row["id"]):
            rows.append({**{key: str(row.get(key) or "") for key in ("id", "area", "lang", "kind")},
                         "task": " ".join(str(row.get("task") or "").split())[:90]})
    return rows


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


RAN = ("finished", "timed_out", "error")          # states of a problem whose session ran to an end and is scored
LIVE_FILE, LIVE_CHUNK, LIVE_TEXT = "live.jsonl", 262144, 2000


class _Live:
    """What one problem's session is doing, appended to the run's live file one JSON line at a time. Several sessions
    and the runner append to the same file: each line is one write on an append-only descriptor, so lines never mix.
    Streamed words are gathered for a quarter of a second so a long reply is hundreds of lines, not tens of thousands."""

    def __init__(self, folder: Path, ident: str):
        self.ident, self.kind, self.text, self.since, self.round = ident, "", "", 0.0, 1    # requests count from 1
        try:
            self.fd = os.open(folder / LIVE_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        except OSError:
            self.fd = None

    def write(self, **row) -> None:
        if self.fd is None:
            return
        try:
            os.write(self.fd, (json.dumps({"p": self.ident, "at": int(time.time() * 1000), **row}, default=str)
                               + "\n").encode())
        except (OSError, TypeError, ValueError):
            pass

    def flush(self) -> None:
        if self.text:
            self.write(kind=self.kind, text=self.text, request_index=self.round)
        self.kind, self.text = "", ""

    def delta(self, kind: str, text) -> None:
        if not isinstance(text, str) or not text:
            return
        if kind != self.kind:
            self.flush()
            self.kind, self.since = kind, time.monotonic()
        self.text += text
        if time.monotonic() - self.since > 0.25 or len(self.text) > LIVE_TEXT:
            self.flush()

    def close(self) -> None:
        self.flush()
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


SPEED_KEYS = ("gen_tokens", "gen_seconds", "gen_tps", "prefill_tokens", "prefill_seconds", "prefill_tps", "speed_exact")


class _Speed:
    """What the engine measured for one session's requests (DREAM-724): the tokens it wrote and the time that took,
    and the tokens of prompt it had to read (prefill; what its cache already held is not read again) and that time.
    `last` is the latest request's two speeds, for the live lines; `totals()` is the session's, for its result.
    When the engine gives no timings Dream estimates them from when the first token arrived: `exact` is then false.
    It only keeps numbers Dream already has, and nothing in it can fail a session."""

    def __init__(self):
        self.gen_n, self.gen_ms, self.pp_n, self.pp_ms, self.exact, self.last = 0, 0.0, 0, 0.0, True, {}

    def add(self, stats) -> None:
        try:
            gen_n, gen_ms = int(stats.get("gen_n") or 0), float(stats.get("gen_ms") or 0.0)
            pp_n, pp_ms = int(stats.get("pp_n") or 0), float(stats.get("pp_ms") or 0.0)
            if not stats.get("exact"):
                self.exact = False
                if type(stats.get("cached")) is int:           # the estimate counts the whole prompt: leave out the cached part
                    pp_n = max(pp_n - stats["cached"], 0)
            last = dict(self.last)
            if gen_n > 0 and gen_ms > 0:
                self.gen_n, self.gen_ms = self.gen_n + gen_n, self.gen_ms + gen_ms
                if gen_n >= 8:                                 # a reply of a few tokens says nothing about speed
                    last["gen"] = round(gen_n / (gen_ms / 1000), 1)
            if pp_n > 0 and pp_ms > 0:
                self.pp_n, self.pp_ms = self.pp_n + pp_n, self.pp_ms + pp_ms
                if pp_n >= 64:
                    last["prefill"] = round(pp_n / (pp_ms / 1000))
            if last:
                last["exact"] = self.exact
            self.last = last
        except (AttributeError, TypeError, ValueError, ZeroDivisionError, OverflowError):
            pass

    def line(self) -> dict:
        return {"speed": dict(self.last)} if self.last else {}

    def totals(self) -> dict:
        out = {}
        try:
            if self.gen_ms > 0:
                out.update(gen_tokens=self.gen_n, gen_seconds=round(self.gen_ms / 1000, 1),
                           gen_tps=round(self.gen_n / (self.gen_ms / 1000), 1))
            if self.pp_ms > 0:
                out.update(prefill_tokens=self.pp_n, prefill_seconds=round(self.pp_ms / 1000, 1),
                           prefill_tps=round(self.pp_n / (self.pp_ms / 1000)))
            if out:
                out["speed_exact"] = self.exact
        except (ZeroDivisionError, OverflowError):
            pass
        return out


def _short(value, limit: int = LIVE_TEXT):
    """A tool's input or result as the cards show it: long strings cut, the shape kept."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "\n[Display truncated]"
    if isinstance(value, dict):
        return {str(key)[:200]: _short(item, limit) for key, item in list(value.items())[:40]}
    if isinstance(value, (list, tuple)):
        return [_short(item, limit) for item in list(value)[:40]]
    return value if isinstance(value, (int, float, bool)) or value is None else str(value)[:limit]


def _answer_files(tool: Path) -> dict[str, str]:
    """The file each problem asks for, by problem (the quiz tool's own list). Empty when it cannot say."""
    try:
        done = subprocess.run([sys.executable, str(tool), "list", "--jsonl"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return {}
    files = {}
    for line in done.stdout.splitlines() if done.returncode == 0 else []:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        name = row.get("file") if isinstance(row, dict) else None
        if isinstance(row.get("id") if isinstance(row, dict) else None, str) and isinstance(name, str) \
                and name and Path(name).name == name:
            files[row["id"]] = name
    return files


def _early_verdict(tool: Path, ident: str, answer: Path | None):
    """One problem's answer checked as soon as its session ends, by the quiz tool's own `grade`: (passed, detail).
    None when this quiz tool cannot say; the whole kit is checked at the end either way, and that result stands."""
    if answer is None:
        return None
    if not answer.is_file():
        return False, f"{answer.name} not written"
    try:
        done = subprocess.run([sys.executable, str(tool), "grade", ident, str(answer)], capture_output=True, text=True,
                              timeout=900)
        data = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(data, dict) or type(data.get("pass")) is not bool:
        return None
    return data["pass"], str(data.get("detail") or "")


def live(run_id: str, after=0) -> dict | None:
    """The run's live lines from a byte position on: whole lines only, and where to ask from next."""
    run = load(run_id)
    if run is None:
        return None
    start = after if type(after) is int and after >= 0 else 0
    events, position = [], start
    try:
        with open(runs_root() / run_id / LIVE_FILE, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if start > size:
                start = position = 0                     # another file than the one this position came from
            handle.seek(start)
            block = handle.read(LIVE_CHUNK)
    except OSError:
        block = b""
    end = block.rfind(b"\n")
    if end >= 0:
        for line in block[:end].split(b"\n"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("p"), str):
                events.append(row)
        position = start + end + 1
    elif len(block) == LIVE_CHUNK:
        position = start + len(block)                    # one line longer than a whole read: never produced; skipped
    return {"run": run_id, "status": run.get("status"), "model": (run.get("settings") or {}).get("model"),
            "events": events, "next": position}


def load(run_id: str) -> dict | None:
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        return None
    run = _read(runs_root() / run_id / "run.json")
    if run is None:
        return None
    if run.get("status") in LIVE and not _alive(run.get("runner_pid")):
        # The runner is gone without finishing (the computer restarted, or it was killed): say so, change nothing.
        run = {**run, "status": "stopped", "message": "This run was cut off before it finished."}
    return run


def summary(run: dict) -> dict:
    rows = run.get("problems") or []
    return {"id": run.get("id"), "created": run.get("created"), "status": run.get("status"),
            "message": run.get("message", ""), "model": (run.get("settings") or {}).get("model"),
            "provider": (run.get("settings") or {}).get("provider"),
            "effort": (run.get("settings") or {}).get("effort"),
            # DREAM-741: a run with Sandman, how often a helper was asked and what the helpers used (their own counts)
            "sandman": (run.get("settings") or {}).get("sandman") is True,
            "sandman_asks": sum(row.get("sandman_asks") or 0 for row in rows),
            "sandman_tokens": sum(row.get("sandman_tokens") or 0 for row in rows),
            # DREAM-712: what the run used, by the provider's own counts (every request's prompt, and every reply)
            "input_tokens": sum(row.get("input_tokens") or 0 for row in rows),
            "output_tokens": sum(row.get("output_tokens") or 0 for row in rows),
            "passed": sum(row.get("pass") is True for row in rows), "of": len(rows),
            "finished": sum(row.get("state") not in ("waiting", "running", "paused") for row in rows),
            "ran": sum(row.get("state") in RAN for row in rows),
            "seconds": run.get("seconds")}


def runs(limit: int = 30) -> list[dict]:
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


ACCOUNTS = ("anthropic", "codex", "grok", "antigravity")      # the signed-in accounts a quiz can run on


def choices() -> list[dict]:
    """Where a quiz can run besides the local model: each account, its models and the efforts each takes (DREAM-710).
    The account's own live list where this process has read it, else Dream's table. Never a network request."""
    try:
        from .core.account_model_catalog import known_capabilities
        from .core.backends.direct import direct_model_choices
        from .core.council_config import provider_choices
        found = []
        for row in provider_choices():
            key = row["key"]
            if key not in ACCOUNTS:
                continue
            table = {} if key == "antigravity" else {m["id"]: m for m in direct_model_choices(key)}
            listed = known_capabilities(key) or row["models"]
            models = [{"id": m["id"], "label": str(m.get("label") or m["id"])[:80],
                       "efforts": list((table.get(m["id"]) or m).get("efforts") or [])}
                      for m in listed if isinstance(m.get("id"), str)]
            found.append({"key": key, "label": str(row["label"]), "models": models})
        return found
    except Exception:
        return []


def start(settings: dict) -> dict:
    """Begin a run. One at a time: the cards serve one evaluation, and a second would only slow both."""
    tool = quiz_tool()
    if tool is None:
        raise ValueError("The coding quiz is not installed on this computer.")
    if active() is not None:
        raise ValueError("A quiz run is already going. Wait for it, or stop it first.")
    provider, model = settings.get("provider"), settings.get("model")
    if not isinstance(provider, str) or not provider or not isinstance(model, str) or not model:
        raise ValueError("Choose a model first.")
    available = problems(tool)
    if not available:
        raise ValueError("The coding quiz could not be read.")
    wanted = settings.get("ids")
    if wanted is not None:
        if not isinstance(wanted, list) or not wanted or any(not isinstance(i, str) for i in wanted):
            raise ValueError("Choose at least one problem.")
        known = {row["id"] for row in available}
        if not set(wanted) <= known:
            raise ValueError("One of the chosen problems is not in the quiz.")
        available = [row for row in available if row["id"] in set(wanted)]
    parallel, minutes = settings.get("parallel", 3), settings.get("minutes", 30)
    temperature, thinking = settings.get("temperature", 0.6), settings.get("thinking", False)
    if type(parallel) is not int or not 1 <= parallel <= 8:
        raise ValueError("Problems at once must be between 1 and 8.")
    if type(minutes) is not int or not 1 <= minutes <= 240:
        raise ValueError("The time limit per problem must be between 1 and 240 minutes.")
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or not 0 <= temperature <= 2:
        raise ValueError("Temperature must be between 0 and 2.")
    port = settings.get("port")
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise ValueError("The model server's port is not a port number.")
    effort = settings.get("effort")                        # DREAM-710: an account's model runs at the effort chosen
    if effort is not None:
        if provider == "machx":
            raise ValueError("A local model's effort is set when the model is loaded.")
        from .core.council_config import validate_effort
        try:
            validate_effort(provider, effort, model)
        except ValueError:
            raise ValueError("That effort is not one this model takes.") from None
    with_help = settings.get("sandman", False)             # DREAM-741: the model's other models may help it
    if type(with_help) is not bool:
        raise ValueError("With Sandman is either on or off.")
    run_id = time.strftime("%Y%m%d-%H%M%S-") + os.urandom(3).hex()
    folder = runs_root() / run_id
    folder.mkdir(parents=True, mode=0o700)
    run = {"id": run_id, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "status": "starting", "message": "",
           "settings": {"provider": provider, "model": model, "ids": [row["id"] for row in available] if wanted else None,
                        "parallel": parallel, "minutes": minutes, "temperature": float(temperature),
                        "thinking": bool(thinking), "port": port, "effort": effort, "sandman": with_help},
           "tool": str(tool),
           "problems": [{**row, "state": "waiting"} for row in available]}
    _write(folder / "run.json", run)
    runner = _spawn([sys.executable, "-m", "dream.quiz_eval", "run", str(folder)],
                              stdin=subprocess.DEVNULL, stdout=open(folder / "runner.log", "ab"),
                              stderr=subprocess.STDOUT, start_new_session=True, cwd=str(Path(__file__).resolve().parents[1]))
    run["runner_pid"] = runner.pid
    _write(folder / "run.json", run)
    return run


def control(run_id: str, ident: str, action: str) -> dict | None:
    """Pause, resume or stop ONE problem of a run that is going (DREAM-707). Pause takes effect between requests:
    the one in flight finishes, then the session waits and its clock stops. Stop ends it within a second and the
    run goes on to the next."""
    run = load(run_id)
    if run is None or not isinstance(ident, str) or not PROBLEM_ID.fullmatch(ident):
        return None
    row = next((r for r in run.get("problems") or [] if r.get("id") == ident), None)
    if row is None:
        return None
    if run.get("status") not in LIVE or row.get("state") not in ("running", "paused"):
        raise ValueError("That problem is not running.")
    if not run.get("controls"):
        raise ValueError("This quiz was started before a problem could be paused or stopped by itself. "
                         "Stop the whole quiz with Stop; the next quiz has these buttons.")
    if action not in ("pause", "resume", "stop"):
        raise ValueError("That request was not understood.")
    folder = runs_root() / run_id / "control"
    folder.mkdir(exist_ok=True)
    if action == "resume":
        (folder / f"{ident}.pause").unlink(missing_ok=True)
    else:
        (folder / f"{ident}.{action}").write_text(action + "\n")
    return {"id": run_id, "problem": ident, "action": action}


def stop(run_id: str) -> dict | None:
    run = load(run_id)
    if run is None:
        return None
    if run.get("status") in LIVE:
        (runs_root() / run_id / "stop").write_text("stop\n")           # the runner sees it within a second
    return run


_LANES = {"at": -1e9, "lanes": None}
_LISTED = {"key": None, "at": -1e9, "rows": []}


def _served_lanes():
    """How many requests the served local model takes at once, when it says."""
    return _served(None)[2]


def status() -> dict:
    """What the Evaluation tab shows when it opens: whether the quiz is here, the model that would be measured,
    a run in progress, past runs, and the latest finished run in full."""
    tool = quiz_tool()
    model = ""
    try:
        from .local import machx
        model = machx.served_model_id() or ""
    except Exception:
        model = ""
    past = runs()
    latest = next((load(row["id"]) for row in past if row["status"] in ("done", "stopped") and row["of"]), None)
    running = active()
    lanes = None
    if model and running is None:                    # said before Run: a model serving one lane runs one problem at a time
        if time.monotonic() - _LANES["at"] > 10:
            _LANES.update(at=time.monotonic(), lanes=_served_lanes())
        lanes = _LANES["lanes"]
    if tool is None:
        listed = []
    else:                                                # listing asks the quiz tool, a process: once a minute is plenty
        try:
            key = (str(tool), tool.stat().st_mtime_ns)
        except OSError:
            key = (str(tool), 0)
        if _LISTED["key"] != key or time.monotonic() - _LISTED["at"] > 60 or not _LISTED["rows"]:
            _LISTED.update(key=key, at=time.monotonic(), rows=problems(tool))
        listed = _LISTED["rows"]
    return {"available": tool is not None, "problems": listed,
            "defaults": {"provider": "machx", "model": model, "parallel": 3, "minutes": 30, "temperature": 0.6,
                         "thinking": False},
            "choices": choices(), "lanes": lanes, "active": running, "runs": past, "latest": latest}


def transcript(run_id: str, ident: str) -> dict | None:
    """One problem's saved session, for the details view."""
    if load(run_id) is None or not isinstance(ident, str) or not PROBLEM_ID.fullmatch(ident):
        return None
    return _read(runs_root() / run_id / "sessions" / f"{ident}.json")


def compare(first: str, second: str) -> dict | None:
    """Two runs side by side, older first: every problem, and which moved from fail to pass and the reverse."""
    a, b = load(first), load(second)
    if a is None or b is None:
        return None
    if (a.get("created") or "") > (b.get("created") or ""):
        a, b = b, a
    before = {row["id"]: row for row in a.get("problems") or []}
    after = {row["id"]: row for row in b.get("problems") or []}
    rows = [{"id": ident, "area": (after.get(ident) or before.get(ident))["area"],
             "before": (before.get(ident) or {}).get("pass"), "after": (after.get(ident) or {}).get("pass")}
            for ident in sorted(set(before) | set(after))]
    return {"before": summary(a), "after": summary(b), "problems": rows,
            "fixed": [r["id"] for r in rows if r["before"] is False and r["after"] is True],
            "broke": [r["id"] for r in rows if r["before"] is True and r["after"] is False]}


# --- the runner ----------------------------------------------------------------------------------------------------


def _prompts(kit: Path) -> dict[str, str]:
    """The first message for each problem, from the kit's PROMPTS.md ("## <id>  (area, language, kind)")."""
    found, current, lines = {}, None, []
    for line in (kit / "PROMPTS.md").read_text().splitlines():
        heading = re.match(r"^##\s+(\S+)", line)
        if heading:
            if current:
                found[current] = "\n".join(lines).strip()
            current, lines = heading.group(1), []
        elif current is not None:
            lines.append(line)
    if current:
        found[current] = "\n".join(lines).strip()
    return {ident: text for ident, text in found.items() if text}


def _served(port: int | None) -> tuple[bool, str, int | None]:
    """Whether the local model server answers, in one plain sentence when it does not, and how many lanes it has."""
    from .local.machx import HOST, PORT
    base = f"http://{HOST}:{port or PORT}"
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(base + "/health", timeout=5) as reply:
            health = json.loads(reply.read(4096) or b"{}")
    except Exception:
        return False, "The model is not being served: nothing answered. Start the model, then press Run.", None
    if not isinstance(health, dict) or health.get("status") != "ok":
        return False, "The model server is not healthy right now. Check it, then press Run.", None
    lanes = None
    try:
        with opener.open(base + "/props", timeout=5) as reply:
            props = json.loads(reply.read(65536) or b"{}")
        lanes = props.get("total_slots") if isinstance(props, dict) and type(props.get("total_slots")) is int else None
    except Exception:
        pass
    return True, "", lanes


def _child_environment(folder: Path, ident: str, settings: dict) -> dict[str, str]:
    """A Dream of its own for one problem: an empty root (so no memory, no notes, no earlier conversation), the
    owner's behaviour settings copied in, and nothing that would start other programs beside the session."""
    root = folder / "roots" / ident
    (root / "data").mkdir(parents=True, exist_ok=True)
    owner_settings = Path(config.DATA_DIR) / "runtime-settings.json"
    if owner_settings.is_file():
        shutil.copyfile(owner_settings, root / "data" / "runtime-settings.json")
    source = str(Path(__file__).resolve().parents[1])
    env = {**os.environ, "DREAM_ROOT": str(root), "DREAM_SEMANTIC_MEMORY": "0", "DREAM_RERANK": "0",
           "PYTHONPATH": os.pathsep.join(filter(None, [source, os.environ.get("PYTHONPATH")])),
           "DREAM_AUTO_FILE": "0", "DREAM_GUI": "0", "DREAM_MCP_CONFIG": str(root / "no-mcp.json"),
           "DREAM_PLUGINS_DIR": str(root / "no-plugins"), "PYTHONUNBUFFERED": "1"}
    for key in ("DREAM_DB", "DREAM_LIBRARY_DB", "DREAM_CONSOLIDATE", "DREAM_DESKTOP_SESSION_FILE",
                "DREAM_WORKSPACE_RECOVER_SESSION", "DREAM_DEEPSLEEP_NODE_ID", "DREAM_BOT_ID", "DREAM_WORKSPACE_HOST"):
        env.pop(key, None)
    if settings.get("port"):
        env["DREAM_MACHX_PORT"] = str(settings["port"])
        # DREAM-736: the port alone moved the quiz's own checks (dream.local.machx) and not the session's chat
        # requests, whose address is DREAM_MACHX_URL (dream.core.providers): the first problem failed to connect.
        host = env.get("DREAM_MACHX_HOST") or "127.0.0.1"
        env["DREAM_MACHX_URL"] = f"http://{host}:{settings['port']}/v1"
    if settings.get("sandman"):
        # DREAM-741: this run measures the model WITH Sandman. The problem's own Dream gets the owner's helpers, with
        # Sandman and Auto Sandman on (in a quiz nobody is there to answer an approval question), and the accounts'
        # model lists as Dream last saw them. Without this the problem's Dream has neither and asks nobody.
        from .core import sandman
        saved = sandman._read()
        saved.update(on=True, auto=True)
        (root / "data" / "sandman.json").write_text(json.dumps(saved))
        lists = Path(config.DATA_DIR) / "model_lists_seen.json"
        if lists.is_file():
            shutil.copyfile(lists, root / "data" / "model_lists_seen.json")
    return env


def _helper_use(folder: Path, ident: str) -> dict:
    """DREAM-741: what the helpers did for one problem, from that problem's own count: how often one answered, and
    the tokens the helpers used (their accounts' own numbers)."""
    asks = tokens = 0
    try:
        lines = (folder / "roots" / ident / "data" / "sandman-usage.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for raw in lines:
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if isinstance(line, dict) and line.get("outcome") == "reviewed":
            asks += 1
            tokens += int(line.get("prompt_tokens") or 0) + int(line.get("completion_tokens") or 0)
    return {"sandman_asks": asks, "sandman_tokens": tokens}


def _signal_group(process, sig) -> bool:
    """One signal to a problem's own process group. Never to group 0 or 1 (this process's own, or everything)."""
    pid = getattr(process, "pid", 0)
    if type(pid) is not int or pid <= 1:
        return False
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _stop_group(process) -> None:
    _signal_group(process, signal.SIGCONT)               # a frozen process takes no other signal until it goes on
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not _signal_group(process, sig):
            return
        try:
            process.wait(5)
            return
        except subprocess.TimeoutExpired:
            continue


async def _run(folder: Path) -> None:
    path = folder / "run.json"
    run = _read(path)
    started = time.monotonic()
    settings, tool = run["settings"], Path(run["tool"])
    rows = {row["id"]: row for row in run["problems"]}

    def save(status=None, message=None):
        if status:
            run["status"] = status
        if message is not None:
            run["message"] = message
        run["seconds"] = round(time.monotonic() - started)
        _write(path, run)

    def stopped() -> bool:
        return (folder / "stop").exists()

    kit = folder / "kit"
    made = subprocess.run([sys.executable, str(tool), "kit", str(kit), *(settings.get("ids") or [])],
                          capture_output=True, text=True, timeout=300)
    if made.returncode != 0 or not (kit / "PROMPTS.md").is_file():
        return save("failed", "The quiz could not be set up. Nothing was run.")
    prompts = _prompts(kit)
    missing = [ident for ident in rows if ident not in prompts or not (kit / ident).is_dir()]
    if missing:
        return save("failed", "The quiz kit is missing a problem. Nothing was run.")
    (folder / "prompts.json").write_text(json.dumps(prompts))
    parallel = settings["parallel"]
    if settings["provider"] == "machx":
        ok, why, lanes = _served(settings.get("port"))
        if not ok:
            return save("failed", why)
        if lanes:
            parallel = max(1, min(parallel, lanes))
    run["lanes"] = parallel                              # how many problems this run really takes at once
    run["controls"] = True                               # this runner pauses, resumes and stops one problem (DREAM-707)
    for name in ("results", "sessions"):
        (folder / name).mkdir(exist_ok=True)
    save("running", "")
    gate, broken = asyncio.Semaphore(parallel), []
    files, checking = await asyncio.to_thread(_answer_files, tool), asyncio.Semaphore(2)
    first_done = asyncio.Event()

    async def one(ident: str):
        async with gate:
            if stopped() or broken:
                return
            row = rows[ident]
            row.update(state="running", started=time.strftime("%H:%M:%S"), started_at=int(time.time()))
            save()
            began = time.monotonic()
            said = _Live(folder, ident)
            said.write(kind="status", status="running", text=" ".join(str(row.get("task") or ident).split())[:200])
            process = _spawn([sys.executable, "-m", "dream.quiz_eval", "problem", str(folder), ident],
                                       stdin=subprocess.DEVNULL, stdout=open(folder / "results" / f"{ident}.log", "ab"),
                                       stderr=subprocess.STDOUT, start_new_session=True,
                                       env=_child_environment(folder, ident, settings), cwd=str(kit / ident))
            limit, timed_out = settings["minutes"] * 60 + 60, False
            orders, cut, frozen, idle = folder / "control", False, None, 0.0     # DREAM-707: this problem's own controls
            while process.poll() is None:
                await asyncio.sleep(0.5)
                if stopped() or broken:
                    _stop_group(process)
                    break
                if (orders / f"{ident}.stop").exists():
                    cut = True
                    _stop_group(process)
                    break
                # A pause is the session's own: it finishes the request in flight, then waits before the next one and
                # leaves this marker while it waits (never a frozen process: its open request would block the lane).
                held = (folder / "results" / f"{ident}.paused").exists()
                if held and frozen is None:
                    frozen = time.monotonic()
                    row["state"] = "paused"
                    save()
                elif not held and frozen is not None:
                    idle += time.monotonic() - frozen
                    frozen = None
                    row["state"] = "running"
                    save()
                if frozen is None and time.monotonic() - began - idle > limit:
                    timed_out = True
                    _stop_group(process)
                    break
            if frozen is not None:
                idle += time.monotonic() - frozen
            result = _read(folder / "results" / f"{ident}.json") or {}
            row.update({key: result.get(key) for key in ("turns", "tool_calls", "failed_tool_calls", "nonzero_exits",
                                                          "wrong_calls", "recovered_calls",
                                                          "input_tokens", "output_tokens", "ended", "error", *SPEED_KEYS)
                        if key in result})
            row["seconds"] = round(time.monotonic() - began - idle)       # the time it worked; a pause is not counted
            if (run.get("settings") or {}).get("sandman"):
                row.update(_helper_use(folder, ident))                     # DREAM-741
            if timed_out or result.get("ended") == "time_limit":
                row.update(state="timed_out", ended="time_limit")
            elif cut:
                row.update(state="stopped", ended="stopped_by_owner")
            elif stopped() or (broken and not result):
                row.update(state="stopped")
            elif not result:
                row.update(state="error", ended="error", error="The session ended without a result.")
            else:
                row["state"] = "error" if result.get("ended") == "error" else "finished"
            # Nothing silently wrong: a first answer that never got a reply means the set-up is broken, not the model.
            if not first_done.is_set():
                first_done.set()
                if row["state"] == "error" and not result.get("tool_calls") and not result.get("output_tokens"):
                    broken.append(row.get("error") or "no reply")
            save()
        # Outside the lane: the next problem starts while this one's answer is checked (DREAM-702), so its card says
        # passed or not within seconds of finishing. The whole kit is checked again at the end; that result stands.
        facts = " · ".join(part for part in (
            f"{row['tool_calls']} tool calls" if row.get("tool_calls") else "",
            f"{max(1, round(row['seconds'] / 60))} min" if row["seconds"] >= 90 else f"{row['seconds']} s") if part)
        verdict = None
        if row["state"] == "finished" and not broken:
            async with checking:
                verdict = await asyncio.to_thread(_early_verdict, tool, ident,
                                                  kit / ident / files[ident] if ident in files else None)
        if verdict is not None:
            row.update({"pass": verdict[0], "early_pass": verdict[0], "detail": verdict[1][:2000]})
            end = ("completed", "Passed · " + facts) if verdict[0] else \
                ("failed", "Did not pass: " + " ".join(verdict[1].split())[:300])
        else:
            end = {"finished": ("unknown", "Finished · " + facts + " · waiting to be checked"),
                   "timed_out": ("interrupted", f"Stopped at the {settings['minutes']}-minute limit · " + facts),
                   "stopped": ("interrupted", ("Stopped by you · " if row.get("ended") == "stopped_by_owner"
                                               else "Stopped before it finished · ") + facts),
                   "error": ("failed", "The session failed: " + str(row.get("error") or "no reply")[:300])}[row["state"]]
        said.write(kind="status", status=end[0], text=end[1])
        said.close()
        save()

    await asyncio.gather(*(one(ident) for ident in rows))
    if broken:
        for row in rows.values():
            if row["state"] in ("waiting", "running"):
                row["state"] = "stopped"
        return save("failed", "The first answer came back broken, so the run was stopped and nothing was scored: "
                              + str(broken[0])[:200])
    if stopped():
        for row in rows.values():
            if row["state"] == "waiting":
                row["state"] = "stopped"
    run["leak_check"] = sorted(str(p.relative_to(kit)) for p in kit.rglob("*") if HIDDEN.match(p.name))
    save("grading", "")
    graded = subprocess.run([sys.executable, str(tool), "grade-kit", str(kit)], capture_output=True, text=True, timeout=3600)
    try:
        results = json.loads((kit / "RESULTS.json").read_text())
    except (OSError, ValueError):
        results = None
    if graded.returncode not in (0, 1) or not isinstance(results, list):
        return save("failed", "The answers could not be graded. The sessions and their files are kept.")
    for entry in results:
        row = rows.get(entry.get("id")) if isinstance(entry, dict) else None
        if row is not None and row["state"] in RAN:      # a problem that never ran is "not run", never a failure
            row["pass"] = entry.get("pass") is True
            row["detail"] = str(entry.get("detail") or "")[:2000]
            for key in ("caught", "of"):
                if type(entry.get(key)) is int:
                    row[key] = entry[key]
    for ident, row in rows.items():
        if row["state"] in RAN and "pass" in row and row.get("early_pass") is not row["pass"]:
            said = _Live(folder, ident)                  # said once: the early check already put it on the card
            said.write(kind="status", status="completed" if row["pass"] else "failed",
                       text="Passed" if row["pass"] else "Did not pass: " + " ".join(str(row.get("detail") or "").split())[:300])
            said.close()
    ran = sum(row["state"] in RAN for row in rows.values())
    save("stopped" if stopped() else "done",
         f"Stopped after {ran} of {len(rows)} problems finished. Only those are scored." if stopped() else "")


# --- one problem's session -----------------------------------------------------------------------------------------


def _context(engine) -> dict:
    """{"context": {"used", "window"}} for a live line: what this session's next request carries, of the most it
    can (the lane's own context when the model serves several lanes), in the server's count. {} when not known."""
    backend = getattr(engine, "backend", None)
    try:
        used = int(backend._ctx_fill())
        served = getattr(backend, "_served_lane", None)              # DREAM-708: the engine's own word, when it gives it
        told = served.get("ctx") if isinstance(served, dict) else None
        if type(told) is int and told > 0:
            window = told
        else:
            lane = backend._lane_ctx() if callable(getattr(backend, "_lane_ctx", None)) else None
            # the session's own usable window: on an account there is no local server to have measured one
            whole = backend._window() if callable(getattr(backend, "_window", None)) else backend.n_ctx
            window = int(lane or whole)
    except Exception:
        return {}
    return {"context": {"used": used, "window": window}} if used >= 0 and window > 0 else {}


async def _problem(folder: Path, ident: str) -> None:
    run = _read(folder / "run.json")
    settings = run["settings"]
    prompt = json.loads((folder / "prompts.json").read_text())[ident]
    workspace = folder / "kit" / ident
    from .core.engine import Engine
    result = {"turns": 0, "tool_calls": 0, "failed_tool_calls": 0, "nonzero_exits": 0, "wrong_calls": 0,
              "recovered_calls": 0, "input_tokens": 0, "output_tokens": 0, "ended": "error", "error": ""}
    speed = _Speed()                                      # DREAM-724: tok/s and prefill, as the engine measured them
    called = {}                                           # call id -> tool name, to tell a command's exit from a failed call
    options = nullcontext()
    if settings["provider"] == "machx":
        from .local.settings import session_options
        options = session_options({"temperature": settings["temperature"], "thinking": settings["thinking"]},
                                  settings["model"])
    engine, events = None, []
    said, partial, waiting = _Live(folder, ident), {"thinking": "", "text": ""}, set()
    # Stop (or the runner's time limit) ends this process with a signal: end the session instead, so the conversation
    # so far, and the reply it was in the middle of, are saved before it goes.
    task = asyncio.current_task()
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    except (NotImplementedError, RuntimeError, ValueError):
        pass
    over, waiting_on_owner = {"limit": False}, {"yes": False}
    order, marker = folder / "control" / f"{ident}.pause", folder / "results" / f"{ident}.paused"

    async def hold():
        """Between requests: wait here while the owner has this problem paused. The request before has finished and
        the next has not been sent, so the engine's lane is idle. The runner reads the marker; the clock stops."""
        if not order.exists():
            return
        said.flush()
        marker.write_text("paused\n")
        waiting_on_owner["yes"] = True
        said.write(kind="status", status="paused", text="Paused by you between requests. Its clock is stopped.")
        try:
            while order.exists():
                await asyncio.sleep(0.3)
        finally:
            waiting_on_owner["yes"] = False
            marker.unlink(missing_ok=True)
        said.write(kind="status", status="running", text="Resumed by you.")

    async def watch(limit: float):
        """The time limit, counted in time this session was working: a second at a time, and not at all while it
        waits for the owner to resume it (DREAM-707)."""
        worked, last = 0.0, time.monotonic()
        while worked < limit:
            await asyncio.sleep(min(1.0, max(0.05, limit - worked)))
            now = time.monotonic()
            if not waiting_on_owner["yes"]:
                worked += min(now - last, 3.0)
            last = now
        over["limit"] = True
        task.cancel()
    watcher = asyncio.create_task(watch(settings["minutes"] * 60))
    try:
        with options:
            # DREAM-710: an account's model runs through Dream's shared sign-in, as an ordinary conversation does.
            account = {} if settings["provider"] == "machx" else {"shared_signin": True}
            engine = Engine(provider=settings["provider"], model=settings["model"], workspace=workspace,
                            mode_getter=lambda: "auto", **account)
            if settings.get("effort"):
                engine.effort = settings["effort"]
            await engine.start()
            if settings.get("effort") and callable(getattr(engine, "set_effort", None)):
                engine.set_effort(settings["effort"])
            async with asyncio.timeout(None):               # the limit is `watch`, which a pause does not use up
                text = prompt
                for attempt in range(2):
                    reply, failed = "", None
                    await hold()
                    said.write(kind="request", request_index=said.round, **_context(engine), **speed.line())
                    async for event in engine.ask(text):
                        data = event.data
                        if event.kind in ("thinking_delta", "text_delta") and isinstance(data, str):
                            said.delta(event.kind, data)
                            key = "thinking" if event.kind == "thinking_delta" else "text"
                            partial[key] = (partial[key] + data)[-200000:]
                        elif event.kind == "tool_use":
                            result["tool_calls"] += 1
                            said.flush()
                            if isinstance(data, dict):
                                waiting.add(str(data.get("id") or ""))
                                called[str(data.get("id") or "")] = str(data.get("name") or "")
                                said.write(kind="tool_use", request_index=said.round,
                                           data={"id": str(data.get("id") or ""), "name": str(data.get("name") or "tool"),
                                                 "input": _short(data.get("input"))})
                        elif event.kind == "tool_result":
                            if isinstance(data, dict):
                                if data.get("is_error"):
                                    # DREAM-703: a command that ran and exited non-zero is the model debugging, not a
                                    # failed tool call; a call with wrong arguments is counted by name as well.
                                    text = data.get("content") if isinstance(data.get("content"), str) else ""
                                    name = called.get(str(data.get("id") or ""), "")
                                    if "bash" in name and EXITED.match(text):
                                        result["nonzero_exits"] += 1
                                    else:
                                        result["failed_tool_calls"] += 1
                                        if text.startswith("Invalid arguments for "):
                                            result["wrong_calls"] += 1
                                waiting.discard(str(data.get("id") or ""))
                                said.write(kind="tool_result", request_index=said.round,
                                           data={"id": str(data.get("id") or ""), "is_error": bool(data.get("is_error")),
                                                 "content": _short(data.get("content") if isinstance(data.get("content"), str)
                                                                   else json.dumps(data.get("content"), default=str))})
                                if not waiting:                    # every result is in: the next request goes out
                                    await hold()                   # ... unless the owner paused it: then it waits here
                                    said.write(kind="request", request_index=said.round, **_context(engine), **speed.line())
                        elif event.kind == "assistant_done":
                            if isinstance(data, str):
                                reply = data
                            said.flush()
                            said.write(kind="response", request_index=said.round, **_context(engine), **speed.line())
                            said.round += 1
                            partial.update(thinking="", text="")
                        elif event.kind == "stats" and isinstance(data, dict):
                            speed.add(data)
                        elif event.kind == "result" and isinstance(data, dict):
                            result.update(speed.totals())
                            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                            result["turns"] += data.get("num_turns") if type(data.get("num_turns")) is int else 1
                            whole = data.get("stats") if isinstance(data.get("stats"), dict) else {}
                            counted = {key: whole[key] if type(whole.get(key)) is int else usage.get(key) or 0
                                       for key in ("prompt_tokens", "completion_tokens")}
                            result["input_tokens"] += counted["prompt_tokens"]
                            result["output_tokens"] += counted["completion_tokens"]
                            if data.get("is_error"):
                                info = data.get("failure") if isinstance(data.get("failure"), dict) else {}
                                failed = " · ".join(str(info[k]) for k in ("code", "message") if info.get(k)) \
                                    or str(data.get("subtype") or "the request failed")
                        if event.kind in ("tool_use", "tool_result", "assistant_done", "result"):
                            events.append({"kind": event.kind, "data": data})
                    if failed:
                        result.update(ended="error", error=failed[:500])
                        break
                    result.update(ended="finished", error="")
                    if attempt == 0 and reply.strip().endswith("?"):
                        text = FINISH                              # it asked instead of finishing: answered once
                        result["answered_question"] = True
                        continue
                    break
    except TimeoutError:
        result.update(ended="time_limit", error="")
    except asyncio.CancelledError:
        # the time limit, or Stop (the owner's, or the runner's): saved below, then it goes
        result.update(ended="time_limit" if over["limit"] else "stopped", error="")
    except Exception as exc:
        result.update(ended="error", error=f"{type(exc).__name__}: {exc}"[:500])
    finally:
        watcher.cancel()
        said.close()
        backend = getattr(engine, "backend", None)
        result["recovered_calls"] = int(getattr(backend, "_text_recovered_calls", 0) or 0)
        transcript = getattr(backend, "messages", None)
        saved = {"id": ident, "format": "dream-messages" if isinstance(transcript, list) else "dream-events",
                 "messages": transcript if isinstance(transcript, list) else events}
        if result["ended"] != "finished" and (partial["thinking"] or partial["text"]):
            saved["unfinished_reply"] = dict(partial)        # what it was in the middle of when it was cut off
        try:
            (folder / "sessions" / f"{ident}.json").write_text(json.dumps(saved, default=str))
        except (OSError, TypeError, ValueError):
            pass
        _write(folder / "results" / f"{ident}.json", result)
        if engine is not None:
            try:
                await asyncio.wait_for(engine.stop(consolidate=False), 3 if result["ended"] == "stopped" else 30)
            except BaseException:
                pass


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 2 and args[0] == "run":
        folder = Path(args[1])
        try:
            asyncio.run(_run(folder))
        except Exception as exc:
            run = _read(folder / "run.json") or {}
            run.update(status="failed", message=f"The run stopped on an error: {type(exc).__name__}.")
            _write(folder / "run.json", run)
            raise
        return 0
    if len(args) >= 3 and args[0] == "problem" and PROBLEM_ID.fullmatch(args[2]):
        asyncio.run(_problem(Path(args[1]), args[2]))
        return 0
    print("usage: python -m dream.quiz_eval run <run folder> | problem <run folder> <id>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
