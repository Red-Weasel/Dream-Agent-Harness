"""DREAM-715 (the owner, 2026-11-21: [feedback]): one task through one real Dream
session with no window (`python -m dream.task_run`), as a benchmark container runs it. The session here is real, in a
process of its own; the model is a stand-in that answers the engine's addresses from a script. Model-free."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dream.core import project_bootstrap

CHECKOUT = Path(__file__).resolve().parents[1]
STEPS = [{"call": {"name": "write_file", "arguments": {"path": "answer.txt", "content": "ok\n"}}},
         {"call": {"name": "run_bash", "arguments": {"command": "exit 3"}}},
         {"text": "The answer is written."}]


def engine(steps, timings=None):
    """The engine's addresses a session asks, answered from `steps`; every chat request is kept in `.seen`. With
    `timings`, the final chunk of each reply carries them beside its usage, as the local engine sends them."""
    seen = []

    def chunk(delta, finish=None, usage=None):
        body = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **({"usage": usage} if usage else {}),
                **({"timings": timings} if timings and usage else {})}
        return ("data: " + json.dumps(body) + "\n\n").encode()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _json(self, body):
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = self.path.split("?")[0]
            self._json({"data": [{"id": "stand-in"}]} if path.endswith("/models") else
                       {"total_slots": 1, "default_generation_settings": {"n_ctx": 65536}} if path.endswith("/props") else {"status": "ok"})

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            seen.append(request)
            step = steps[min(len(seen), len(steps)) - 1]
            offered = {tool["function"]["name"] for tool in request.get("tools") or []}
            usage = {"prompt_tokens": 5000 + 100 * len(seen), "completion_tokens": 40,
                     "prompt_tokens_details": {"cached_tokens": 4000 if len(seen) > 1 else 0}}
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            if "call" in step:
                name, arguments = step["call"]["name"], step["call"]["arguments"]
                if "tool_call" in offered and name not in offered:
                    name, arguments = "tool_call", {"name": name, "arguments": arguments}
                self.wfile.write(chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": f"c{len(seen)}", "type": "function",
                                                                               "function": {"name": name, "arguments": json.dumps(arguments)}}]}))
                self.wfile.write(chunk({}, "tool_calls", usage))
            else:
                self.wfile.write(chunk({"role": "assistant", "content": step["text"]}))
                self.wfile.write(chunk({}, "stop", usage))
            self.wfile.write(b"data: [DONE]\n\n")
            self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen = seen
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def session(tmp_path, server, *more, wait=True):
    workspace, record = tmp_path / "app", tmp_path / "record"
    workspace.mkdir(exist_ok=True)
    port = server.server_address[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "LANG": "C.UTF-8", "PYTHONPATH": str(CHECKOUT),
           "DREAM_MACHX_URL": f"http://127.0.0.1:{port}/v1", "DREAM_MACHX_HOST": "127.0.0.1", "DREAM_MACHX_PORT": str(port)}
    command = [sys.executable, "-m", "dream.task_run", "--workspace", str(workspace), "--record", str(record),
               "--prompt", "Write ok into answer.txt.", *more]
    process = subprocess.Popen(command, cwd=workspace, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if not wait:
        return process, workspace, record
    out, err = process.communicate(timeout=120)
    assert process.returncode == 0, err[-2000:]
    return json.loads(out.strip().splitlines()[-1]), workspace, record


def lines(record):
    return [json.loads(line) for line in (record / "live.jsonl").read_text().splitlines()]


def test_one_task_is_run_recorded_and_leaves_only_its_own_work(tmp_path):
    server = engine(STEPS)
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"version": 1, "output": {"max_tokens": 9000}, "roles": {"critic": {"provider": "codex"}},
                                    "blender": {"binary": "/opt/blender"}}))
    try:
        said, workspace, record = session(tmp_path, server, "--temperature", "1.0", "--top-p", "0.95", "--thinking", "on",
                                          "--top-k", "20", "--min-p", "0", "--repeat-penalty", "1.0",
                                          "--presence-penalty", "0", "--frequency-penalty", "0",
                                          "--settings", str(settings), "--name", "the-task")
    finally:
        server.shutdown()
    assert said["ended"] == "finished" and said["model"] == "stand-in" and said["tool_calls"] == 2
    result = json.loads((record / "result.json").read_text())
    # every request's prompt is counted, the cached part and the replies apart; the largest prompt is kept
    # (four requests: the reply came right after a command that failed, so Dream's chat asked once whether the
    # work was done, DREAM-511, and the model said so again)
    assert (result["requests"], result["input_tokens"], result["cached_tokens"], result["output_tokens"]) == (4, 21000, 12000, 160)
    assert result["peak_prompt_tokens"] == 5400 and result["turns"] == 1 and result["carried_on"] == 0
    assert "Your turn ended right after a failed tool call" in [m["content"] for m in server.seen[-1]["messages"] if m["role"] == "user"][-1]
    assert result["nonzero_exits"] == 1 and result["failed_tool_calls"] == 0          # a command that failed is not a failed call
    # the prompt went in as the one user message, as a message typed into Dream does (Dream's own note about the
    # turn follows it, as in every conversation), with the sampling asked for
    first = server.seen[0]
    typed = [m["content"] for m in first["messages"] if m["role"] == "user"]
    assert len(typed) == 1 and typed[0].startswith("Write ok into answer.txt.\n")
    assert (first["temperature"], first["top_p"]) == (1.0, 0.95)
    # DREAM-718: the rest of the benchmark's sampling is sent as given, and Dream's own repetition penalty is not
    assert (first["top_k"], first["min_p"], first["repeat_penalty"]) == (20, 0, 1.0)
    assert first.get("presence_penalty", 0) == 0 and first.get("frequency_penalty", 0) == 0
    assert "repetition_penalty" not in first
    # Dream wrote none of its own files into the workspace: a benchmark task commits everything in it
    assert sorted(p.name for p in workspace.iterdir()) == ["answer.txt"]
    # the record is readable from outside the container while it runs, and is in the quiz's live lines
    for name in ("live.jsonl", "result.json", "session.json"):
        assert stat.S_IMODE((record / name).stat().st_mode) & 0o044 == 0o044, name
    rows = lines(record)
    assert {row["p"] for row in rows} == {"the-task"}
    statuses = [row["status"] for row in rows if row["kind"] == "status"]
    assert statuses[0] == "running" and statuses[-1] == "completed" and set(statuses) == {"running", "completed"}
    assert [row["data"]["name"] for row in rows if row["kind"] == "tool_use"] == ["write_file", "run_bash"]
    assert all(isinstance(row["context"]["window"], int) for row in rows if row["kind"] == "request")
    assert json.loads((record / "session.json").read_text())["messages"]
    # DREAM-724: how fast the engine wrote and read for it. The stand-in gives no timings, so these are Dream's
    # estimate and say so; from the second request on the live lines carry the latest request's speeds.
    assert result["gen_tokens"] == 160 and result["gen_tps"] > 0 and result["speed_exact"] is False
    assert result["prefill_tokens"] == 5100 + 1200 + 1300 + 1400 and result["prefill_tps"] > 0     # the cached part is not read again
    later = [row for row in rows if row["kind"] in ("request", "response")][1:]
    assert later and all(row["speed"]["exact"] is False and row["speed"]["gen"] > 0 for row in later)
    # the behaviour settings came along, without what names another account or a program on the owner's computer
    carried = json.loads((record / "root" / "data" / "runtime-settings.json").read_text())
    assert carried == {"version": 1, "output": {"max_tokens": 9000}}


GARBLED = """<tool_call>
<function=run_map_hu42
<parameter=arguments>
{"pattern": "Map struct", "path": "object"}
</parameter>
<parameter=name>
grep
</parameter>
</function>
</tool_call>"""


def test_a_garbled_tool_call_does_not_end_the_task(tmp_path):
    """DREAM-720: the reply that ended a three-hour task in its third minute. In the owner's chat Dream says nothing
    ran and asks for the next call; when the turn is still cut short, the next turn is started at once."""
    look = {"call": {"name": "run_bash", "arguments": {"command": "ls"}}}
    write = {"call": {"name": "write_file", "arguments": {"path": "answer.txt", "content": "ok\n"}}}
    server = engine([look, {"text": GARBLED}, {"text": GARBLED}, {"text": GARBLED}, write, {"text": "The answer is written."}])
    try:
        said, workspace, record = session(tmp_path, server)
    finally:
        server.shutdown()
    result = json.loads((record / "result.json").read_text())
    assert said["ended"] == "finished" and result["error"] == ""
    assert (workspace / "answer.txt").read_text() == "ok\n"                    # the work went on after the bad calls
    assert result["tool_calls"] == 2 and result["requests"] == 6
    assert result["turns"] == 2 and result["carried_on"] == 1
    sent = [m["content"] for m in server.seen[-1]["messages"] if m["role"] == "user"]
    assert sum("Your turn ended with a tool call left open, so nothing ran" in text for text in sent) == 2   # Dream's own, twice a turn
    assert sum(text.startswith("[Dream] The previous turn ended incomplete (incomplete_tool_call)") for text in sent) == 1
    notices = [row["text"] for row in lines(record) if row["kind"] == "status"]
    assert any("asked it to carry on" in text for text in notices)             # shown on the task while it works
    assert "The turn was cut short (incomplete_tool_call); Dream asked the model to pick the work up." in notices


def test_the_effort_asked_for_is_sent_with_every_request_and_none_is_sent_without_one(tmp_path):
    """DREAM-723: a level chosen for a run is fixed (Dream does not lower it after a round of reading, as it may with
    a level that is only a default); with none asked for nothing is sent and the engine uses its own."""
    read = {"call": {"name": "read_file", "arguments": {"path": "notes.txt"}}}
    write = {"call": {"name": "write_file", "arguments": {"path": "answer.txt", "content": "ok\n"}}}
    for asked, sent in (("low", ["low"] * 4), (None, [None] * 4)):
        folder = tmp_path / str(asked)
        (folder / "app").mkdir(parents=True)
        (folder / "app" / "notes.txt").write_text("notes\n")
        server = engine([read, write, read, {"text": "Done."}])
        try:
            said, _workspace, _record = session(folder, server, *(["--effort", asked] if asked else []))
        finally:
            server.shutdown()
        assert said["ended"] == "finished"
        assert [request.get("reasoning_effort") for request in server.seen] == sent


def test_the_engine_s_own_timings_are_used_and_the_cache_restore_is_not_counted_as_reading(tmp_path):
    """DREAM-725: the engine's timings object, as its session gave it on 2026-11-21: prompt_ms is the whole prefill
    phase, cache_ms the part of it spent restoring the cached prefix. 1,000 tokens read in 700 - 200 ms is 2,000
    tokens a second, not 1,429; 40 tokens written in 800 ms is 50 a second. The figures are then exact."""
    timings = {"prompt_n": 1000, "cache_n": 4000, "prompt_ms": 700.0, "cache_ms": 200.0, "predicted_n": 40,
               "predicted_ms": 800.0, "prompt_per_second": 2000.0, "predicted_per_second": 50.0}
    server = engine([{"call": {"name": "write_file", "arguments": {"path": "answer.txt", "content": "ok\n"}}}, {"text": "Done."}],
                    timings=timings)
    try:
        said, _workspace, record = session(tmp_path, server)
    finally:
        server.shutdown()
    result = json.loads((record / "result.json").read_text())
    assert said["ended"] == "finished" and result["speed_exact"] is True
    assert (result["gen_tps"], result["prefill_tps"]) == (50.0, 2000)
    assert (result["gen_tokens"], result["prefill_tokens"], result["prefill_seconds"]) == (80, 2000, 1.0)
    speeds = [row["speed"] for row in lines(record) if row["kind"] in ("request", "response") and "speed" in row]
    assert speeds and all(speed == {"gen": 50.0, "prefill": 2000, "exact": True} for speed in speeds)


def test_a_model_that_only_garbles_is_given_up_on_and_said_so(tmp_path):
    server = engine([{"text": GARBLED}])
    try:
        said, _workspace, record = session(tmp_path, server, "--carry-on", "2")
    finally:
        server.shutdown()
    result = json.loads((record / "result.json").read_text())
    assert said["ended"] == "error" and result["tool_calls"] == 0 and result["carried_on"] == 1
    assert result["error"] == "incomplete_tool_call · 2 turns in a row were cut short without one tool call"
    assert lines(record)[-1]["status"] == "failed"


def test_a_task_waits_between_requests_while_paused_and_ends_when_stopped(tmp_path):
    server = engine(STEPS)
    control = tmp_path / "orders"
    control.mkdir()
    (control / "pause").write_text("pause\n")
    process, _workspace, record = session(tmp_path, server, "--control", str(control), wait=False)
    try:
        for _ in range(600):
            if (record / "live.jsonl").exists() and any(row.get("status") == "paused" for row in lines(record)):
                break
            time.sleep(0.05)
        else:
            raise AssertionError(process.communicate(timeout=5)[1][-1500:] if process.poll() is not None else "never paused")
        time.sleep(0.6)
        assert server.seen == [] and process.poll() is None          # nothing was sent while it waited
        (control / "stop").write_text("stop\n")
        out, err = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
        server.shutdown()
    assert process.returncode == 0, err[-1500:]
    assert json.loads(out.strip().splitlines()[-1])["ended"] == "stopped"
    assert lines(record)[-1]["status"] == "interrupted"


def test_a_setup_that_never_reaches_the_engine_is_told_apart_from_a_model_that_failed(tmp_path):
    server = engine(STEPS)
    port = server.server_address[1]
    server.shutdown()
    server.server_close()                                      # nothing answers at this address now
    workspace = tmp_path / "app"
    workspace.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": str(CHECKOUT),
           "DREAM_MACHX_URL": f"http://127.0.0.1:{port}/v1", "DREAM_MACHX_HOST": "127.0.0.1", "DREAM_MACHX_PORT": str(port)}
    done = subprocess.run([sys.executable, "-m", "dream.task_run", "--workspace", str(workspace), "--record", str(tmp_path / "record"),
                           "--prompt", "x"], cwd=workspace, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 2
    assert json.loads((tmp_path / "record" / "result.json").read_text())["ended"] == "error"


@pytest.mark.parametrize("switch, written", [(None, True), ("0", False)])
def test_dream_writes_its_project_files_unless_the_run_says_not_to(tmp_path, monkeypatch, switch, written):
    workspace = tmp_path / "work"
    workspace.mkdir(mode=0o700)
    if switch is None:
        monkeypatch.delenv("DREAM_PROJECT_FILES", raising=False)
    else:
        monkeypatch.setenv("DREAM_PROJECT_FILES", switch)
    project_bootstrap.capture(workspace, 200000)
    assert (workspace / "DREAM.md").exists() is written
    (workspace / "DREAM.md").write_text("# Rules\n\nUse tabs.\n")
    sources, _notices = project_bootstrap.capture(workspace, 200000)
    assert "DREAM.md" in [source.name for source in sources]                 # read when it is there, either way
    assert (workspace / "CLAUDE.md").exists() is written                     # and its pointer files are not added
