"""DREAM-776 (the owner, 2026-11-27: [feedback]): Dream's ARTEX page starts and stops the
ARTEX box from its folder, points it at the model Dream has loaded (never loading one), and shows ARTEX's page.
Docker and the engine are stand-ins: nothing is started."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from dream import artex, config
from dream.local import machx

COMPOSE = 'services:\n  artex:\n    ports:\n      - "${ARTEX_BIND_ADDR:-127.0.0.1}:18787:8787"\n'


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    folder = tmp_path / "ARTEX-standalone"
    folder.mkdir()
    (folder / "docker-compose.yml").write_text(COMPOSE)
    (folder / ".env").write_text("# kept\nPOSTGRES_PASSWORD=secret\nARTEX_LLM_BASE_URL=http://host.docker.internal:11435/v1\n"
                                 "OPENAI_API_KEY=x\n")
    state = {"calls": [], "forwarder": "true", "artex": "exited", "model": "Inkling-2-Mini", "fresh": True}

    def docker(*args, folder=None, timeout=60):
        state["calls"].append(args)
        if args[:2] == ("inspect", "-f"):
            missing = state["forwarder"] is None
            return subprocess.CompletedProcess(args, 1 if missing else 0, "" if missing else state["forwarder"] + "\n", "")
        if args[:2] == ("compose", "ps"):
            return subprocess.CompletedProcess(args, 0, '{"Service":"artex","State":"%s"}\n{"Service":"postgres","State":"running"}\n'
                                               % state["artex"], "")
        if args[:2] == ("compose", "logs"):
            return subprocess.CompletedProcess(args, 0, "[auth] no admin password is set. Setup token for the /setup page: 0ld0" + "a" * 28 + "\n"
                                               "[auth] no admin password is set. Setup token for the /setup page: " + "b" * 32 + "\n", "")
        if args[:2] == ("compose", "up"):
            state["artex"] = "running"
        if args[:2] == ("compose", "stop"):
            state["artex"] = "exited"
        if args[0] == "start":
            state["forwarder"] = "true"
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(artex, "_docker", docker)
    monkeypatch.setattr(artex, "_page_up", lambda port: state["artex"] == "running")
    monkeypatch.setattr(artex, "_needs_setup", lambda port: state["fresh"])
    monkeypatch.setattr(machx, "served_model_id", lambda: state["model"])
    state["folder"] = folder
    return state


def test_the_folder_is_kept_in_private_data_with_its_port(box):
    with pytest.raises(ValueError, match="no docker-compose.yml"):
        artex.save_folder(str(box["folder"].parent))
    shown = artex.save_folder(str(box["folder"]))
    assert artex.settings() == {"folder": str(box["folder"]), "port": 18787}
    assert shown["url"] == "http://127.0.0.1:18787/" and shown["running"] is False and shown["model"] == "Inkling-2-Mini"


def test_start_points_artex_at_dreams_model_and_stop_keeps_the_box(box):
    artex.save_folder(str(box["folder"]))
    box["forwarder"] = "false"
    shown = artex.start()
    assert ("start", artex.FORWARDER) in box["calls"] and ("compose", "up", "-d") in box["calls"]
    env = (box["folder"] / ".env").read_text()
    assert env.splitlines() == ["# kept", "POSTGRES_PASSWORD=secret", "ARTEX_LLM_BASE_URL=http://host.docker.internal/v1",
                                "OPENAI_API_KEY=x", "ARTEX_LLM_PROVIDER=openai", "ARTEX_LLM_MODEL=Inkling-2-Mini"]
    assert (box["folder"] / ".env.before-dream").read_text().startswith("# kept\nPOSTGRES_PASSWORD=secret\nARTEX_LLM_BASE_URL=http://host.docker.internal:11435")
    assert shown["running"] and shown["page"] and shown["uses"] == "Inkling-2-Mini" and shown["linked"]
    assert shown["setup_token"] == "b" * 32                          # the last one ARTEX printed: a new one each start
    box["fresh"] = False
    assert artex.status()["setup_token"] is None
    shown = artex.stop()
    assert ("compose", "stop") in box["calls"] and not shown["running"]
    assert not any(c[:2] == ("compose", "down") for c in box["calls"])


@pytest.mark.parametrize("change, said", [("model", "Load a model in Dream first"), ("forwarder", "machx-forward container) is missing")])
def test_start_refuses_without_a_loaded_model_or_the_link_to_it(box, change, said):
    artex.save_folder(str(box["folder"]))
    box[change] = None
    with pytest.raises(ValueError, match=said.replace("(", r"\(").replace(")", r"\)")):
        artex.start()
    assert not any(c[:2] == ("compose", "up") for c in box["calls"])


@pytest.mark.asyncio
async def test_the_page_asks_for_the_folder_once_then_starts_and_shows_artex(box):
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    server = StudioServer(EventBus(), session=dict(provider="machx", model="Inkling-2-Mini", session_id="artex-tab"))
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport={"width": 1400, "height": 900})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await page.locator("#dream-nav-artex").click()
            await expect(page.locator("#dream-artex-page")).to_be_visible()
            await expect(page.locator("#ax-state")).to_have_text("Choose the folder of your ARTEX copy.")
            await page.locator("#ax-folder").fill(str(box["folder"]))
            await page.locator("#ax-setup button").click()
            await expect(page.locator("#ax-state")).to_have_text("Stopped · Start uses Inkling-2-Mini, the model Dream has loaded")
            await expect(page.locator("#ax-setup")).to_be_hidden()
            await page.locator("#ax-go").click()
            await expect(page.locator("#ax-state")).to_have_text("Running · using Inkling-2-Mini")
            await expect(page.locator("#ax-token")).to_have_text("b" * 32)
            box["fresh"] = False
            await expect(page.locator("#ax-go")).to_have_text("Stop")
            await expect(page.locator("#ax-page")).to_have_attribute("src", "http://127.0.0.1:18787/")
            assert "allow-top-navigation" not in await page.locator("#ax-page").get_attribute("sandbox")
            frame, whole = await page.locator("#ax-page").bounding_box(), await page.locator("#dream-artex-page").bounding_box()
            assert frame["width"] > whole["width"] - 80 and frame["y"] + frame["height"] > whole["y"] + whole["height"] - 60, (frame, whole)
            box["model"] = "Qwen3.8-27B"                                   # Dream loads another model meanwhile
            await page.locator("#dream-nav-home").click()
            await expect(page.locator("#dream-artex-page")).to_be_hidden()
            await page.locator("#dream-nav-artex").click()
            await expect(page.locator("#ax-state")).to_have_text(
                "Running · using Inkling-2-Mini · Dream now has Qwen3.8-27B loaded: Stop and Start to use it")
            await page.locator("#ax-go").click()
            await expect(page.locator("#ax-state")).to_have_text("Stopped · Start uses Qwen3.8-27B, the model Dream has loaded")
            await expect(page.locator("#ax-page")).to_be_hidden()
            await expect(page.locator("#ax-first")).to_be_hidden()
            (box["folder"] / ".env").write_text("ARTEX_LLM_BASE_URL=http://127.0.0.1:11435/v1\n")   # started outside Dream, set elsewhere
            box["artex"] = "running"
            await page.locator("#dream-nav-home").click()
            await page.locator("#dream-nav-artex").click()
            await expect(page.locator("#ax-state")).to_have_text(
                "Running, but not on the model Dream has loaded: press Stop, then Start, to connect it")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert errors == []
            await browser.close()
    finally:
        await server.stop()
