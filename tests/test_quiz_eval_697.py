"""DREAM-697: the coding quiz through real Dream. Model-free: a stand-in quiz tool (same commands as the engine's
quiz.py), stand-in problem sessions, and a stand-in engine for the one-problem session itself. No model is loaded and
nothing is served."""
import asyncio
import http.server
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dream import config, quiz_eval

TOOL = r'''
import json, sys
from pathlib import Path
QUIZ = [("p1", "testing", "python", "implement"), ("p2", "debugging", "python", "fix"), ("p3", "testing", "js", "tests")]
HERE = Path(__file__).parent
(HERE / "test_hidden_p1.py").write_text("the hidden tests stay here")
cmd = sys.argv[1]
if cmd == "list":
    for ident, area, lang, kind in QUIZ:
        print(json.dumps({"id": ident, "area": area, "lang": lang, "kind": kind, "file": "solution.txt",
                          "task": f"do the {kind} thing for {ident}"}))
elif cmd == "kit":
    dest, wanted = Path(sys.argv[2]), sys.argv[3:]
    if dest.exists():
        sys.exit("kit needs a new folder")
    dest.mkdir(parents=True)
    lines = ["# Quiz prompts", ""]
    for ident, area, lang, kind in QUIZ:
        if wanted and ident not in wanted:
            continue
        (dest / ident).mkdir()
        (dest / ident / "TASK.md").write_text("write ok into solution.txt")
        lines += [f"## {ident}  ({area}, {lang}, {kind})", "", f"Read TASK.md in the `{ident}` folder and do what it asks.", ""]
    (dest / "PROMPTS.md").write_text("\n".join(lines))
elif cmd == "grade-kit":
    dest, out = Path(sys.argv[2]), []
    for ident, area, lang, kind in QUIZ:
        if (dest / ident).is_dir():
            answer = dest / ident / "solution.txt"
            ok = answer.is_file() and answer.read_text().strip() == "ok"
            out.append({"id": ident, "area": area, "lang": lang, "kind": kind, "pass": ok,
                        "detail": "all checks passed" if ok else "solution.txt is missing or wrong"})
    (dest / "RESULTS.json").write_text(json.dumps(out))
elif cmd == "grade":                                   # one answer, as the engine's quiz.py grades it (DREAM-702)
    ok = Path(sys.argv[3]).read_text().strip() == "ok"
    print(json.dumps({"pass": ok, "detail": "all checks passed" if ok else "solution.txt is missing or wrong"}, indent=1))
    sys.exit(0 if ok else 1)
'''


@pytest.fixture
def tool(tmp_path, monkeypatch):
    path = tmp_path / "engine" / "quiz.py"
    path.parent.mkdir()
    path.write_text(TOOL)
    monkeypatch.setenv(quiz_eval.TOOL_ENV, str(path))
    # DREAM-699: status says how many requests the served model takes at once; a test never asks the real server.
    monkeypatch.setattr(quiz_eval, "_served_lanes", lambda: None)
    monkeypatch.setattr(quiz_eval, "_LANES", {"at": -1e9, "lanes": None})
    return path


def settings(**more):
    return {"provider": "fixture", "model": "fixture-model", **more}


class Recorded:
    """subprocess.Popen for the detached runner: recorded, never started."""
    made = []

    def __init__(self, command, **kwargs):
        self.command, self.kwargs, self.pid = command, kwargs, os.getpid()
        Recorded.made.append(self)


def children(folder_answers, seen, *, ended="finished", hang=False, slow=False):
    """subprocess.Popen for one problem's session: writes what a real session would leave, at once."""
    class Child:
        pid = 0

        def __init__(self, command, **kwargs):
            ident, folder = command[-1], Path(command[-2])
            seen.append({"id": ident, "env": kwargs["env"], "cwd": kwargs["cwd"], "at": time.monotonic(), "command": command})
            self.done, self.polls = not hang, 0
            if hang:
                return
            if folder_answers.get(ident):
                (Path(kwargs["cwd"]) / "solution.txt").write_text(folder_answers[ident])
            (folder / "results" / f"{ident}.json").write_text(json.dumps(
                {"turns": 2, "tool_calls": 3 if ended == "finished" else 0, "failed_tool_calls": 1 if ended == "finished" else 0,
                 "recovered_calls": 2 if ended == "finished" else 0, "input_tokens": 900 if ended == "finished" else 0,
                 "output_tokens": 120 if ended == "finished" else 0, "ended": ended,
                 "error": "" if ended == "finished" else "request_failed · HTTP 400"}))

        def poll(self):
            self.polls += 1
            if slow and self.polls == 1:
                return None                                   # still working at the first look
            return 0 if self.done else None

        def wait(self, timeout=None):
            return 0
    return Child


def begin(monkeypatch, **more):
    Recorded.made = []
    monkeypatch.setattr(quiz_eval, "_spawn", Recorded)
    run = quiz_eval.start(settings(**more))
    return run, quiz_eval.runs_root() / run["id"]


def test_the_quiz_is_listed_without_its_tests_or_answers(tool):
    rows = quiz_eval.problems()
    assert [row["id"] for row in rows] == ["p1", "p2", "p3"]
    assert rows[0] == {"id": "p1", "area": "testing", "lang": "python", "kind": "implement", "task": "do the implement thing for p1"}


def test_no_quiz_no_run_and_one_run_at_a_time(tool, monkeypatch):
    for bad, words in ((dict(model=""), "Choose a model"), (dict(parallel=0), "between 1 and 8"), (dict(minutes=999), "240"),
                       (dict(temperature=5), "Temperature"), (dict(ids=["nope"]), "not in the quiz"), (dict(port=0), "port")):
        with pytest.raises(ValueError, match=words):
            quiz_eval.start(settings(**bad))
    run, folder = begin(monkeypatch)
    assert Recorded.made[0].command[-3:] == ["dream.quiz_eval", "run", str(folder)]
    assert Recorded.made[0].kwargs["start_new_session"] is True               # it outlives the page that started it
    assert run["status"] == "starting" and [p["state"] for p in run["problems"]] == ["waiting"] * 3
    assert quiz_eval.active()["id"] == run["id"]
    with pytest.raises(ValueError, match="already going"):
        quiz_eval.start(settings())
    monkeypatch.setenv(quiz_eval.TOOL_ENV, str(tool.with_name("gone.py")))
    assert quiz_eval.status()["available"] is False
    with pytest.raises(ValueError, match="not installed"):
        quiz_eval.start(settings())


def test_a_whole_run_each_problem_in_its_own_fresh_dream_then_graded(tool, monkeypatch):
    run, folder = begin(monkeypatch)
    seen = []
    monkeypatch.setattr(quiz_eval, "_spawn", children({"p1": "ok", "p2": "wrong", "p3": "ok"}, seen))
    asyncio.run(quiz_eval._run(folder))
    done = quiz_eval.load(run["id"])
    assert done["status"] == "done" and done["message"] == ""
    assert {p["id"]: p["pass"] for p in done["problems"]} == {"p1": True, "p2": False, "p3": True}
    assert quiz_eval.summary(done)["passed"] == 2 and quiz_eval.summary(done)["of"] == 3
    p2 = next(p for p in done["problems"] if p["id"] == "p2")
    assert p2["detail"] == "solution.txt is missing or wrong" and p2["state"] == "finished"
    assert (p2["turns"], p2["tool_calls"], p2["failed_tool_calls"], p2["recovered_calls"]) == (2, 3, 1, 2)
    assert done["leak_check"] == []
    hidden = [path for path in folder.rglob("*") if "hidden" in path.name]
    assert hidden == []                                                       # the tests never left the engine's folder
    for child in seen:                                                        # one fresh Dream each: nothing carried over
        root = Path(child["env"]["DREAM_ROOT"])
        assert root == folder / "roots" / child["id"] and root.is_dir()
        assert child["cwd"] == str(folder / "kit" / child["id"])
        assert child["env"]["DREAM_SEMANTIC_MEMORY"] == "0" and child["env"]["DREAM_AUTO_FILE"] == "0"
        assert "DREAM_DB" not in child["env"] and "DREAM_DESKTOP_SESSION_FILE" not in child["env"]
        assert not (root / "memory").exists()
    assert len({child["env"]["DREAM_ROOT"] for child in seen}) == 3


def test_the_owners_settings_travel_but_nothing_else_does(tool, monkeypatch):
    Path(config.DATA_DIR).mkdir(parents=True, exist_ok=True)
    (Path(config.DATA_DIR) / "runtime-settings.json").write_text('{"behaviour": {"context_trigger": 70}}')
    monkeypatch.setenv("DREAM_DB", "/somewhere/the/owners.db")
    run, folder = begin(monkeypatch, ids=["p1"], port=11499)
    env = quiz_eval._child_environment(folder, "p1", run["settings"])
    root = folder / "roots" / "p1"
    assert json.loads((root / "data" / "runtime-settings.json").read_text()) == {"behaviour": {"context_trigger": 70}}
    assert env["DREAM_MACHX_PORT"] == "11499" and "DREAM_DB" not in env
    # DREAM-736: the chat requests of the problem's session go to that port too (they take their address from here)
    assert env["DREAM_MACHX_URL"] == "http://127.0.0.1:11499/v1"
    import subprocess
    import sys
    seen = subprocess.run([sys.executable, "-c", "from dream.core.providers import PROVIDERS; from dream.local import machx; "
                           "print(PROVIDERS['machx'].base_url, machx.BASE_URL)"], env=env, capture_output=True, text=True, timeout=60)
    assert seen.stdout.split() == ["http://127.0.0.1:11499/v1", "http://127.0.0.1:11499/v1"], seen.stderr[-600:]
    assert sorted(p.name for p in root.iterdir()) == ["data"]


def test_a_run_with_sandman_gives_each_problem_the_owners_helpers_and_counts_what_they_used(tool, monkeypatch):
    """DREAM-741: the quiz with the model's helpers on. Without the option nothing of Sandman travels."""
    from dream.core import sandman
    Path(config.DATA_DIR).mkdir(parents=True, exist_ok=True)
    (Path(config.DATA_DIR) / "sandman.json").write_text(json.dumps({"on": False, "auto": False, "verifier": "", "helpers": [
        {"provider": "codex", "model": "gpt-6.2-astra", "on": True, "role": "review", "role_text": "", "effort": ""}]}))
    (Path(config.DATA_DIR) / "model_lists_seen.json").write_text('{"codex/shared": {"seen": "2026-11-22", "models": []}}')
    run, folder = begin(monkeypatch, ids=["p1"])
    assert run["settings"]["sandman"] is False
    quiz_eval._child_environment(folder, "p1", run["settings"])
    assert sorted(p.name for p in (folder / "roots" / "p1" / "data").iterdir()) == []          # nothing of Sandman travels
    quiz_eval.stop(run["id"])
    for path in quiz_eval.runs_root().iterdir():
        state = json.loads((path / "run.json").read_text())
        state["status"] = "stopped"
        (path / "run.json").write_text(json.dumps(state))
    with pytest.raises(ValueError, match="With Sandman is either on or off."):
        quiz_eval.start(settings(sandman="yes"))
    run, folder = begin(monkeypatch, ids=["p1"], sandman=True)
    assert run["settings"]["sandman"] is True
    quiz_eval._child_environment(folder, "p1", run["settings"])
    data = folder / "roots" / "p1" / "data"
    given = json.loads((data / "sandman.json").read_text())
    assert (given["on"], given["auto"]) == (True, True) and [row["model"] for row in given["helpers"]] == ["gpt-6.2-astra"]
    assert (data / "model_lists_seen.json").is_file()
    assert json.loads((Path(config.DATA_DIR) / "sandman.json").read_text())["on"] is False       # the owner's own switch is untouched
    # what the helpers did for a problem is read from that problem's own count
    assert quiz_eval._helper_use(folder, "p1") == {"sandman_asks": 0, "sandman_tokens": 0}
    (data / "sandman-usage.jsonl").write_text(
        json.dumps({"kind": "advise", "outcome": "reviewed", "prompt_tokens": 900, "completion_tokens": 100}) + "\n"
        + json.dumps({"kind": "verify", "outcome": "unavailable", "prompt_tokens": 0, "completion_tokens": 0}) + "\n"
        + json.dumps({"kind": "verify", "outcome": "reviewed", "prompt_tokens": 1500, "completion_tokens": 50}) + "\nnot json\n")
    assert quiz_eval._helper_use(folder, "p1") == {"sandman_asks": 2, "sandman_tokens": 2550}
    state = json.loads((folder / "run.json").read_text())
    state["problems"][0].update(quiz_eval._helper_use(folder, "p1"))
    shown = quiz_eval.summary(state)
    assert (shown["sandman"], shown["sandman_asks"], shown["sandman_tokens"]) == (True, 2, 2550)


def test_a_first_answer_that_comes_back_broken_stops_the_run_and_scores_nothing(tool, monkeypatch):
    run, folder = begin(monkeypatch)
    seen = []
    monkeypatch.setattr(quiz_eval, "_spawn", children({}, seen, ended="error"))
    asyncio.run(quiz_eval._run(folder))
    done = quiz_eval.load(run["id"])
    assert done["status"] == "failed" and "first answer came back broken" in done["message"] and "HTTP 400" in done["message"]
    assert not (folder / "kit" / "RESULTS.json").exists()                     # never a 0 of 3 that looks real
    assert all(p.get("pass") is None for p in done["problems"])


def test_a_problem_that_runs_out_of_time_is_stopped_and_said_so(tool, monkeypatch):
    run, folder = begin(monkeypatch, ids=["p1"], minutes=1)
    seen, killed = [], []
    monkeypatch.setattr(quiz_eval, "_spawn", children({}, seen, hang=True))
    monkeypatch.setattr(quiz_eval, "_stop_group", lambda process: killed.append(process))
    clock = iter(range(0, 100000, 100))
    monkeypatch.setattr(quiz_eval, "time", SimpleNamespace(monotonic=lambda: next(clock), strftime=time.strftime,
                                                         time=time.time))
    asyncio.run(quiz_eval._run(folder))
    done = quiz_eval.load(run["id"])
    assert len(killed) == 1 and done["problems"][0]["state"] == "timed_out" and done["problems"][0]["ended"] == "time_limit"
    assert done["status"] == "done" and done["problems"][0]["pass"] is False  # graded as it was left


def test_stop_ends_the_run_and_keeps_what_was_done(tool, monkeypatch):
    run, folder = begin(monkeypatch)
    assert quiz_eval.stop(run["id"])["id"] == run["id"] and (folder / "stop").exists()
    seen = []
    monkeypatch.setattr(quiz_eval, "_spawn", children({"p1": "ok"}, seen))
    asyncio.run(quiz_eval._run(folder))
    done = quiz_eval.load(run["id"])
    assert seen == [] and done["status"] == "stopped" and {p["state"] for p in done["problems"]} == {"stopped"}
    assert not any("pass" in p for p in done["problems"])       # DREAM-699: never run is "not run", not a failure
    assert done["message"] == "Stopped after 0 of 3 problems finished. Only those are scored."
    assert quiz_eval.stop("20200101-000000-abcdef") is None and quiz_eval.load("../../etc") is None


def served(payloads):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = payloads.get(self.path, (404, {}))
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_local_model_that_is_not_being_served_is_said_before_anything_runs(tool, monkeypatch):
    quiet = served({})
    port = quiet.server_address[1]
    quiet.shutdown()
    quiet.server_close()
    run, folder = begin(monkeypatch, provider="machx", port=port)
    seen = []
    monkeypatch.setattr(quiz_eval, "_spawn", children({}, seen))
    asyncio.run(quiz_eval._run(folder))
    done = quiz_eval.load(run["id"])
    assert seen == [] and done["status"] == "failed" and "not being served" in done["message"]
    sick = served({"/health": (503, {"status": "unhealthy", "reason": "device lost"})})
    try:
        assert quiz_eval._served(sick.server_address[1])[0] is False
    finally:
        sick.shutdown()
        sick.server_close()


def test_no_more_problems_at_once_than_the_model_server_has_lanes(tool, monkeypatch):
    server = served({"/health": (200, {"status": "ok"}), "/props": (200, {"total_slots": 1})})
    try:
        assert quiz_eval._served(server.server_address[1]) == (True, "", 1)
        run, folder = begin(monkeypatch, provider="machx", port=server.server_address[1], parallel=3)
        seen = []
        monkeypatch.setattr(quiz_eval, "_spawn", children({"p1": "ok", "p2": "ok", "p3": "ok"}, seen, slow=True))
        asyncio.run(quiz_eval._run(folder))
    finally:
        server.shutdown()
        server.server_close()
    assert quiz_eval.summary(quiz_eval.load(run["id"]))["passed"] == 3
    starts = [child["at"] for child in seen]
    assert all(later - earlier >= 0.4 for earlier, later in zip(starts, starts[1:]))       # one lane: one after another


def test_two_runs_compared_show_what_moved(tool, monkeypatch):
    first, folder = begin(monkeypatch)
    monkeypatch.setattr(quiz_eval, "_spawn", children({"p1": "ok", "p2": "ok"}, []))
    asyncio.run(quiz_eval._run(folder))
    time.sleep(1.1)                                                           # a run's id is its second
    second, folder = begin(monkeypatch)
    monkeypatch.setattr(quiz_eval, "_spawn", children({"p2": "ok", "p3": "ok"}, []))
    asyncio.run(quiz_eval._run(folder))
    both = quiz_eval.compare(second["id"], first["id"])                       # either order: older first
    assert (both["before"]["id"], both["after"]["id"]) == (first["id"], second["id"])
    assert both["fixed"] == ["p3"] and both["broke"] == ["p1"]
    assert quiz_eval.compare(first["id"], "20200101-000000-abcdef") is None
    listed = quiz_eval.status()
    assert [row["id"] for row in listed["runs"]] == [second["id"], first["id"]] and listed["latest"]["id"] == second["id"]


def test_one_problems_session_counts_what_happened_and_answers_a_question_once(tool, monkeypatch):
    run, folder = begin(monkeypatch, ids=["p1"])
    (folder / "kit" / "p1").mkdir(parents=True)
    for name in ("results", "sessions"):
        (folder / name).mkdir()
    (folder / "prompts.json").write_text(json.dumps({"p1": "Read TASK.md and do what it asks."}))
    made, Event = [], SimpleNamespace

    class Engine:
        def __init__(self, **kwargs):
            self.kwargs, self.asked, self.stopped = kwargs, [], None
            self.backend = SimpleNamespace(messages=[{"role": "user", "content": "hello"}], _text_recovered_calls=4)
            made.append(self)

        async def start(self):
            pass

        async def ask(self, text):
            self.asked.append(text)
            yield Event(kind="tool_use", data={"name": "write_file"})
            yield Event(kind="tool_result", data={"is_error": True})
            yield Event(kind="tool_use", data={"name": "run_bash"})
            yield Event(kind="tool_result", data={"is_error": False})
            yield Event(kind="assistant_done", data="Should I also add tests?" if len(self.asked) == 1 else "It is done.")
            yield Event(kind="result", data={"is_error": False, "num_turns": 3,
                                             "usage": {"prompt_tokens": 500, "completion_tokens": 40}})

        async def stop(self, consolidate=True):
            self.stopped = consolidate

    import dream.core.engine as engine_module
    monkeypatch.setattr(engine_module, "Engine", Engine)
    asyncio.run(quiz_eval._problem(folder, "p1"))
    engine = made[0]
    assert engine.kwargs["workspace"] == folder / "kit" / "p1" and engine.kwargs["mode_getter"]() == "auto"
    assert engine.asked == ["Read TASK.md and do what it asks.", quiz_eval.FINISH]       # answered once, no more
    assert engine.stopped is False                                                         # nothing goes to memory
    result = json.loads((folder / "results" / "p1.json").read_text())
    assert result == {"turns": 6, "tool_calls": 4, "failed_tool_calls": 2, "nonzero_exits": 0, "wrong_calls": 0,
                      "recovered_calls": 4, "input_tokens": 1000, "output_tokens": 80, "ended": "finished", "error": "",
                      "answered_question": True}
    saved = json.loads((folder / "sessions" / "p1.json").read_text())
    assert saved["format"] == "dream-messages" and saved["messages"] == [{"role": "user", "content": "hello"}]

    class Refused(Engine):
        async def ask(self, text):
            self.asked.append(text)
            yield Event(kind="result", data={"is_error": True, "subtype": "request_failed",
                                             "failure": {"code": "transport_error", "message": "HTTP 400"}})
    monkeypatch.setattr(engine_module, "Engine", Refused)
    asyncio.run(quiz_eval._problem(folder, "p1"))
    failed = json.loads((folder / "results" / "p1.json").read_text())
    assert failed["ended"] == "error" and failed["error"] == "transport_error · HTTP 400" and made[-1].asked == [made[-1].asked[0]]


def test_the_route_needs_the_local_token_and_says_things_plainly(tool, monkeypatch):
    from starlette.testclient import TestClient
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    monkeypatch.setattr(quiz_eval, "_spawn", Recorded)
    srv = StudioServer(EventBus())
    token = {"X-Dream-Token": srv.token}
    with TestClient(srv.app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/quiz").status_code == 401
        assert client.get("/api/quiz", headers={**token, "Origin": "https://elsewhere.example"}).status_code == 403
        first = client.get("/api/quiz", headers=token).json()
        assert first["available"] is True and len(first["problems"]) == 3 and first["active"] is None and first["runs"] == []
        refused = client.post("/api/quiz", headers=token, json={"action": "start", "settings": {"provider": "fixture"}})
        assert refused.status_code == 400 and refused.json() == {"error": "Choose a model first."}
        assert client.post("/api/quiz", headers=token, json={"action": "dance"}).status_code == 400
        started = client.post("/api/quiz", headers=token, json={"action": "start", "settings": settings()}).json()["run"]
        assert client.get("/api/quiz", headers=token).json()["active"]["id"] == started["id"]
        assert client.get("/api/quiz?run=" + started["id"], headers=token).json()["id"] == started["id"]
        assert client.get("/api/quiz?run=20200101-000000-abcdef", headers=token).status_code == 404
        assert client.post("/api/quiz", headers=token, json={"action": "stop", "id": started["id"]}).status_code == 200
        assert client.post("/api/quiz", headers=token, json={"action": "stop", "id": "x"}).status_code == 404


async def test_the_card_in_a_real_browser_one_button_plain_words_details_on_a_click(tool, monkeypatch):
    """At the owner's window size: the score at a glance, each problem's detail only on a click, two runs compared
    with a tick each, and a run in progress shown as progress with Stop."""
    from playwright.async_api import async_playwright, expect
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    from dream.local import machx
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    monkeypatch.setattr(machx, "served_model_id", lambda: "fixture-27b")
    for answers in ({"p1": "ok"}, {"p1": "ok", "p3": "ok"}):
        run, folder = begin(monkeypatch)
        monkeypatch.setattr(quiz_eval, "_spawn", children(answers, []))
        await quiz_eval._run(folder)
        await asyncio.sleep(1.1)
    monkeypatch.setattr(quiz_eval, "_spawn", Recorded)
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture-27b", session_id="quiz-ui"))
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport={"width": 2554, "height": 1338})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await page.locator("#dream-nav-nested").click()
            await page.locator("#nd-tab-evaluations").click()
            card = page.locator("#qz-card")
            await expect(card.locator(".qz-line")).to_have_text("fixture-27b · Coding quiz (3)")
            await expect(card.locator("#qz-run")).to_be_enabled()
            await expect(card.locator(".qz-score strong")).to_have_text("Passed 2 of 3")
            await expect(card.locator(".qz-score")).to_contain_text("Better than last run: +1")
            await expect(card.locator(".qz-area").first).to_contain_text("debugging")
            await expect(card.locator(".qz-area").first).to_contain_text("0 of 1")
            await expect(card.locator(".qz-detail").first).to_be_hidden()               # details only on a click
            await card.get_by_text("Each problem").click()
            await card.get_by_text("p2 · did not pass").click()
            await expect(card.locator(".qz-problem").nth(1)).to_contain_text("solution.txt is missing or wrong")
            await expect(card.locator(".qz-problem").nth(1)).to_contain_text("2 recovered from text")
            boxes = card.locator(".qz-run-row input")
            await boxes.nth(0).check()
            await boxes.nth(1).check()
            await expect(card.locator(".qz-versus")).to_contain_text("Now passing: p3")
            await expect(card.locator(".qz-versus")).to_contain_text("Nothing newly failing.")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            await card.locator("#qz-run").click()                                        # one button starts it
            await expect(page.locator("#nd-tab-agents")).to_have_attribute("aria-selected", "true")   # DREAM-699: and opens the cards
            await expect(page.locator("#qz-chip")).to_have_text("Quiz 0 / 3")
            await page.locator("#qz-chip").click()                                       # the way back to the score and Stop
            await expect(card.locator("#qz-stop")).to_be_visible()
            await expect(card.locator("#qz-run")).to_be_hidden()
            await expect(card.locator(".qz-progress")).to_contain_text("Getting the quiz ready")
            started = quiz_eval.active()
            assert started["settings"] == {"provider": "machx", "model": "fixture-27b", "ids": None, "parallel": 3,
                                           "minutes": 30, "temperature": 0.6, "thinking": False, "port": None,
                                           "effort": None, "sandman": False}       # DREAM-741: not ticked, so off
            assert await card.locator("#qz-sandman").count() == 1 and not await card.locator("#qz-sandman").is_checked()
            await card.locator("#qz-stop").click()
            await expect(card.locator(".qz-note")).to_contain_text("Stopping")
            assert (quiz_eval.runs_root() / started["id"] / "stop").exists() and errors == []
            await browser.close()
    finally:
        await server.stop()
