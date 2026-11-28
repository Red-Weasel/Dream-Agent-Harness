"""DREAM-717 (the owner, 2026-11-21: [feedback]): the DeepSWE
benchmark from the Evaluations tab. A run's tasks go one at a time, each by its own Pier process; what a task's
session does is read from the live lines Dream writes in the trial's log folder; the verdict is Pier's. Here Pier is
a stand-in program that leaves what the real one leaves. Model-free; no container is started."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.async_api import expect

from dream import deepswe_eval, quiz_eval

SIZE = dict(width=2554, height=1338)
STATIC = Path(deepswe_eval.__file__).resolve().parent / "gui" / "static"
# What Pier leaves for one trial, written by a program started the way Pier is: the trial folder named after the job,
# Dream's live lines and result under agent/dream, then the trial's own result with the verifier's rewards.
PIER = r'''#!%s
import json, os, sys, time
a = sys.argv[1:]
out, job = a[a.index("-o") + 1], a[a.index("--job-name") + 1]
plan = json.load(open(os.path.join(out, "plan.json")))[job]
open(os.path.join(out, "commands.jsonl"), "a").write(json.dumps({"argv": a, "pythonpath": os.environ.get("PYTHONPATH")}) + "\n")
trial = os.path.join(out, job, job[:12] + "__abc")
record = os.path.join(trial, "agent", "dream")
os.makedirs(record)
line = lambda **row: open(os.path.join(record, "live.jsonl"), "a").write(json.dumps({"p": "app", "at": 1, **row}) + "\n")
line(kind="status", status="running", text="the task")
line(kind="request", request_index=1, context={"used": 5800, "window": 60000})
line(kind="text_delta", request_index=1, text="Reading the repository.")
while plan.get("hold") and not os.path.exists(os.path.join(trial, "agent", "dream-control", "stop")):
    time.sleep(0.05)
line(kind="status", status="completed", text="Finished")
json.dump({"ended": "finished", "tool_calls": 7, "requests": 4, "input_tokens": 900, "output_tokens": 80}, open(os.path.join(record, "result.json"), "w"))
if plan.get("crash"):
    sys.exit(1)
rewards = {"reward": plan["reward"], "f2p_passed": plan["reward"] * 4, "f2p_total": 4, "p2p_passed": 9, "p2p_total": 9}
json.dump({"finished_at": "x", "verifier_result": {"rewards": rewards}, "exception_info": None}, open(os.path.join(trial, "result.json"), "w"))
''' % sys.executable


@pytest.fixture
def bench(tmp_path, monkeypatch):
    """A benchmark folder with three tasks, a model being served, the engine reachable, and the stand-in Pier."""
    base = tmp_path / "bench"
    for name, language in (("vulture-persistent-analysis-cache", "python"), ("a-go-task", "go"), ("b-ts-task", "typescript")):
        (base / "deep-swe" / "tasks" / name).mkdir(parents=True)
        (base / "deep-swe" / "tasks" / name / "task.toml").write_text(
            f'[metadata]\nlanguage = "{language}"\n[environment]\ndocker_image = "registry.example/bench:{name}-v1"\n')
    (base / "jobs").mkdir()
    program = tmp_path / "pier"
    program.write_text(PIER)
    program.chmod(0o755)
    monkeypatch.setenv("DREAM_DEEPSWE_HOME", str(base))
    monkeypatch.setattr(deepswe_eval, "pier", lambda: str(program))
    monkeypatch.setattr(deepswe_eval, "_served_model", lambda: "fixture-27b")
    monkeypatch.setattr(deepswe_eval, "_reachable", lambda url: True)
    monkeypatch.setattr(deepswe_eval, "served_shape", lambda: {"lanes": 4, "context": 75000})
    monkeypatch.setattr(deepswe_eval, "room_gb", lambda: 51.0)
    built = []
    monkeypatch.setattr(deepswe_eval.subprocess, "run", lambda command, **kw: built.append(command) or subprocess.CompletedProcess(command, 0, "", ""))
    return SimpleNamespace(base=base, built=built)


def begin(monkeypatch, tasks, plan):
    started = []
    monkeypatch.setattr(deepswe_eval, "_spawn", lambda command, **kw: started.append(command) or type("P", (), {"pid": os.getpid()})())
    run = deepswe_eval.start({"tasks": tasks})
    folder = deepswe_eval._folder(run["id"])
    (folder / "plan.json").write_text(json.dumps(plan))
    assert started == [[sys.executable, "-m", "dream.deepswe_eval", "run", str(folder)]]
    monkeypatch.setattr(deepswe_eval, "_spawn", subprocess.Popen)
    return run, folder


def test_the_tab_is_told_what_is_here_and_what_would_be_measured(bench):
    said = deepswe_eval.status()
    assert said["available"] and said["why"] == "" and said["model"] == "fixture-27b"
    assert [(row["id"], row["language"]) for row in said["tasks"]] == [
        ("a-go-task", "go"), ("b-ts-task", "typescript"), ("vulture-persistent-analysis-cache", "python")]
    assert said["trio"] == ["vulture-persistent-analysis-cache", "a-go-task", "b-ts-task"]      # one of each for a first look
    assert said["active"] is None and said["runs"] == [] and said["latest"] is None
    assert said["served"] == {"lanes": 4, "context": 75000} and said["sampling"]["top_k"] == 20      # DREAM-718


def test_without_the_benchmark_the_tab_says_so_and_nothing_starts(tmp_path, monkeypatch):
    monkeypatch.setenv("DREAM_DEEPSWE_HOME", str(tmp_path / "nowhere"))
    assert deepswe_eval.status()["available"] is False
    assert "not set up" in deepswe_eval.status()["why"]
    with pytest.raises(ValueError, match="not set up"):
        deepswe_eval.start({"tasks": ["x"]})


def test_a_run_is_refused_in_plain_words_when_it_could_not_work(bench, monkeypatch):
    with pytest.raises(ValueError, match="Choose at least one task"):
        deepswe_eval.start({"tasks": []})
    with pytest.raises(ValueError, match="not in the benchmark"):
        deepswe_eval.start({"tasks": ["../../etc"]})
    monkeypatch.setattr(deepswe_eval, "_reachable", lambda url: False)
    with pytest.raises(ValueError, match="forwarding container"):
        deepswe_eval.start({"tasks": ["a-go-task"]})
    monkeypatch.setattr(deepswe_eval, "_reachable", lambda url: True)
    monkeypatch.setattr(deepswe_eval, "_served_model", lambda: "")
    with pytest.raises(ValueError, match="Load a model first"):
        deepswe_eval.start({"tasks": ["a-go-task"]})
    assert deepswe_eval.runs() == []                                           # nothing was left behind


def test_the_tasks_run_one_at_a_time_and_each_gets_pier_s_own_verdict(bench, monkeypatch):
    run, folder = begin(monkeypatch, ["a-go-task", "b-ts-task", "vulture-persistent-analysis-cache"],
                        {"a-go-task": {"reward": 1}, "b-ts-task": {"reward": 0}, "vulture-persistent-analysis-cache": {"crash": True}})
    with pytest.raises(ValueError, match="already going"):
        deepswe_eval.start({"tasks": ["a-go-task"]})
    deepswe_eval._run(folder)
    done = deepswe_eval.load(run["id"])
    assert done["status"] == "done"
    rows = {row["id"]: row for row in done["tasks"]}
    assert (rows["a-go-task"]["state"], rows["a-go-task"]["pass"]) == ("passed", True)
    assert (rows["b-ts-task"]["state"], rows["b-ts-task"]["pass"]) == ("failed", False)
    assert rows["vulture-persistent-analysis-cache"]["state"] == "error"       # Pier left no result: never a failure of the model
    assert "pass" not in rows["vulture-persistent-analysis-cache"]
    assert (rows["a-go-task"]["tool_calls"], rows["a-go-task"]["input_tokens"], rows["a-go-task"]["f2p_total"]) == (7, 900, 4)
    assert deepswe_eval.summary(done) | {"seconds": 0, "created": ""} == {
        "id": run["id"], "created": "", "status": "done", "message": "", "model": "fixture-27b", "effort": "xhigh", "passed": 1, "of": 3,
        "ran": 2, "finished": 3, "input_tokens": 2700, "output_tokens": 240, "seconds": 0}
    # Dream was packed for the containers only if its code changed; Pier was started once per task, in order,
    # with Dream's agent, the engine's address for containers, and the benchmark's own sampling
    assert bench.built and bench.built[0][-1] == "--if-stale"
    # DREAM-721: after each task its own images go, by exact name and never forced: the trial's two and its base image
    removed = [command for command in bench.built if command[:2] == ["docker", "rmi"]]
    assert removed[:3] == [["docker", "rmi", "a-go-task__abc-main"], ["docker", "rmi", "a-go-task__abc-pier-egress-proxy"],
                           ["docker", "rmi", "registry.example/bench:a-go-task-v1"]]
    assert len(removed) == 9 and all(len(command) == 3 for command in removed) and rows["a-go-task"]["images_removed"] == 3
    commands = [json.loads(line) for line in (folder / "commands.jsonl").read_text().splitlines()]
    assert [c["argv"][c["argv"].index("--job-name") + 1] for c in commands] == ["a-go-task", "b-ts-task", "vulture-persistent-analysis-cache"]
    first = commands[0]["argv"]
    assert first[first.index("-p") + 1] == str(bench.base / "deep-swe" / "tasks" / "a-go-task")
    assert first[first.index("--agent-import-path") + 1] == "dream_pier_agent:DreamAgent" and first[first.index("-n") + 1] == "1"
    assert first[first.index("-m") + 1] == "machx/fixture-27b"
    # DREAM-718: the benchmark's published sampling, in full, so no default of Dream's or the engine's decides it
    assert {"engine_url=http://172.17.0.1/v1", "temperature=1.0", "top_p=0.95", "top_k=20", "min_p=0.0",
            "repeat_penalty=1.0", "presence_penalty=0.0", "frequency_penalty=0.0", "thinking=true"} <= set(first)
    assert done["settings"]["top_k"] == 20 and done["settings"]["repeat_penalty"] == 1.0
    # DREAM-723: the effort is the run's own setting, the published level unless another is chosen, and is recorded
    assert "effort=xhigh" in first and done["settings"]["effort"] == "xhigh" and deepswe_eval.summary(done)["effort"] == "xhigh"
    assert commands[0]["pythonpath"].split(os.pathsep)[0].endswith("scripts/deepswe")


def test_the_live_lines_come_task_after_task_with_the_verdict_after_each(bench, monkeypatch):
    run, folder = begin(monkeypatch, ["a-go-task", "b-ts-task"], {"a-go-task": {"reward": 1}, "b-ts-task": {"reward": 0}})
    deepswe_eval._run(folder)
    first = deepswe_eval.live(run["id"], "")
    assert first["model"] == "fixture-27b" and first["next"] == "2.0"
    told = [(e["p"], e["kind"], e.get("status")) for e in first["events"]]
    assert told == [("a-go-task", "status", "running"), ("a-go-task", "request", None), ("a-go-task", "text_delta", None),
                    ("a-go-task", "status", "unknown"), ("a-go-task", "status", "completed"),
                    ("b-ts-task", "status", "running"), ("b-ts-task", "request", None), ("b-ts-task", "text_delta", None),
                    ("b-ts-task", "status", "unknown"), ("b-ts-task", "status", "failed")]
    texts = [e["text"] for e in first["events"] if e["kind"] == "status"]
    assert texts[1] == "Finished · waiting to be checked"                       # a session's end is not the outcome
    assert texts[2] == "Passed · 4 of 4 new tests pass · 9 of 9 existing tests still pass"
    assert texts[5] == "Did not pass · 0 of 4 new tests pass · 9 of 9 existing tests still pass"
    assert deepswe_eval.live(run["id"], first["next"])["events"] == []          # nothing twice
    assert deepswe_eval.live("20260101-000000-abcdef") is None
    assert deepswe_eval.transcript(run["id"], "a-go-task") is None              # the stand-in left no conversation


def test_one_task_is_paused_and_stopped_and_the_run_is_stopped(bench, monkeypatch):
    run, folder = begin(monkeypatch, ["a-go-task", "b-ts-task"], {"a-go-task": {"reward": 1, "hold": True}, "b-ts-task": {"reward": 1}})
    job = threading.Thread(target=deepswe_eval._run, args=(folder,))
    job.start()
    try:
        def row():
            return deepswe_eval.load(run["id"])["tasks"][0]
        for _ in range(400):
            if row()["state"] == "running":
                break
            time.sleep(0.05)
        assert row()["state"] == "running"
        waiting = deepswe_eval.live(run["id"], "")
        assert waiting["next"].startswith("0.") and waiting["events"][-1]["kind"] == "text_delta"   # it waits on this task
        trial = deepswe_eval._trial(folder, "a-go-task")
        assert deepswe_eval.control(run["id"], "a-go-task", "pause") == {"id": run["id"], "task": "a-go-task", "action": "pause"}
        assert (trial / "agent" / "dream-control" / "pause").exists()
        deepswe_eval.control(run["id"], "a-go-task", "resume")
        assert not (trial / "agent" / "dream-control" / "pause").exists()
        with pytest.raises(ValueError, match="not working right now"):
            deepswe_eval.control(run["id"], "b-ts-task", "pause")
        assert deepswe_eval.control(run["id"], "no-such-task", "pause") is None
        deepswe_eval.stop(run["id"])                                            # the whole run: the task working is ended
    finally:
        (folder / "stop").write_text("stop\n")
        job.join(timeout=150)
    done = deepswe_eval.load(run["id"])
    assert done["status"] == "stopped" and [r["state"] for r in done["tasks"]] == ["stopped", "stopped"]
    assert done["message"] == "Stopped after 0 of 2 tasks were checked."


def test_a_run_stops_before_the_drive_fills_and_keeps_what_was_checked(bench, monkeypatch):
    run, folder = begin(monkeypatch, ["a-go-task", "b-ts-task"], {"a-go-task": {"reward": 1}, "b-ts-task": {"reward": 1}})
    room = iter([51.0, 9.4])
    monkeypatch.setattr(deepswe_eval, "room_gb", lambda: next(room))
    deepswe_eval._run(folder)
    done = deepswe_eval.load(run["id"])
    assert done["status"] == "stopped" and [row["state"] for row in done["tasks"]] == ["passed", "stopped"]
    assert done["message"].startswith("Stopped: only 9 GB is free on the drive Docker uses")
    assert not (folder / "b-ts-task").exists()                                  # the second task was never started


def test_the_effort_chosen_for_a_run_reaches_every_task_and_a_wrong_one_is_refused(bench, monkeypatch):
    with pytest.raises(ValueError, match="thinking effort must be one of: xhigh, high, medium, low"):
        deepswe_eval.start({"tasks": ["a-go-task"], "effort": "max"})
    started = []
    monkeypatch.setattr(deepswe_eval, "_spawn", lambda command, **kw: started.append(command) or type("P", (), {"pid": os.getpid()})())
    run = deepswe_eval.start({"tasks": ["a-go-task", "b-ts-task"], "effort": "medium"})
    folder = deepswe_eval._folder(run["id"])
    (folder / "plan.json").write_text(json.dumps({"a-go-task": {"reward": 1}, "b-ts-task": {"reward": 1}}))
    monkeypatch.setattr(deepswe_eval, "_spawn", subprocess.Popen)
    deepswe_eval._run(folder)
    commands = [json.loads(line)["argv"] for line in (folder / "commands.jsonl").read_text().splitlines()]
    assert len(commands) == 2 and all("effort=medium" in command for command in commands)
    assert deepswe_eval.load(run["id"])["settings"]["effort"] == "medium"
    assert deepswe_eval.status()["efforts"] == ["xhigh", "high", "medium", "low"]


def test_a_run_can_be_told_to_keep_its_images(bench, monkeypatch):
    run, folder = begin(monkeypatch, ["a-go-task"], {"a-go-task": {"reward": 1}})
    record = json.loads((folder / "run.json").read_text())
    record["settings"]["keep_images"] = True
    (folder / "run.json").write_text(json.dumps(record))
    deepswe_eval._run(folder)
    assert not [command for command in bench.built if command[:2] == ["docker", "rmi"]]


def test_the_tasks_not_done_yet_are_the_ones_never_checked_after_a_whole_session(bench, monkeypatch):
    """DREAM-722: a task whose session broke off (one garbled call ended it) is run again; one that was checked
    after its session ran to its end is done, pass or fail; a later run's result replaces an earlier one."""
    assert deepswe_eval.status()["remaining"] == ["a-go-task", "b-ts-task", "vulture-persistent-analysis-cache"]
    run, folder = begin(monkeypatch, ["a-go-task", "b-ts-task", "vulture-persistent-analysis-cache"], {})
    record = json.loads((folder / "run.json").read_text())
    record["status"] = "done"
    record["tasks"][0].update(state="failed", **{"pass": False}, session="error")       # broke off on a bad call
    record["tasks"][1].update(state="failed", **{"pass": False}, session="finished")    # a real failure
    record["tasks"][2].update(state="passed", **{"pass": True}, session="finished")
    (folder / "run.json").write_text(json.dumps(record))
    said = deepswe_eval.status()
    assert said["remaining"] == ["a-go-task"]
    assert said["overall"] == {"done": 2, "passed": 1, "of": 3}
    later = deepswe_eval._folder("20991231-235959-abcdef")
    later.mkdir()
    (later / "run.json").write_text(json.dumps({"id": "20991231-235959-abcdef", "status": "done", "tasks": [
        {"id": "b-ts-task", "state": "passed", "pass": True, "session": "finished"},
        {"id": "a-go-task", "state": "stopped"}]}))
    assert deepswe_eval.status()["overall"] == {"done": 2, "passed": 2, "of": 3}
    assert deepswe_eval.status()["remaining"] == ["a-go-task"]


def test_a_run_whose_runner_is_gone_is_shown_as_cut_off(bench, monkeypatch):
    run, folder = begin(monkeypatch, ["a-go-task"], {})
    record = json.loads((folder / "run.json").read_text())
    record["runner_pid"] = 2 ** 22 + 12345                                      # no such process
    (folder / "run.json").write_text(json.dumps(record))
    assert deepswe_eval.load(run["id"])["status"] == "stopped"
    assert deepswe_eval.active() is None


def test_the_quiz_and_the_benchmark_keep_their_own_workers_and_controls():
    nested, quiz = (STATIC / "nested.js").read_text(), (STATIC / "quiz-eval.js").read_text()
    assert "N.dropExternal('quiz-')" in quiz                                    # a new quiz clears the quiz's workers only
    assert "setExternalControl:(fn,prefix)=>" in nested and "function dropExternal(prefix)" in nested
    page = (STATIC / "index.html").read_text()
    assert page.index("/assets/quiz-eval.js") < page.index("/assets/deepswe-eval.js")


@pytest.mark.asyncio
async def test_a_task_is_a_worker_in_the_list_and_its_score_is_in_evaluations(bench, monkeypatch):
    from playwright.async_api import async_playwright
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    from dream.local import machx
    monkeypatch.setattr(machx, "served_model_id", lambda: "fixture-27b")
    monkeypatch.setattr(quiz_eval, "quiz_tool", lambda: None)
    run, folder = begin(monkeypatch, ["a-go-task"], {})
    trial = folder / "a-go-task" / "a-go-task__abc"
    (trial / "agent" / "dream").mkdir(parents=True)
    said = quiz_eval._Live(trial / "agent" / "dream", "app")
    said.write(kind="status", status="running", text="the task")
    said.write(kind="request", request_index=1, context={"used": 5800, "window": 60000},
               speed={"gen": 62.44, "prefill": 1850.2, "exact": True})          # DREAM-724
    # DREAM-727: a command that ran and ended with an error code, and a call that was refused
    said.write(kind="tool_use", request_index=1, data={"id": "call_chatcmpl_1", "name": "run_bash", "input": {"command": "pytest -q"}})
    said.write(kind="tool_result", request_index=1, data={"id": "call_chatcmpl_1", "is_error": True, "content": "(exit 1) — FAILED\n2 failed, 40 passed"})
    said.write(kind="tool_use", request_index=1, data={"id": "call_chatcmpl_1", "name": "grep", "input": {"pattern": "x", "paths": "src"}})
    said.write(kind="tool_result", request_index=1, data={"id": "call_chatcmpl_1", "is_error": True, "content": "Invalid arguments for grep: nothing ran."})
    said.write(kind="text_delta", request_index=1, text="Reading the repository.")
    record = json.loads((folder / "run.json").read_text())
    record.update(status="running")
    record["tasks"][0].update(state="running", started_at=time.time() - 65, trial=trial.name)
    (folder / "run.json").write_text(json.dumps(record))
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture-27b", session_id="deepswe-view"))
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport=SIZE)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await page.locator("#dream-nav-nested").click()
            row = page.locator(f'.nd-item[data-run-id="deepswe-{run["id"]}-a-go-task"]')
            await expect(row.locator(".nd-cnum")).to_have_text("5,800 / 60,000 · 10%")        # the task's own context
            await expect(row.locator(".nd-l2")).to_have_text("Reading the repository.")
            await expect(row.locator(".nd-speed")).to_have_text("62.4 tok/s · prefill 1,850 tok/s")   # DREAM-724: its latest request
            await expect(page.locator("#ds-chip")).to_have_text("DeepSWE 0 / 1")
            await row.locator("[data-ctl=agent_pause]").click()
            await expect(row.locator(".nd-state")).to_have_text("Pausing")
            assert (trial / "agent" / "dream-control" / "pause").exists()
            feed = page.locator(f'.nd-win[data-run-id="deepswe-{run["id"]}-a-go-task"]')
            # DREAM-727: the command that ended with an error code says its code, in amber; only the refused call is Failed
            await expect(feed.locator(".nd-badge.nd-warn")).to_have_text("Exit 1")
            await expect(feed.locator(".nd-badge.nd-bad")).to_have_text("Failed")
            assert "A benchmark task works alone" in await feed.locator(".nd-say-note").inner_text()
            # the session ends, Pier checks it, the run is done: the score is in Evaluations
            said.write(kind="status", status="completed", text="Finished")
            record["tasks"][0].update(state="passed", **{"pass": True}, f2p_passed=4, f2p_total=4, p2p_passed=9, p2p_total=9, seconds=70,
                                      session="finished", gen_tokens=5830, gen_seconds=100.0, gen_tps=58.3,
                                      prefill_tokens=179000, prefill_seconds=100.0, prefill_tps=1790, speed_exact=True)
            record.update(status="done", seconds=71)
            (folder / "run.json").write_text(json.dumps(record))
            await page.locator("#nd-tab-evaluations").click()
            await expect(page.locator("#ds-card .qz-score strong")).to_have_text("Passed 1 of 1")
            # DREAM-722: one task is done, so the two not done yet are the choice offered, and the standing is said
            await expect(page.locator("#ds-tasks")).to_have_value("remaining")
            await expect(page.locator("#ds-card .qz-line")).to_have_text("fixture-27b · DeepSWE (2 tasks)")
            await expect(page.locator("#ds-overall")).to_have_text("The whole benchmark so far: passed 1 of the 1 task done · 2 of 3 still to run.")
            await expect(page.locator("#ds-run")).to_be_visible()
            # DREAM-718: how the model is loaded is said before Run, as a warning; Run stays available
            await expect(page.locator("#ds-loaded")).to_contain_text("Your model is loaded with 4 lanes, 75,000 tokens of context for each task.")
            await expect(page.locator("#ds-loaded")).to_contain_text("It will still run as it is.")
            await expect(page.locator("#ds-loaded")).to_contain_text("top-k 20, no repetition penalty, thinking on), at xhigh thinking effort.")
            # DREAM-723: the effort is chosen in the box; a lower one is said to be faster and not comparable
            assert await page.locator("#ds-effort option").all_inner_texts() == ["xhigh (the published runs' level)", "high", "medium", "low"]
            await page.locator("#ds-effort").select_option("medium")
            await expect(page.locator("#ds-loaded")).to_contain_text("except the thinking effort: medium instead of xhigh. That is faster, and the score no longer compares directly with published ones.")
            await expect(page.locator("#ds-run")).to_be_enabled()
            await expect(page.locator("#ds-chip")).to_be_hidden()
            await page.locator("#ds-card .qz-problems > summary").click()
            await expect(page.locator("#ds-card .qz-problem summary")).to_have_text("✓ a-go-task · passed")
            # DREAM-724: the run's speeds beside its score, and the task's among its facts
            await expect(page.locator("#ds-card .qz-score .qz-meta")).to_contain_text("58.3 tok/s · prefill 1,790 tok/s")
            await page.locator("#ds-card .qz-problem summary").click()
            await expect(page.locator("#ds-card .qz-problem")).to_contain_text("58.3 tok/s · prefill 1,790 tok/s")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert errors == []
            await browser.close()
    finally:
        said.close()
        await server.stop()
