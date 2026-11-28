"""DREAM-753 (the owner, 2026-11-23: [feedback]): between a run's steps, minutes apart, the view still moves. Stand-in service and cards; no graphics card."""
from __future__ import annotations

import json
import os
import time

import pytest
from playwright.async_api import async_playwright, expect

from dream import train_runs
from test_train_external_752 import BASELINE, attached, service  # noqa: F401  (service is a fixture)
from test_train_runs_747 import SIZE, home  # noqa: F401  (home is a fixture)

STEPS = [{"step": n, "loss": loss, "learning_rate": 0.0001, "elapsed_seconds": 400.0 + 300 * n, "tokens_per_second": 300.0 + n,
          "eta_seconds": 300.0 * (30 - n)} for n, loss in ((1, 1.6), (2, 1.2), (3, 0.8))]
BUSY = [{"name": "Arc Pro B70", "util": 99.4, "used_gb": 31.7, "total_gb": 31.9, "temp_c": 74.0, "power_w": 199.0},
        {"name": "Arc Pro B70", "util": 98.6, "used_gb": 31.6, "total_gb": 31.9, "temp_c": 73.0, "power_w": 196.0}]


def wrote(unit, *rows):
    with unit["metrics"].open("a") as live:
        for row in rows:
            live.write(json.dumps(row) + "\n")


def test_a_reading_says_how_long_since_the_last_step_and_how_the_cards_are(home, service, monkeypatch):
    monkeypatch.setattr(train_runs, "_cards", lambda: BUSY)
    run = attached(home, service)
    wrote(service, *STEPS)
    moment = time.time() - 120
    os.utime(service["metrics"], (moment, moment))
    seen = train_runs.live(run["id"], 0)
    assert 119 <= seen["quiet_seconds"] <= 125 and seen["cards"] == BUSY
    service["state"] = "inactive"
    service["out"].mkdir()
    assert train_runs.live(run["id"], 0)["cards"] == []                  # a run that ended shows no cards


def test_the_cards_are_read_at_most_once_in_three_seconds_and_a_failed_read_is_no_cards(monkeypatch):
    calls = []

    class Sampler:
        def sample_once(self):
            calls.append(1)
            raise OSError("no sensors")

    monkeypatch.setattr(train_runs, "_cards_sampler", Sampler())
    monkeypatch.setattr(train_runs, "_cards_read", (0.0, []))
    assert train_runs._cards() == [] and train_runs._cards() == [] and len(calls) == 1


async def test_the_view_moves_between_steps(home, service, monkeypatch):
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    monkeypatch.setattr(train_runs, "_cards", lambda: BUSY)
    attached(home, service)
    wrote(service, *STEPS)
    moment = time.time() - 60
    os.utime(service["metrics"], (moment, moment))
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture", session_id="train-dashboard"))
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
            panel = page.locator("#nd-train")
            activity = panel.locator("#tr-activity")
            await expect(activity.locator(".tr-activity-what")).to_have_text("Working on step 4 of 30", timeout=8000)
            await expect(activity.locator(".tr-activity-when")).to_have_text("Next update in about 4 min")
            tile = lambda key: panel.locator(f'.tr-tile[data-tile={key}]')
            await expect(tile("step").locator(".tr-tile-value")).to_have_text("3 / 30")
            await expect(tile("step").locator(".tr-tile-sub")).to_have_text("10% done")
            await expect(tile("loss").locator(".tr-tile-value")).to_have_text("0.8")
            await expect(tile("loss").locator(".tr-tile-sub")).to_have_text("started at 1.6 · down 50%")
            await expect(tile("heldout").locator(".tr-tile-value")).to_have_text("69.7%")
            await expect(tile("heldout").locator(".tr-tile-sub")).to_have_text("tokens right, before training")
            await expect(tile("speed").locator(".tr-tile-value")).to_have_text("303")
            await expect(tile("pace").locator(".tr-tile-value")).to_have_text("5 min")
            # the clocks tick with nothing new from the run
            running, left = await tile("running").locator(".tr-tile-value").inner_text(), await tile("left").locator(".tr-tile-value").inner_text()
            await expect(tile("running").locator(".tr-tile-value")).not_to_have_text(running, timeout=3000)
            await expect(tile("left").locator(".tr-tile-value")).not_to_have_text(left, timeout=3000)
            gpus = panel.locator("#tr-gpus .tr-gpu")
            await expect(gpus).to_have_count(2)
            await expect(gpus.first).to_contain_text("Graphics card 1")
            await expect(gpus.first).to_contain_text("99%")
            await expect(gpus.first).to_contain_text("31.7 of 32 GB")
            await expect(gpus.first).to_contain_text("74 °C · 199 W")
            await expect(panel.locator(".tr-chart[data-chart=loss] .tr-dot")).to_have_count(3)
            await expect(panel.locator(".tr-chart[data-chart=loss] .tr-axis")).to_contain_text("Step 3")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            # a step that never comes, with idle cards, is said plainly
            monkeypatch.setattr(train_runs, "_cards", lambda: [{**card, "util": 1.0} for card in BUSY])
            moment = time.time() - 1500
            os.utime(service["metrics"], (moment, moment))
            await expect(activity).to_have_attribute("data-state", "quiet", timeout=8000)
            await expect(activity.locator(".tr-activity-when")).to_contain_text("and the graphics cards are quiet")
            assert errors == []
            await browser.close()
    finally:
        await server.stop()
