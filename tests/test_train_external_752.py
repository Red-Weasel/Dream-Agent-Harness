"""DREAM-752 (the owner, 2026-11-23: [feedback]): the Train tab follows a training run
started outside Dream as a user service. The service and its numbers are stand-ins; no model, no graphics card."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from dream import config, train_runs
from test_train_runs_747 import SIZE, home, settings  # noqa: F401  (home is a fixture)

BASELINE = {"step": 0, "learning_rate": 0.0, "elapsed_seconds": 378.1, "eval_loss": 1.2737786, "eval_success_rate": 0.6970712}
STEP = {"step": 3, "loss": 1.5, "learning_rate": 0.0001, "elapsed_seconds": 400.0, "tokens_per_second": 320.0, "eta_seconds": 3600.0}


@pytest.fixture
def service(home, monkeypatch):
    unit = {"state": "active", "stops": []}
    monkeypatch.setattr(train_runs, "_unit_state", lambda name: unit["state"])
    monkeypatch.setattr(train_runs, "_unit_pid", lambda name: 4242)
    monkeypatch.setattr(train_runs, "_stop_unit", lambda name: unit["stops"].append(name))
    unit["metrics"] = home / "live.metrics.jsonl"
    unit["metrics"].write_text(json.dumps(BASELINE) + "\n")
    unit["out"] = home / "models" / "Inkling-Dream"
    unit["err"] = home / "live.err"
    return unit


def attached(home, unit):
    return train_runs.attach("mini.service", str(unit["metrics"]), str(home / "models" / "Inkling-2-Mini"),
                             "/this/data/file/is/never/opened.jsonl", str(unit["out"]), "/nor/this.jsonl", 30, str(unit["err"]))


def test_attaching_follows_the_live_file_and_starts_nothing(home, service):
    run = attached(home, service)
    assert train_runs.active()["id"] == run["id"] and train_runs.status()["active"]["external"] is True
    first = train_runs.live(run["id"], 0)
    assert first["points"] == [BASELINE] and first["run"]["status"] == "running"
    with service["metrics"].open("a") as live:
        live.write(json.dumps(STEP) + "\n")
    more = train_runs.live(run["id"], first["after"])
    assert more["points"] == [STEP] and more["run"]["last"] == STEP
    with pytest.raises(ValueError, match="already going"):
        train_runs.start(settings(home))
    with pytest.raises(ValueError, match="already going"):
        attached(home, service)
    assert service["stops"] == [] and not service["out"].exists()


@pytest.mark.parametrize("state, made, asked, status, message", [
    ("inactive", True, False, "finished", ""),
    ("inactive", False, False, "failed", "The training ended without writing a new model."),
    ("failed", False, False, "failed", "The training did not finish: out of memory on card 1"),
    ("inactive", True, True, "stopped", "Stopped. What it had learned so far is in the new model's folder."),
    ("failed", False, True, "stopped", "Stopped. No new model was made."),
])
def test_how_it_ended_comes_from_the_service_and_is_written_once(home, service, state, made, asked, status, message):
    run = attached(home, service)
    service["err"].write_text("loading\nout of memory on card 1\n")
    if asked:
        train_runs.stop(run["id"])
        assert service["stops"] == ["mini.service"] and train_runs.load(run["id"])["message"] == "Stopping at the next step…"
    if made:
        service["out"].mkdir()
    service["state"] = state
    ended = train_runs.load(run["id"])
    assert (ended["status"], ended["message"], ended["last"]) == (status, message, BASELINE)
    service["state"] = "active"                                       # the unit's name used again later changes nothing
    assert train_runs.load(run["id"])["status"] == status and train_runs.active() is None


def test_a_passing_read_failure_or_an_older_dream_does_not_end_a_run(home, service):
    run = attached(home, service)
    service["state"] = None
    assert train_runs.load(run["id"])["status"] == "running"
    service["state"] = "active"
    written = train_runs.runs_root() / run["id"] / "run.json"
    older = json.loads(written.read_text())
    older.update(status="failed", message="The training stopped without finishing: the computer restarted or it was ended from outside.")
    written.write_text(json.dumps(older))
    now = train_runs.load(run["id"])
    assert (now["status"], now["message"]) == ("running", "")


def test_only_a_running_service_with_a_real_file_can_be_attached(home, service):
    for unit, said in (("rm -rf x", "ending in .service"), ("mini", "ending in .service")):
        with pytest.raises(ValueError, match=said):
            train_runs.attach(unit, str(service["metrics"]), "m", "d", "o")
    with pytest.raises(ValueError, match="metrics file is not there"):
        train_runs.attach("mini.service", str(home / "absent"), "m", "d", "o")
    service["state"] = "inactive"
    with pytest.raises(ValueError, match="mini.service is not running."):
        train_runs.attach("mini.service", str(service["metrics"]), "m", "d", "o")
    assert train_runs.runs() == []


async def test_the_tab_shows_it_live_and_stop_asks_first(home, service):
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    run_row = attached(home, service)
    Path(config.DATA_DIR).mkdir(parents=True, exist_ok=True)
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture", session_id="train-external"))
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport=SIZE)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await page.locator("#dream-nav-nested").click()
            await page.locator("#nd-tab-train").click()
            run = page.locator("#tr-run")
            await expect(run).to_be_visible()
            await expect(run.locator(".tr-run-title")).to_have_text("Inkling-2-Mini · opened.jsonl")
            await expect(run.locator("#tr-run-line")).to_have_text("Step 0 of 30 · held-out accuracy 69.7%, loss 1.274")
            with service["metrics"].open("a") as live:                     # a new line arrives while he watches
                live.write(json.dumps(STEP) + "\n")
            await expect(run.locator("#tr-run-line")).to_have_text(
                "Step 3 of 30 · loss 1.5 · 320 tokens a second · about 1 h 0 min left · held-out accuracy 69.7%, loss 1.274", timeout=8000)
            box = page.locator("#tr-confirm")
            await run.locator("#tr-stop").click()
            await expect(box.locator(".tr-confirm-text")).to_have_text("Stop this training?")
            await expect(box).to_contain_text("The engine stops at its next step and writes what it has learned.")
            await box.locator("#tr-confirm-no").click()
            await expect(box).to_be_hidden()
            assert service["stops"] == []
            await run.locator("#tr-stop").click()
            await box.locator("#tr-confirm-yes").click()
            await expect(run.locator("#tr-run-line")).to_contain_text("Stopping at the next step…", timeout=8000)
            assert service["stops"] == ["mini.service"]
            service["out"].mkdir()
            service["state"] = "inactive"
            await expect(run.locator("#tr-result")).to_have_text("Stopped. What it had learned so far is in the new model's folder.", timeout=8000)
            assert train_runs.load(run_row["id"])["status"] == "stopped" and errors == []
            await browser.close()
    finally:
        await server.stop()
