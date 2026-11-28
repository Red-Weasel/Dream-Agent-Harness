"""DREAM-757 (the owner, 2026-11-24: [feedback]): while the Train tab shows a run, Lucid Dream's left column tells it as it goes.
Stand-in service, numbers, output and attempts; no model, no graphics card."""
from __future__ import annotations

import json
import os
import re
import time

from playwright.async_api import async_playwright, expect

from dream import train_runs
from test_train_dashboard_753 import BUSY, STEPS, wrote
from test_train_external_752 import attached, service  # noqa: F401  (service is a fixture)
from test_train_runs_747 import SIZE, home  # noqa: F401  (home is a fixture)

ATTEMPTS = [
    {"type": "phase", "step": 4, "phase": "writing attempts", "t": 1_800_000_000.0},
    {"type": "attempt", "step": 4, "phase": "train", "task_id": "py_rle_04", "family": "py_rle", "attempt": 1, "of": 8,
     "reward": 1.0, "reason": "passed", "finish_reason": "stop", "tokens": 1152, "content": "def rle(s):\n    return s",
     "reasoning": "Run-length encoding: count each run.", "advantage": 0.94, "extra": {"not": "kept"}},
    {"type": "attempt", "step": 4, "phase": "train", "task_id": "py_rle_04", "family": "py_rle", "attempt": 2, "of": 8,
     "reward": 0.0, "reason": "check failed (exit 1)", "finish_reason": "stop", "tokens": 980, "content": "print(1)",
     "reasoning": "", "advantage": None},
    {"type": "step", "step": 4, "mean_reward": 0.53, "groups_used": 3, "groups": 4, "cut_off": 0, "heldout_pass": 0.62, "heldout_step": 3, "seconds": 640},
]


def test_output_is_read_from_where_the_page_left_off_as_a_person_saw_it(home, service):
    run = attached(home, service)
    service["err"].write_bytes(b"loading\n\x1b[32mstep 1\x1b[0m\n  10%|#   \r  50%|#####\r\npartial line, no end yet")
    first = train_runs.live(run["id"], 0, 0, 0, 0)
    assert first["output"]["lines"] == ["loading", "step 1", "  50%|#####"]
    assert first["attempts"] == {"rows": [], "after": 0}
    with service["err"].open("ab") as more:
        more.write(b" - now ended\n")
    again = train_runs.live(run["id"], first["after"], first["output"]["out_after"], first["output"]["err_after"], 0)
    assert again["output"]["lines"] == ["partial line, no end yet - now ended"]
    assert "output" not in train_runs.live(run["id"], 0) and "attempts" not in train_runs.live(run["id"], 0)


def test_attempts_are_read_beside_the_metrics_with_only_their_known_fields(home, service):
    run = attached(home, service)
    path = service["metrics"].parent / "attempts.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in ATTEMPTS) + "not json\n" + json.dumps({"type": "other"}) + "\n")
    seen = train_runs.live(run["id"], 0, None, None, 0)["attempts"]
    assert [row["type"] for row in seen["rows"]] == ["phase", "attempt", "attempt", "step"]
    assert "extra" not in seen["rows"][1] and seen["rows"][2]["advantage"] is None and seen["after"] == path.stat().st_size
    assert train_runs.live(run["id"], 0, None, None, seen["after"])["attempts"]["rows"] == []


def test_a_run_dream_started_has_its_output_and_attempts_in_its_own_folder(home):
    folder = train_runs.runs_root() / "20261124-100000-abcdef"
    folder.mkdir(parents=True)
    (folder / "run.json").write_text(json.dumps({"id": folder.name, "created": "2026-11-24T10:00:00-0600", "status": "finished",
                                                 "model": {"name": "M"}, "data": "/d.jsonl", "out": "/o", "settings": {}, "last": {}}))
    (folder / "trainer.log").write_text("training M on card(s) 0,1\n")
    (folder / "trainer.err").write_text("warning: slow\n")
    (folder / "attempts.jsonl").write_text(json.dumps(ATTEMPTS[3]) + "\n")
    seen = train_runs.live(folder.name, 0, 0, 0, 0)
    assert seen["output"]["lines"] == ["training M on card(s) 0,1", "warning: slow"]
    assert seen["attempts"]["rows"] == [ATTEMPTS[3]]


async def test_the_left_column_tells_the_run_as_it_goes(home, service, monkeypatch):
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    monkeypatch.setattr(train_runs, "_cards", lambda: BUSY)
    attached(home, service)
    wrote(service, *STEPS)
    service["err"].write_text("training Inkling 2 Mini on card(s) 0,1\nstep 3 done\n")
    moment = time.time() - 60
    os.utime(service["metrics"], (moment, moment))
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture", session_id="train-feed"))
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
            feed = page.locator(".nd-orch #tr-feed")
            entries = feed.locator(".tr-entry")
            await expect(feed).to_be_visible(timeout=8000)
            await expect(page.locator("#nd-goal-wrap")).to_be_hidden()
            await expect(page.locator("#nd-orch-scroll")).to_be_hidden()
            await expect(page.locator("#nd-needs-sec")).to_be_visible()              # what waits on him stays in view
            await expect(entries.locator("b")).to_have_text(["Following a run started outside Dream", "Held-out check before training",
                                                             "Step 1 of 30", "Step 2 of 30", "Step 3 of 30"])
            await expect(entries.nth(0).locator(".tr-entry-text")).to_have_text("Inkling-2-Mini on opened.jsonl · 30 steps")
            await expect(entries.nth(1).locator(".tr-entry-text")).to_have_text("69.7% of tokens right · loss 1.274")
            await expect(entries.nth(3).locator(".tr-entry-text")).to_have_text("loss 1.2, down from 1.6 · 302 tokens a second · took 5 min")
            await expect(feed.locator("#tr-feed-now")).to_contain_text("Working on step 4 of 30")
            await expect(feed.locator("#tr-out .tr-out-text")).to_have_text("training Inkling 2 Mini on card(s) 0,1\nstep 3 done")
            # it moves as the run writes
            with service["err"].open("a") as more:
                more.write("step 4 done\n")
            wrote(service, {"step": 4, "loss": 0.7, "learning_rate": 0.0001, "elapsed_seconds": 1600.0, "tokens_per_second": 305.0, "eta_seconds": 7800.0})
            await expect(entries.last.locator("b")).to_have_text("Step 4 of 30", timeout=6000)
            # DREAM-759: a reinforcement step's line says how many tasks taught something and how many were cut off
            wrote(service, {"step": 5, "reward": 0.062, "groups_used": 1, "groups": 4, "cut_off": 2, "elapsed_seconds": 1900.0})
            await expect(entries.last.locator(".tr-entry-text")).to_have_text(
                "mean reward 0.06 · 1 of 4 tasks taught something · 2 cut off at the token limit · took 5 min", timeout=6000)
            await expect(entries.nth(-2).locator("b")).to_have_text("Step 4 of 30")
            await expect(entries.nth(-2).locator(".tr-entry-text")).to_have_text("loss 0.7, down from 0.8 · 305 tokens a second · took 5 min")
            await expect(feed.locator("#tr-out .tr-out-text")).to_contain_text("step 4 done")
            # a reinforcement run's attempts: each a line that opens to the reply and the thinking
            (service["metrics"].parent / "attempts.jsonl").write_text("".join(json.dumps(row) + "\n" for row in ATTEMPTS))
            attempts = feed.locator(".tr-attempt")
            await expect(attempts).to_have_count(2, timeout=6000)
            await expect(attempts.first.locator("summary")).to_have_text("Attempt 1 of 8py_rle_04passed · reward 11,152 tokens")
            await expect(attempts.nth(1)).to_have_attribute("data-result", "fail")
            await expect(attempts.nth(1).locator(".tr-attempt-meta")).to_have_text("980 tokens · taught nothing: every attempt at this task scored the same")
            await attempts.first.locator("summary").click()
            await expect(attempts.first.locator(".tr-attempt-text")).to_have_text(["Run-length encoding: count each run.", "def rle(s):\n    return s"])
            await expect(entries.last.locator("b")).to_have_text("Step 4 of 30 done")
            await expect(entries.last.locator(".tr-entry-text")).to_have_text("mean reward 0.53 · 3 of 4 tasks taught something · held-out at step 3: 62% · took 11 min")
            await expect(feed.locator(".tr-entry[data-kind=phase] b")).to_have_text("Step 4 of 30 · writing attempts")
            # the orchestrator's column is back on the other tabs, and the run on Train again
            await page.locator("#nd-tab-agents").click()
            await expect(feed).to_be_hidden()
            await expect(page.locator("#nd-goal-wrap")).to_be_visible()
            await page.locator("#nd-tab-train").click()
            await expect(feed).to_be_visible()
            # the end is said in the column too
            service["state"] = "inactive"
            service["out"].mkdir()
            await expect(entries.last.locator("b")).to_have_text(re.compile(r"^Finished in "), timeout=8000)
            await expect(entries.last.locator(".tr-entry-text")).to_have_text("New model: Inkling-Dream. It is in your model list now.")
            await expect(feed.locator("#tr-feed-now")).to_be_hidden()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert errors == []
            await browser.close()
    finally:
        await server.stop()


async def test_before_the_first_step_the_line_says_what_the_trainer_is_doing(home, service, monkeypatch):
    """DREAM-760 (the owner, 2026-11-24: [feedback]): a reinforcement run's
    held-out check before training is named, not called loading."""
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    monkeypatch.setattr(train_runs, "_cards", lambda: BUSY)
    attached(home, service)
    service["metrics"].write_text("")                              # nothing measured yet
    (service["metrics"].parent / "attempts.jsonl").write_text(json.dumps(
        {"type": "phase", "step": 0, "phase": "writing attempts", "t": time.time() - 400}) + "\n")
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture", session_id="train-phase"))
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
            feed = page.locator(".nd-orch #tr-feed")
            await expect(feed.locator(".tr-entry[data-kind=phase] b")).to_have_text("Before training · writing attempts", timeout=8000)
            await expect(feed.locator("#tr-feed-now .tr-feed-now-what")).to_have_text("Before training: writing attempts")
            await expect(page.locator("#nd-train #tr-activity .tr-activity-what")).to_have_text("Before training: writing attempts")
            assert "Loading the model" not in await page.locator("#nd-train").inner_text()
            assert errors == []
            await browser.close()
    finally:
        await server.stop()


async def test_the_last_held_out_check_is_said_until_its_attempts_are_in(home, service, monkeypatch):
    """DREAM-761 (the owner, 2026-11-24: [feedback])."""
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    monkeypatch.setattr(train_runs, "_cards", lambda: BUSY)
    attached(home, service)
    service["metrics"].write_text("".join(json.dumps({"step": n, "reward": 0.7, "elapsed_seconds": 300.0 * n, "groups_used": 2, "groups": 4,
                                                      "cut_off": 0}) + "\n" for n in (29, 30)))
    attempts = service["metrics"].parent / "attempts.jsonl"
    attempts.write_text(json.dumps({"type": "phase", "step": 30, "phase": "held-out check", "t": time.time() - 30}) + "\n")
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture", session_id="train-final"))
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
            what = page.locator("#nd-train #tr-activity .tr-activity-what")
            await expect(what).to_have_text("Step 30 of 30: held-out check", timeout=8000)
            await expect(page.locator(".nd-orch #tr-feed-now .tr-feed-now-what")).to_have_text("Step 30 of 30: held-out check")
            await expect(page.locator('#nd-train .tr-tile[data-tile=pace] .tr-tile-value')).to_have_text("5 min")
            await expect(page.locator("#nd-train #tr-activity .tr-activity-when")).not_to_have_text("The first timing arrives after a step")
            with attempts.open("a") as more:
                more.write(json.dumps({"type": "attempt", "step": 30, "phase": "heldout", "task_id": "py_rle_04", "attempt": 1, "of": 1,
                                       "reward": 1.0, "reason": "passed", "tokens": 300, "content": "x", "advantage": None}) + "\n")
            await expect(what).to_have_text("Saving the new model", timeout=6000)
            assert errors == []
            await browser.close()
    finally:
        await server.stop()


async def test_held_out_accuracy_is_beside_reward_and_speed_is_below(home, service, monkeypatch):
    """DREAM-762 (the owner, 2026-11-24: the bottom-right graph should be held-out accuracy, [feedback])."""
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    monkeypatch.setattr(train_runs, "_cards", lambda: BUSY)
    attached(home, service)
    service["metrics"].write_text(json.dumps({"step": 0, "eval_success_rate": 0.75, "elapsed_seconds": 60.0, "tokens_per_second": 250.0}) + "\n"
                                  + "".join(json.dumps({"step": n, "reward": 0.5 + n / 10, "elapsed_seconds": 300.0 * n, "tokens_per_second": 240.0 + n})
                                            + "\n" for n in (1, 2, 3)))
    def held(step, rewards):
        # DREAM-764: the reward decides; the reason's wording depends on the reward type
        return "".join(json.dumps({"type": "attempt", "step": step, "phase": "heldout", "task_id": f"t{n}", "attempt": 1, "of": 1,
                                   "reward": reward, "reason": reason, "tokens": 100, "content": "x", "advantage": None}) + "\n"
                       for n, (reward, reason) in enumerate(rewards))
    (service["metrics"].parent / "attempts.jsonl").write_text(
        held(0, [(1.0, "passed"), (1.0, "exact"), (1.0, "matched"), (0.0, "no match")])
        + held(2, [(1.0, "passed"), (0.0, "check failed (exit 1)"), (0.0, "no match"), (0.0, "timeout")])
        + held(3, [(1.0, "exact"), (0.5, "command"), (0.0, "no match"), (0.0, "no match")]))
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture", session_id="train-held"))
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
            charts = page.locator("#nd-train .tr-charts .tr-chart")
            await expect(charts).to_have_count(3, timeout=8000)
            assert await charts.evaluate_all("cs => cs.map(c => c.dataset.chart)") == ["reward", "eval_success_rate", "tokens_per_second"]
            await expect(charts.nth(1).locator(".tr-chart-now")).to_have_text("37.5%")     # mean reward at step 3: (1 + 0.5) / 4
            feed = page.locator(".nd-orch #tr-feed .tr-attempt")
            results = await feed.evaluate_all("rows => rows.map(r => r.dataset.result)")
            assert results[:4] == ["pass", "pass", "pass", "fail"] and results[-3] == "part"
            await expect(page.locator("#nd-train .tr-tile[data-tile=heldout] .tr-tile-sub")).to_have_text("passed · started at 75%")
            box = [await charts.nth(n).bounding_box() for n in range(3)]
            assert abs(box[0]["y"] - box[1]["y"]) < 2 and box[1]["x"] > box[0]["x"]          # held-out beside reward
            assert box[2]["y"] > box[0]["y"] + box[0]["height"] - 1                         # speed below them
            assert box[2]["width"] > box[0]["width"] + box[1]["width"]                      # on its own row
            assert errors == []
            await browser.close()
    finally:
        await server.stop()
