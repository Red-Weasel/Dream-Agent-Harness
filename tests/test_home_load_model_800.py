"""Load model on the Home page, in an ordinary browser (DREAM-800).

In the desktop window the button goes through the window's bridge. A person in a browser has no window: the page
shows a small panel and asks the session. This drives the real page in a real browser against a session that
answers like `dream.local.page_engine` (tested on its own in test_page_engine_800.py).

What must hold: the button opens the panel with the models found; Load is offered only once one is chosen and
sends that model's id and nothing else; what the load says is shown while it runs and when it ends; a loaded
model offers Unload, which takes two presses, and Use it in Chat; a refusal is shown in the session's own words;
a missing engine is said; and inside the desktop window nothing of this is used."""
import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer

pytestmark = pytest.mark.asyncio

MODELS = [{"id": "/models/alpha.gguf", "label": "Alpha · Q6_K · GGUF · 17.5 GB · disk", "name": "Alpha", "size_gb": 17.5},
          {"id": "/models/beta.gguf", "label": "Beta · Q6_K · GGUF · 42.0 GB · disk", "name": "Beta", "size_gb": 42.0}]


class Session:
    """The session's answers to the page's three requests, scripted."""

    def __init__(self):
        self.state, self.model, self.message, self.calls, self.refuse = "empty", None, "No local model is loaded.", [], ""
        self.other = []         # what else the page asked the session

    def shown(self, with_models=False):
        return {"state": self.state, "model": self.model, "message": self.message,
                "models": MODELS if with_models and self.state == "empty" else [],
                "load": self.state == "empty", "unload": self.state == "loaded"}

    async def control(self, payload):
        action = payload.get("action")
        if not str(action).startswith("local_engine_"):
            self.other.append(action)
            return {}
        self.calls.append(payload)
        if action == "local_engine_load":
            if self.refuse:
                raise ValueError(self.refuse)
            self.state, self.message = "loading", "Checking model settings and available GPU memory…"
            return self.shown()
        if action == "local_engine_unload":
            self.state, self.model, self.message = "empty", None, "No local model is loaded."
            return {**self.shown(True), "message": "Unloaded alpha. Its GPU memory is free."}
        return self.shown(payload.get("models", False))


@pytest.fixture
async def home(monkeypatch):
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    session = Session()
    server = StudioServer(EventBus(), on_control=session.control,
                          session={"provider": "anthropic", "model": "claude-fixture", "session_id": "home-load",
                                   "workspace": "/tmp/some-project"})
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            yield page, url, session, errors
            await browser.close()
    finally:
        await server.stop()


async def opened(page, url):
    await page.goto(url)
    await expect(page.locator("#stat")).to_have_text("Ready")
    await page.locator("#dream-nav-home").click()
    await expect(page.locator("#dream-home-engine")).to_be_hidden()     # nothing of it shows until asked for
    await page.locator("#dream-home-load").click()
    await expect(page.locator("#dream-home-engine")).to_be_visible()
    return page.locator("#dream-home-engine")


async def test_load_model_lists_the_models_loads_the_chosen_one_and_follows_it(home):
    page, url, session, errors = home
    panel = await opened(page, url)
    rows = panel.locator("#dream-home-engine-list button")
    await expect(rows).to_have_text([model["label"] for model in MODELS])
    await expect(panel.locator("#dream-home-engine-state")).to_have_text("No local model is loaded.")
    load = panel.locator("#dream-home-engine-load")
    await expect(load).to_be_disabled()                                  # nothing is chosen yet
    await expect(panel.locator("#dream-home-engine-unload")).to_be_hidden()
    await rows.nth(1).click()
    await expect(rows.nth(1)).to_have_attribute("aria-checked", "true")
    await expect(load).to_be_enabled()
    await load.click()
    await expect(panel.locator("#dream-home-engine-state")).to_have_text("Checking model settings and available GPU memory…")
    assert session.calls[-1] == {"action": "local_engine_load", "id": "/models/beta.gguf"}, "the id and nothing else"
    await expect(rows).to_have_count(0)
    await expect(load).to_be_hidden()
    session.message = "Loading Beta. Large models can take several minutes."       # the load's own words, as they change
    await expect(panel.locator("#dream-home-engine-state")).to_have_text("Loading Beta. Large models can take several minutes.")
    session.state, session.model = "loaded", "beta"
    session.message = "beta is loaded. Open terminals switch to it at their next message."
    await expect(panel.locator("#dream-home-engine-state")).to_have_text(session.message)
    await expect(panel.locator("#dream-home-engine-unload")).to_be_visible()
    await expect(panel.locator("#dream-home-engine-use")).to_be_visible()
    await expect(page.locator("#dream-home-feedback")).to_be_hidden()    # the old "open the desktop app" note is gone
    assert errors == []


async def test_unload_takes_two_presses_and_the_models_come_back(home):
    page, url, session, errors = home
    session.state, session.model, session.message = "loaded", "alpha", "Local model: alpha"
    panel = await opened(page, url)
    unload = panel.locator("#dream-home-engine-unload")
    await expect(panel.locator("#dream-home-engine-state")).to_have_text("Local model: alpha")
    await expect(panel.locator("#dream-home-engine-load")).to_be_hidden()
    await unload.click()
    await expect(unload).to_have_text("Press again to unload")
    assert not [call for call in session.calls if call["action"] == "local_engine_unload"], "one press unloads nothing"
    await unload.click()
    await expect(panel.locator("#dream-home-engine-state")).to_have_text("Unloaded alpha. Its GPU memory is free.")
    await expect(panel.locator("#dream-home-engine-list button")).to_have_count(2)
    await expect(unload).to_be_hidden()
    assert [call for call in session.calls if call["action"] == "local_engine_unload"] == [{"action": "local_engine_unload"}]
    assert errors == []


async def test_a_refusal_is_shown_in_the_sessions_own_words_and_a_failed_load_offers_the_models_again(home):
    page, url, session, errors = home
    session.refuse = "A local model is already loaded. Unload it first."
    panel = await opened(page, url)
    await panel.locator("#dream-home-engine-list button").first.click()
    await panel.locator("#dream-home-engine-load").click()
    await expect(panel.locator("#dream-home-engine-state")).to_have_text("A local model is already loaded. Unload it first.")
    session.refuse = ""
    await panel.locator("#dream-home-engine-load").click()
    await expect(panel.locator("#dream-home-engine-state")).to_have_text("Checking model settings and available GPU memory…")
    session.state, session.message = "empty", "GPU 0 is in use by another process. Nothing was loaded."
    await expect(panel.locator("#dream-home-engine-state")).to_have_text("GPU 0 is in use by another process. Nothing was loaded.")
    await expect(panel.locator("#dream-home-engine-list button")).to_have_count(2)
    assert errors == []


async def test_a_missing_engine_is_said_and_use_it_in_chat_opens_the_model_choice(home):
    page, url, session, errors = home
    session.state, session.message = "missing", "The MachX engine was not found at /home/u/machx-inference-engine/build/src/ie. Install it there, or set DREAM_MACHX_DIR to where it is, and start Dream again."
    panel = await opened(page, url)
    await expect(panel.locator("#dream-home-engine-state")).to_contain_text("DREAM_MACHX_DIR")
    await expect(panel.locator("#dream-home-engine-load")).to_be_hidden()
    await panel.locator("#dream-home-engine-close").click()
    await expect(panel).to_be_hidden()
    session.state, session.model, session.message = "loaded", "alpha", "Local model: alpha"
    await page.locator("#dream-home-load").click()
    assert errors == []
    session.other.clear()
    await panel.locator("#dream-home-engine-use").click()
    # Chat's own Main model choice: the same press as Home's "Change model". (This stand-in session has no
    # agents to describe, so what the choice then draws is not looked at here.)
    await expect(page.locator("#dream-home-engine")).to_be_hidden()
    await page.wait_for_function("document.querySelector('#stat')")
    for _ in range(40):
        if "agent_status" in session.other:
            break
        await page.wait_for_timeout(100)
    assert "agent_status" in session.other


async def test_inside_the_desktop_window_the_button_still_goes_to_the_window(home):
    page, url, session, errors = home
    await page.add_init_script("""window.webkit = {messageHandlers: {dreamStartupAction: {postMessage: a => (window.__sent = (window.__sent || []).concat(a))}}};""")
    await page.goto(url)
    await expect(page.locator("#stat")).to_have_text("Ready")
    await page.locator("#dream-nav-home").click()
    await page.locator("#dream-home-load").click()
    assert await page.evaluate("window.__sent") == ["load-model"]
    await expect(page.locator("#dream-home-engine")).to_be_hidden()
    assert session.calls == [] and errors == []
