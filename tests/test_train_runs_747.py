"""DREAM-747 (the owner, 2026-11-23: [feedback]; [feedback]). Training a local model from Dream: the Train view beside Evaluations, and the module that starts the
engine's training command and watches a run. The engine's command is a stand-in program here that keeps the same
promises (a probe line, a metrics file, a new model folder, exit codes, a clean stop). No model, no graphics card."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from dream import config, train_runs

SIZE = dict(width=2554, height=1338)
TRAINER = r'''
import argparse, json, os, signal, sys, time
p = argparse.ArgumentParser()
p.add_argument("--probe", action="store_true")
for flag in ("--model", "--data", "--eval", "--out", "--metrics"):
    p.add_argument(flag)
p.add_argument("--max-steps", type=int)
p.add_argument("--max-examples", type=int)
a = p.parse_args()
name = os.path.basename(a.model.rstrip("/"))
if a.probe:
    known = "inkling" in name.lower()
    print(json.dumps({"arch": "inkling2" if known else "qwen35", "supported": known, "needs_gib_per_card": 14.2 if known else None,
                      "reason": "" if known else "there is no trainer for the qwen35 architecture yet"}))
    sys.exit(0)
folder = os.path.dirname(a.metrics)
json.dump(sys.argv[1:], open(os.path.join(folder, "args.json"), "w"))
stopping = []
signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
note = os.path.join(os.path.dirname(a.data), "plan.txt")
def plan_now():
    try:
        return open(note).read().strip()
    except OSError:
        return ""
plan = plan_now()
steps = a.max_steps or 6
with open(a.metrics, "a") as metrics:
    for step in range(1, steps + 1):
        row = {"step": step, "loss": round(2.0 / step, 4), "learning_rate": 0.0001, "elapsed_seconds": step * 0.5,
               "tokens_per_second": 2300.0, "eta_seconds": (steps - step) * 60.0}
        if a.eval and step % 2 == 0:
            row["eval_success_rate"] = round(step / steps, 3)
        metrics.write(json.dumps(row) + "\n")
        metrics.flush()
        if plan == "fail" and step == 2:
            print("loading\nout of memory on card 1", file=sys.stderr)
            sys.exit(3)
        while plan_now() == "hold" and not stopping:        # a test holds a step open by leaving this note
            time.sleep(0.05)
        if stopping:
            break
        time.sleep(0.03)
os.makedirs(a.out)
open(os.path.join(a.out, "model.safetensors"), "w").write("weights")
'''


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A data folder of its own, the stand-in trainer, two models (one the stand-in can train) and data files."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "dream-data")
    trainer = tmp_path / "engine" / "machx_train.py"
    trainer.parent.mkdir()
    trainer.write_text(TRAINER)
    monkeypatch.setenv(train_runs.TOOL_ENV, str(trainer))
    monkeypatch.delenv("DREAM_NESTED_LAYOUT", raising=False)
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    models = tmp_path / "models"
    rows = []
    for name, size in (("Inkling-2-Mini", 9.4), ("Qwen3.8-27B-Q4", 16.8)):
        (models / name).mkdir(parents=True)
        rows.append({"name": name, "path": str(models / name), "folder": str(models / name), "size_gb": size, "volume": "home"})
    monkeypatch.setattr(train_runs, "models", lambda: [dict(row) for row in sorted(rows, key=lambda r: r["name"].lower())])
    monkeypatch.setattr(train_runs, "_serving", lambda: None)
    monkeypatch.setattr(train_runs, "_cards", lambda: [])                 # DREAM-753: tests never read real hardware
    train_runs._PROBED.clear()
    sets = tmp_path / "sets" / "mine"
    sets.mkdir(parents=True)
    (sets / "lessons.jsonl").write_text("".join(json.dumps({"messages": [{"role": "user", "content": f"q{n}"}]}) + "\n" for n in range(40)))
    (sets / "held-out.jsonl").write_text("".join(json.dumps({"messages": []}) + "\n" for _ in range(5)))
    (sets / "notes.txt").write_text("not data")
    (sets / "broken.jsonl").write_text("this is not json\n")
    (sets / "empty.jsonl").write_text("")
    (sets / ".hidden").mkdir()
    (sets / "older").mkdir()
    return tmp_path


def wait_for(run_id, *states, seconds=20):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        run = train_runs.load(run_id)
        if run and run["status"] in states:
            return run
        time.sleep(0.05)
    raise AssertionError(f"the run did not reach {states}: {train_runs.load(run_id)}")


def settings(home, **more):
    return {"model": str(home / "models" / "Inkling-2-Mini"), "data": str(home / "sets" / "mine" / "lessons.jsonl"), **more}


def test_the_engine_says_which_models_it_can_train_and_dream_says_when_the_command_is_missing(home, monkeypatch):
    can = train_runs.probe(str(home / "models" / "Inkling-2-Mini"))
    assert can == {"supported": True, "reason": "", "arch": "inkling2", "needs_gib_per_card": 14.2, "installed": True}
    cannot = train_runs.probe(str(home / "models" / "Qwen3.8-27B-Q4"))
    assert (cannot["supported"], cannot["reason"]) == (False, "there is no trainer for the qwen35 architecture yet")
    assert train_runs.probe(str(home / "models" / "gone"))["reason"] == "That model is no longer where it was."
    assert train_runs.status()["available"] is True and train_runs.status()["why"] == ""
    monkeypatch.setenv(train_runs.TOOL_ENV, str(home / "nowhere"))
    missing = train_runs.probe(str(home / "models" / "Inkling-2-Mini"))
    assert missing["installed"] is False and missing["reason"].startswith("The engine's training command (machx-train) is not installed")
    said = train_runs.status()
    assert said["available"] is False and said["why"] == train_runs.NO_TOOL and [m["name"] for m in said["models"]] == ["Inkling-2-Mini", "Qwen3.8-27B-Q4"]
    with pytest.raises(ValueError, match="not installed on this computer yet"):
        train_runs.start(settings(home))


def test_a_data_file_is_picked_by_looking_and_nothing_of_it_is_shown(home):
    folder = home / "sets" / "mine"
    seen = train_runs.browse(str(folder))
    assert seen["path"] == str(folder) and seen["parent"] == str(home / "sets") and seen["folders"] == ["older"]      # nothing hidden
    assert [(f["name"], f["path"]) for f in seen["files"]] == [                                                        # data files only
        ("broken.jsonl", str(folder / "broken.jsonl")), ("empty.jsonl", str(folder / "empty.jsonl")),
        ("held-out.jsonl", str(folder / "held-out.jsonl")), ("lessons.jsonl", str(folder / "lessons.jsonl"))]
    assert seen["places"][0]["name"] == "Home" and seen["recent"] == []
    assert train_runs.browse(str(folder / "lessons.jsonl"))["path"] == str(folder)                # a file named: its folder
    assert train_runs.look(str(folder / "lessons.jsonl")) == {"path": str(folder / "lessons.jsonl"), "name": "lessons.jsonl",
                                                              "examples": 40, "ok": True, "why": ""}
    assert train_runs.look(str(folder / "broken.jsonl"))["why"] == "This does not look like training data: each line has to be one example."
    assert train_runs.look(str(folder / "empty.jsonl"))["why"] == "This file is empty."
    with pytest.raises(ValueError, match="ends in .jsonl"):
        train_runs.look(str(folder / "notes.txt"))


def test_a_run_from_start_to_a_new_model_with_its_numbers_on_the_way(home):
    sets = home / "sets" / "mine"
    run = train_runs.start(settings(home, eval=str(sets / "held-out.jsonl"), max_steps=6, max_examples=30))
    assert run["status"] == "starting" and run["examples"] == 40 and run["model"]["arch"] == "inkling2"
    out = Path(run["out"])
    assert out.parent == home / "models" and out.name.startswith("Inkling-2-Mini-trained-") and not out.exists()
    with pytest.raises(ValueError, match="already going"):
        train_runs.start(settings(home))
    done = wait_for(run["id"], "finished", "failed", "stopped")
    assert done["status"] == "finished" and done["message"] == "" and (out / "model.safetensors").is_file()
    assert not any((home / "models" / "Inkling-2-Mini").iterdir())                    # the model it started from is untouched
    sent = json.loads((train_runs.runs_root() / run["id"] / "args.json").read_text())
    assert sent == ["--model", str(home / "models" / "Inkling-2-Mini"), "--data", str(sets / "lessons.jsonl"), "--out", str(out),
                    "--metrics", str(train_runs.runs_root() / run["id"] / "metrics.jsonl"), "--eval", str(sets / "held-out.jsonl"),
                    "--max-steps", "6", "--max-examples", "30"]
    live = train_runs.live(run["id"], 0)
    assert [p["step"] for p in live["points"]] == [1, 2, 3, 4, 5, 6] and live["points"][0]["loss"] == 2.0
    assert live["points"][1]["eval_success_rate"] == 0.333 and "eval_success_rate" not in live["points"][0]
    assert live["points"][-1] == {"step": 6, "loss": 0.3333, "learning_rate": 0.0001, "elapsed_seconds": 3.0,
                                  "eval_success_rate": 1.0, "tokens_per_second": 2300.0, "eta_seconds": 0.0}
    assert train_runs.live(run["id"], live["after"])["points"] == []                  # only what is new since the last read
    row = train_runs.runs()[0]
    assert (row["status"], row["model"], row["data"], row["out_name"], row["last"]["step"]) == (
        "finished", "Inkling-2-Mini", "lessons.jsonl", out.name, 6)
    assert train_runs.status()["active"] is None
    # the file is offered first next time, and the folder it was in is where looking starts
    assert [f["name"] for f in train_runs.recent()] == ["held-out.jsonl", "lessons.jsonl"] or [f["name"] for f in train_runs.recent()] == ["lessons.jsonl", "held-out.jsonl"]
    assert train_runs.browse()["path"] == str(sets)


def test_stop_asks_the_trainer_to_stop_at_its_next_step_and_a_failure_says_why_in_the_engines_words(home):
    sets = home / "sets" / "mine"
    (sets / "plan.txt").write_text("hold")
    run = train_runs.start(settings(home))
    wait_for(run["id"], "running")
    until = time.monotonic() + 10
    while not train_runs.live(run["id"], 0)["points"] and time.monotonic() < until:
        time.sleep(0.05)
    assert train_runs.status()["active"]["id"] == run["id"]
    train_runs.stop(run["id"])
    stopped = wait_for(run["id"], "stopped", "finished", "failed")
    assert (stopped["status"], stopped["message"]) == ("stopped", "Stopped. What it had learned so far is in the new model's folder.")
    (sets / "plan.txt").write_text("fail")
    failed = wait_for(train_runs.start(settings(home))["id"], "failed", "finished")
    assert (failed["status"], failed["message"]) == ("failed", "The training did not finish: out of memory on card 1")
    assert not Path(failed["out"]).exists()


def test_what_stands_in_the_way_is_said_before_anything_is_started(home, monkeypatch):
    sets = home / "sets" / "mine"
    for wrong, said in (({"model": ""}, "Choose a model first."), ({"model": "/elsewhere"}, "That model is not one of the models on this computer."),
                        ({"data": ""}, "Choose the training data first."), ({"data": str(sets / "broken.jsonl")}, "This does not look like training data"),
                        ({"eval": str(sets / "empty.jsonl")}, "The held-out file: This file is empty."),
                        ({"max_steps": 0}, "Stop after steps has to be a whole number, or left empty."),
                        ({"max_examples": "many"}, "Use at most examples has to be a whole number, or left empty."),
                        ({"model": str(home / "models" / "Qwen3.8-27B-Q4")},
                         "This model cannot be trained yet: there is no trainer for the qwen35 architecture yet")):
        with pytest.raises(ValueError, match=said):
            train_runs.start(settings(home, **wrong))
    monkeypatch.setattr(train_runs, "_serving", lambda: "Qwen3.8-Flash")
    with pytest.raises(ValueError, match="Qwen3.8-Flash is loaded in Dream and is using the graphics cards. Unload it, then start the training."):
        train_runs.start(settings(home))
    assert train_runs.runs() == [] and train_runs.status()["loaded"] == "Qwen3.8-Flash"       # nothing was started


def test_the_route_needs_the_local_token_and_says_things_plainly(home):
    from starlette.testclient import TestClient
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    srv = StudioServer(EventBus())
    token = {"X-Dream-Token": srv.token}
    sets = home / "sets" / "mine"
    with TestClient(srv.app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/train").status_code == 401
        assert client.get("/api/train", headers={**token, "Origin": "https://elsewhere.example"}).status_code == 403
        first = client.get("/api/train", headers=token).json()
        assert first["available"] is True and [m["name"] for m in first["models"]] == ["Inkling-2-Mini", "Qwen3.8-27B-Q4"] and first["runs"] == []
        assert client.get("/api/train", headers=token, params={"probe": str(home / "models" / "Inkling-2-Mini")}).json()["supported"] is True
        assert client.get("/api/train", headers=token, params={"browse": str(sets)}).json()["folders"] == ["older"]
        assert client.get("/api/train", headers=token, params={"look": str(sets / "lessons.jsonl")}).json()["examples"] == 40
        refused = client.get("/api/train", headers=token, params={"look": str(sets / "notes.txt")})
        assert refused.status_code == 400 and refused.json() == {"error": "Choose a data file that ends in .jsonl."}
        refused = client.post("/api/train", headers=token, json={"action": "start", "settings": {"model": ""}})
        assert refused.status_code == 400 and refused.json() == {"error": "Choose a model first."}
        assert client.post("/api/train", headers=token, json={"action": "dance"}).status_code == 400
        started = client.post("/api/train", headers=token, json={"action": "start", "settings": settings(home, max_steps=3)}).json()["run"]
        wait_for(started["id"], "finished")
        live = client.get("/api/train", headers=token, params={"live": started["id"], "after": 0}).json()
        assert live["run"]["status"] == "finished" and len(live["points"]) == 3
        assert client.get("/api/train", headers=token, params={"live": "20200101-000000-abcdef"}).status_code == 404
        assert client.post("/api/train", headers=token, json={"action": "stop", "id": "x"}).status_code == 404


async def test_the_train_view_in_a_real_browser_three_choices_one_button_and_the_run_live(home):
    """At the owner's window size: Train sits beside Evaluations; a model the engine cannot train says why; the data
    file is picked by looking through folders; Start; the step, loss, speed and time left; the new model's name."""
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    sets = home / "sets" / "mine"
    (sets / "plan.txt").write_text("hold")
    Path(config.DATA_DIR).mkdir(parents=True, exist_ok=True)
    (Path(config.DATA_DIR) / "train.json").write_text(json.dumps({"folder": str(home / "sets")}))     # where he last picked a file
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture-27b", session_id="train-view"))
    url = await server.start()
    shots = os.environ.get("DREAM_747_SHOTS")
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport=SIZE)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await page.locator("#dream-nav-nested").click()
            assert await page.locator(".nd-tabs [role=tab]").all_inner_texts() == ["Agents", "Missions", "Evaluations", "Train"]
            await page.locator("#nd-tab-train").click()
            panel = page.locator("#nd-train")
            await expect(panel).to_be_visible()
            await expect(page.locator("#nd-evaluations")).to_be_hidden()
            await expect(panel.locator("h2")).to_have_text("Train")
            assert await panel.locator(".tr-step-head strong").all_inner_texts() == ["Model", "Training data", "How much"]
            start = panel.locator("#tr-start")
            await expect(start).to_be_disabled()
            # 1: only what the engine can train is offered (DREAM-750); the others are counted, not listed
            await expect(panel.locator("#tr-model option")).to_have_text(["Choose a model…", "Inkling-2-Mini — Original · 9.4 GB"])
            await expect(panel.locator("#tr-more")).to_contain_text("1 other model on this computer cannot be trained yet.")
            await panel.locator("#tr-model").select_option(label="Inkling-2-Mini — Original · 9.4 GB")
            await expect(panel.locator("#tr-model-said")).to_have_text("This model can be trained. It needs about 14 GB on each graphics card.")
            await expect(start).to_be_disabled()                                   # no data yet
            # 2: the data file is found by looking; no path is typed
            assert await panel.locator(".tr-step input[type=text]").count() == 0
            await panel.locator("#tr-data").click()
            box = panel.locator("#tr-browser")
            await expect(box).to_be_visible()
            await expect(box.locator(".tr-path")).to_have_text(str(home / "sets"))          # where a file was last picked from
            await box.locator("#tr-up").click()                                                # up a folder, and back down
            await expect(box.locator(".tr-path")).to_have_text(str(home))
            await box.locator(".tr-entry-folder", has_text="sets").click()
            await expect(box.locator(".tr-path")).to_have_text(str(home / "sets"))
            assert await box.locator(".tr-chip").first.inner_text() == "Home"
            await box.locator(".tr-entry-folder", has_text="mine").click()
            await expect(box.locator(".tr-path")).to_have_text(str(sets))
            assert await box.locator(".tr-entry-file span:first-child").all_inner_texts() == ["broken.jsonl", "empty.jsonl", "held-out.jsonl", "lessons.jsonl"]
            await box.locator(".tr-entry-file", has_text="broken.jsonl").click()
            await expect(panel.locator("#tr-data-name")).to_have_text("broken.jsonl: This does not look like training data: each line has to be one example.")
            await expect(start).to_be_disabled()
            await panel.locator("#tr-data").click()
            await box.locator(".tr-entry-file", has_text="lessons.jsonl").click()
            await expect(panel.locator("#tr-data-name")).to_have_text("lessons.jsonl · 40 examples")
            await expect(box).to_be_hidden()
            await panel.locator("#tr-eval").click()
            await box.locator(".tr-entry-file", has_text="held-out.jsonl").click()
            await expect(panel.locator("#tr-eval-name")).to_have_text("held-out.jsonl · 5 examples")
            # 3: how much, then the one button
            await panel.locator("#tr-steps").fill("6")
            await expect(start).to_be_enabled()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            if shots:
                Path(shots).mkdir(parents=True, exist_ok=True)
                await page.screenshot(path=str(Path(shots) / "train-setup.png"))
            await start.click()
            run = panel.locator("#tr-run")
            await expect(run).to_be_visible()
            await expect(panel.locator(".tr-setup")).to_be_hidden()
            await expect(run.locator(".tr-run-title")).to_have_text("Inkling-2-Mini · lessons.jsonl")
            await expect(run.locator("#tr-run-line")).to_have_text("Step 1 of 6 · loss 2 · 2,300 tokens a second · about 5 min left", timeout=15000)
            await expect(run.locator("#tr-stop")).to_be_visible()
            active = train_runs.active()
            assert active["settings"] == {"max_steps": 6, "max_examples": None} and active["eval"] == str(sets / "held-out.jsonl")
            if shots:
                await page.screenshot(path=str(Path(shots) / "train-running.png"))
            (sets / "plan.txt").unlink()                                            # the stand-in goes on by itself now
            await expect(run.locator("#tr-result")).to_be_visible(timeout=15000)
            await expect(run.locator("#tr-stop")).to_be_hidden()
            finished = train_runs.load(active["id"])
            assert finished["status"] == "finished"
            await expect(run.locator("#tr-run-line")).to_contain_text("Finished in ")
            await expect(run.locator("#tr-result")).to_have_text(
                f"New model: {Path(finished['out']).name}. It is in your model list now; load it like any other.")
            if shots:
                await page.screenshot(path=str(Path(shots) / "train-finished.png"))
            # another run can be set up; the finished one is listed
            await run.locator("#tr-again").click()
            await expect(panel.locator(".tr-setup")).to_be_visible()
            await expect(panel.locator(".tr-past-row")).to_have_count(1)
            await expect(panel.locator(".tr-past-row .tr-past-how")).to_contain_text(f"made {Path(finished['out']).name}")
            # Evaluations is still where it was
            await page.locator("#nd-tab-evaluations").click()
            await expect(page.locator("#nd-evaluations")).to_be_visible()
            await expect(panel).to_be_hidden()
            assert errors == []
            await browser.close()
    finally:
        await server.stop()
