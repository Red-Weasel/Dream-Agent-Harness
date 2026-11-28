"""DREAM-750 (the owner, 2026-11-23: [feedback]).
The Train tab stands on the loaded model, offers only what the engine can train, says what each entry is, and unloads
only on a yes. The engine and its trainer are stand-ins; no model, no graphics card."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from dream import config, train_runs
from test_train_runs_747 import SIZE, home, settings, wait_for  # noqa: F401  (home is a fixture)


@pytest.fixture
def library(home, monkeypatch):
    """Four models: the original, the abliterated one (loaded), one the trainer made by hand, one it cannot train."""
    models = home / "models"
    (models / "Inkling-2-Mini-abliterated").mkdir()
    (models / "Inkling-2-Mini-abliterated" / "ie_ablation.json").write_text("{}")
    (models / "inkling2-step15").mkdir()
    (models / "inkling2-step15" / "EXPORT_INFO.json").write_text(json.dumps({"base": str(models / "Inkling-2-Mini")}))
    rows = [{"name": f"{name} · Safetensors", "path": str(models / name), "folder": str(models / name), "size_gb": 19.5, "volume": "home"}
            for name in ("Inkling-2-Mini", "Inkling-2-Mini-abliterated", "inkling2-step15", "Qwen3.8-27B-Q4")]
    engine = {"loaded": "Inkling-2-Mini-abliterated", "stops": 0, "answer": None}

    def stop():
        engine["stops"] += 1
        if engine["answer"]:
            return engine["answer"]
        engine["loaded"] = None
        return {"stopped": True, "model": "Inkling-2-Mini-abliterated", "message": "Unloaded."}

    monkeypatch.setattr(train_runs, "models", lambda: [dict(row) for row in rows])
    monkeypatch.setattr(train_runs, "_serving", lambda: engine["loaded"])
    monkeypatch.setattr(train_runs, "_serving_path", lambda listed: str(models / engine["loaded"]) if engine["loaded"] else None)
    monkeypatch.setattr(train_runs, "_stop_engine", stop)
    return engine


def test_the_list_says_what_each_model_is_and_offers_only_what_can_be_trained(home, library):
    said = train_runs.status()
    assert said["loaded"] == "Inkling-2-Mini-abliterated" and said["loaded_path"] == str(home / "models" / "Inkling-2-Mini-abliterated")
    picks = train_runs.choices()
    assert picks["others"] == 1
    assert [(row["label"], row["kind"], row["what"]) for row in picks["rows"]] == [
        ("Inkling-2-Mini", "model", "Original"),
        ("Inkling-2-Mini-abliterated", "model", "Abliterated"),
        ("inkling2-step15", "outside", "Trained outside Dream from Inkling-2-Mini")]
    assert library["stops"] == 0


def test_nothing_is_unloaded_unless_the_question_named_the_model_that_is_loaded(library):
    with pytest.raises(ValueError, match="Inkling-2-Mini-abliterated is the model loaded now, so nothing was unloaded"):
        train_runs.unload("Some-Other-Model")
    with pytest.raises(ValueError, match="nothing was unloaded"):
        train_runs.unload(None)
    assert library["stops"] == 0
    library["answer"] = {"stopped": False, "message": "X was not started by Dream, so Dream leaves it running. Use `ie stop` in a terminal to unload it."}
    with pytest.raises(ValueError) as refused:
        train_runs.unload("Inkling-2-Mini-abliterated")
    assert str(refused.value) == "X was not started by Dream, so Dream leaves it running."
    library["answer"] = None
    assert train_runs.unload("Inkling-2-Mini-abliterated") == {"unloaded": True, "model": "Inkling-2-Mini-abliterated"}
    assert train_runs.unload("Inkling-2-Mini-abliterated") == {"unloaded": False, "model": None} and library["stops"] == 2


def test_a_start_that_cannot_go_ahead_leaves_the_loaded_model_alone(home, library):
    loaded = "Inkling-2-Mini-abliterated"
    with pytest.raises(ValueError, match="is loaded in Dream"):
        train_runs.start(settings(home))
    with pytest.raises(ValueError, match="This does not look like training data"):
        train_runs.start(settings(home, data=str(home / "sets" / "mine" / "broken.jsonl")), loaded)
    with pytest.raises(ValueError, match="cannot be trained yet"):
        train_runs.start(settings(home, model=str(home / "models" / "Qwen3.8-27B-Q4")), loaded)
    with pytest.raises(ValueError, match="is loaded in Dream"):
        train_runs.start(settings(home), "Some-Other-Model")
    assert library["stops"] == 0 and library["loaded"] == loaded and train_runs.runs() == []
    run = train_runs.start(settings(home, max_steps=2), loaded)
    assert library["stops"] == 1 and library["loaded"] is None
    assert wait_for(run["id"], "finished", "failed")["status"] == "finished"


async def test_a_loaded_model_is_the_only_model_the_tab_shows(home, library):
    """DREAM-755 (the owner, 2026-11-23: [feedback])."""
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    sets = home / "sets" / "mine"
    Path(config.DATA_DIR).mkdir(parents=True, exist_ok=True)
    (Path(config.DATA_DIR) / "train.json").write_text(json.dumps({"folder": str(sets)}))
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture", session_id="train-loaded"))
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport=SIZE)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def open_tab():
                await page.goto("about:blank")
                await page.goto(url.replace("/#", "/?companion=1#"))
                await page.locator("#dream-nav-nested").click()
                await page.locator("#nd-tab-train").click()
                return page.locator("#nd-train")

            # loaded: that model, and no way to pick another
            panel = await open_tab()
            line = panel.locator("#tr-loaded")
            await expect(line.locator(".tr-loaded-name")).to_have_text("Inkling-2-Mini-abliterated")
            await expect(line.locator(".tr-loaded-mark")).to_have_text("Loaded")
            await expect(panel.locator("#tr-model-said")).to_contain_text("This model can be trained.")
            await expect(panel.locator("#tr-model")).to_be_hidden()
            await expect(panel.locator("#tr-more")).to_be_hidden()
            assert await panel.locator("#tr-change").count() == 0 and "Choose a different model" not in await panel.inner_text()

            # loaded but not trainable: it says so and still offers nothing else
            library["loaded"] = "Qwen3.8-27B-Q4"
            panel = await open_tab()
            await expect(panel.locator("#tr-loaded .tr-loaded-name")).to_have_text("Qwen3.8-27B-Q4")
            await expect(panel.locator("#tr-model-said")).to_have_text("This model cannot be trained yet: there is no trainer for the qwen35 architecture yet")
            await expect(panel.locator("#tr-model")).to_be_hidden()
            await expect(panel.locator("#tr-start")).to_be_disabled()

            # nothing loaded: the list, and picking from it asks nothing
            library["loaded"] = None
            panel = await open_tab()
            line, box, model, start = panel.locator("#tr-loaded"), panel.locator("#tr-confirm"), panel.locator("#tr-model"), panel.locator("#tr-start")
            await expect(line).to_be_hidden()
            await expect(model.locator("option")).to_have_text(["Choose a model…", "Inkling-2-Mini — Original · 19.5 GB", "Inkling-2-Mini-abliterated — Abliterated · 19.5 GB"])
            await expect(panel.locator("#tr-more")).to_contain_text("1 other model on this computer cannot be trained yet.")
            await panel.locator("#tr-more-show").click()
            await expect(model.locator("optgroup option")).to_have_text(["inkling2-step15 — Trained outside Dream from Inkling-2-Mini · 19.5 GB"])
            await model.select_option(label="Inkling-2-Mini — Original · 19.5 GB")
            await expect(panel.locator("#tr-model-said")).to_contain_text("This model can be trained.")
            await expect(box).to_be_hidden()
            await panel.locator("#tr-data").click()
            await panel.locator("#tr-browser .tr-entry-file", has_text="lessons.jsonl").click()
            await expect(panel.locator("#tr-data-name")).to_have_text("lessons.jsonl · 40 examples")
            await panel.locator("#tr-steps").fill("2")
            await expect(start).to_be_enabled()

            # a model loaded meanwhile replaces the pick on screen, and Start does not train what he cannot see
            library["loaded"] = "Inkling-2-Mini-abliterated"
            await start.click()
            await expect(panel.locator(".tr-problem")).to_have_text("Inkling-2-Mini-abliterated is loaded now, so Train shows it. Press Start to train it.")
            await expect(line.locator(".tr-loaded-name")).to_have_text("Inkling-2-Mini-abliterated")
            await expect(model).to_be_hidden()
            await expect(box).to_be_hidden()
            assert library["stops"] == 0 and train_runs.runs() == []

            # DREAM-756: Start on the loaded model asks nothing. If the cards cannot be freed it says why and starts nothing.
            await expect(start).to_be_enabled()
            library["answer"] = {"stopped": False, "message": "X was not started by Dream, so Dream leaves it running. Use `ie stop` in a terminal to unload it."}
            await start.click()
            await expect(panel.locator(".tr-problem")).to_have_text("X was not started by Dream, so Dream leaves it running.")
            await expect(box).to_be_hidden()
            await expect(start).to_have_text("Start training")
            await expect(start).to_be_enabled()
            assert library["stops"] == 1 and train_runs.runs() == []
            library["answer"] = None
            await start.click()
            await expect(panel.locator("#tr-run")).to_be_visible()
            await expect(box).to_be_hidden()
            assert library["stops"] == 2 and library["loaded"] is None
            ran = train_runs.runs()[0]
            assert wait_for(ran["id"], "finished", "failed")["status"] == "finished"
            assert ran["model"] == "Inkling-2-Mini-abliterated · Safetensors" and errors == []
            await browser.close()
    finally:
        await server.stop()
