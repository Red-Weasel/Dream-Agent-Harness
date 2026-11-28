"""DREAM-739 (the owner, 2026-11-22): Sandman's screens, in a real browser at the owner's window size.

The Settings tab (the two switches, the helpers in the order they are asked, role and effort, who checks finished
work, what was used), the "Auto Sandman" switch directly under Understand in the rail, and the one plain line a
Sandman call is in the conversation. A real StudioServer with its real /api/sandman route; the accounts, their models
and the loaded local model are stand-ins, and Dream's data folder is a temporary one: no account, keyring, engine or
model is touched."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from dream import config
from dream.core import sandman
from dream.core.backends.base import Event
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer

pytestmark = pytest.mark.asyncio
SIZE = {"width": 2554, "height": 1338}                       # the owner's window
SMALLER = {"width": 1920, "height": 1080}
TIP = ("Auto Sandman lets your main model ask your other models for help, or to check its work, without asking you "
       "first. Choose the helpers in Settings, Sandman.")
TABLES = {
    "anthropic": [{"id": "claude-haiku-5-5", "label": "Haiku 5.5", "efforts": ["low", "high"]},
                  {"id": "claude-fable-5-2", "label": "Fable 5.2", "efforts": ["low", "medium", "high", "xhigh", "max"]}],
    "codex": [{"id": "gpt-6-astra", "label": "Astra 6", "efforts": ["low", "high"]}],
    "grok": [{"id": "grok-4.7", "label": "Grok 4.7", "efforts": []}],
    "antigravity": [{"id": "gemini-3.1-pro", "label": "Gemini 3.1 Pro", "efforts": []}],
}
SIGNED = {"anthropic", "codex", "grok"}
FABLE, ASTRA, GROK, GEMINI = "anthropic:claude-fable-5-2", "codex:gpt-6-astra", "grok:grok-4.7", "antigravity:gemini-3.1-pro"
ADVICE = "Sandman · Fable 5.2 · Reviewed\nIts advice:\nSkip lines where line.strip() is empty, in load().\n" + "\n".join(
    f"Point {n}: keep the importer's order of lines." for n in range(1, 15))


def _window(label, left, minutes, group=""):
    return {"id": label, "group": group, "label": label, "used_percent": 100 - left, "left_percent": left,
            "resets_at": "2026-11-26T21:00:00+00:00", "window_minutes": minutes, "models": ""}


# What each account reports (dream.core.subscription_usage, with the labels the real accounts gave on 2026-11-22):
# a short window and a weekly one, one account near its
# limit, one with two families of limits, one that could not be read.
LIMITS = [
    {"provider": "anthropic", "label": "Claude", "state": "ready", "error": None, "plan": "max", "limit_reached": False,
     "models": [], "windows": [_window("5-hour", 91.0, 300), _window("Weekly", 62.4, 10080)]},
    {"provider": "codex", "label": "ChatGPT · Codex", "state": "ready", "error": None, "plan": "pro", "limit_reached": True,
     "models": [], "windows": [_window("5-hour", 0.0, 300), _window("Weekly", 8.0, 10080)]},
    {"provider": "antigravity", "label": "Gemini", "state": "ready", "error": None, "plan": None, "limit_reached": False,
     "models": [], "windows": [_window("Weekly", 80.0, 10080, "Gemini Pro"), _window("5-hour", 99.0, 300, "Gemini Pro"),
                               _window("Weekly", 30.0, 10080, "Gemini Flash")]},
    {"provider": "grok", "label": "Grok", "state": "error", "error": "Grok did not answer.", "plan": None,
     "limit_reached": False, "models": [], "windows": []},
]


async def cards(group):
    """Each card of a group as (name, badge, the line under them)."""
    return await group.locator(".sm-card").evaluate_all(
        "els => els.map(e => ['.sm-card-name', '.sm-card-badge', '.sm-card-sub'].map(s => e.querySelector(s).textContent.replace(/\\s+/g, ' ').trim()))")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Dream's data folder and who is signed in, as tests/test_sandman_738.py isolates them."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(sandman, "_models", lambda provider: [dict(row) for row in TABLES.get(provider, [])])
    monkeypatch.setattr(sandman, "_signed_in", lambda provider: provider in SIGNED)
    monkeypatch.setattr(sandman, "_served", lambda: None)
    # DREAM-745: what the accounts say is left of their limits is a stand-in; no provider is asked.
    from dream.core import subscription_usage

    async def limits(*, force=False):
        return LIMITS
    monkeypatch.setattr(subscription_usage, "read_all", limits)
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    monkeypatch.delenv("DREAM_NESTED_LAYOUT", raising=False)      # the workers view as the owner has it: the feed (DREAM-704)
    sandman._SEEN.clear()
    return tmp_path / "data"


def saved(home):
    return json.loads((home / "sandman.json").read_text())


async def until(read, want, seconds=5.0):
    """Wait for what the server saved: the page shows a change only after the file is written, but not always first."""
    end = time.monotonic() + seconds
    while True:
        try:
            got = read()
        except (OSError, ValueError, KeyError, IndexError):
            got = None
        if got == want:
            return
        assert time.monotonic() < end, (got, want)
        await asyncio.sleep(0.05)


async def shot(page, name):
    folder = os.environ.get("DREAM_739_SHOTS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(Path(folder) / f"{name}.png"))


@contextlib.asynccontextmanager
async def studio(size=SIZE):
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture-27b", session_id="sandman-screens"))
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport=size)
            page.set_default_timeout(8000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await expect(page.locator("#dream-nav-sandman")).to_be_visible()
            yield page, server, errors
            await browser.close()
    finally:
        await server.stop()


async def open_tab(page):
    await page.locator("#dream-nav-settings").click()
    await page.locator("#dc-tab-sandman").click()
    await expect(page.locator("#dc-sandman .sm-list")).to_be_visible()
    return page.locator("#dc-sandman")


async def names(tab):
    return await tab.locator(".sm-row .sm-name").all_inner_texts()


async def fits(page):
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    assert await page.locator("#dream-controls").evaluate("e => e.scrollWidth <= e.clientWidth + 1")


@pytest.mark.parametrize("size", [SIZE, SMALLER], ids=["2554x1338", "1920x1080"])
async def test_the_tab_shows_the_switches_the_helpers_in_order_and_what_was_used(home, size):
    sandman.save([{"provider": "anthropic", "model": "claude-fable-5-2", "role": "code", "effort": "high"},
                  {"provider": "grok", "model": "grok-4.7", "role": "research"},
                  {"provider": "antigravity", "model": "gemini-3.1-pro", "on": False}])
    fable, grok = ({"provider": "anthropic", "model": "claude-fable-5-2", "model_label": "Fable 5.2"},
                   {"provider": "grok", "model": "grok-4.7", "model_label": "Grok 4.7"})
    for n in range(14):
        sandman.record("advise", fable, {"prompt_tokens": 15000 if n < 13 else 3000, "completion_tokens": 1000}, "provider", "s", "reviewed")
    for _ in range(3):
        sandman.record("task", grok, {"prompt_tokens": 30000, "completion_tokens": 2000}, "provider", "s", "reviewed")
    for _ in range(2):                                   # DREAM-744: the conversation's own model is counted too
        sandman.record_turn("machx", "Qwen3.8-Flash", 300000, 20000, "s")
    async with studio(size) as (page, _server, errors):
        tab = await open_tab(page)
        assert await page.locator("#dream-controls [role=tab]").all_inner_texts() == [
            "General", "Accounts", "Sandman", "Extensions", "Learning", "Analytics", "Advanced"]
        # the two switches, each with its one line
        lines = tab.locator(".sm-line")
        assert await lines.locator("h3").all_inner_texts() == ["Sandman", "Auto Sandman"]
        assert await lines.locator(".dc-help").all_inner_texts() == [
            "Your main model may ask the models below for help by itself.",
            "Calls go without asking you. When this is off, Dream asks you to allow each call."]
        for name in ("Sandman", "Auto Sandman"):
            await expect(tab.get_by_role("switch", name=name, exact=True)).to_have_attribute("aria-checked", "false")
        # the helpers, in the order they are asked
        await expect(tab.locator("h3", has_text="Helpers")).to_be_visible()
        await expect(tab.get_by_text("Asked in this order.", exact=True)).to_be_visible()
        assert await names(tab) == ["Claude · Fable 5.2", "Grok · Grok 4.7", "Gemini · Gemini 3.1 Pro"]
        row = tab.locator(f'.sm-row[data-helper="{FABLE}"]')
        await expect(row.get_by_role("switch")).to_have_attribute("aria-checked", "true")
        role = row.get_by_label("Role for Claude · Fable 5.2")
        await expect(role).to_have_value("code")
        assert await role.locator("option").all_inner_texts() == [
            "Anything", "Research", "Code and engineering", "Review and verify", "Design", "Custom"]
        effort = row.get_by_label("Effort for Claude · Fable 5.2")
        await expect(effort).to_have_value("high")
        assert await effort.locator("option").all_inner_texts() == ["Default", "low", "medium", "high", "xhigh", "max"]
        await expect(row.locator(".sm-words")).to_have_count(0)                      # only a Custom role has the text box
        await expect(row.get_by_role("button", name="Move Claude · Fable 5.2 up")).to_be_disabled()
        await expect(row.get_by_role("button", name="Move Claude · Fable 5.2 down")).to_be_enabled()
        await expect(row.get_by_role("button", name="Remove Claude · Fable 5.2")).to_be_enabled()
        grok_row = tab.locator(f'.sm-row[data-helper="{GROK}"]')
        await expect(grok_row.get_by_label("Role for Grok · Grok 4.7")).to_have_value("research")
        await expect(grok_row.locator("select")).to_have_count(1)                    # this model takes no effort setting
        # a helper that cannot be asked now says why, looks unavailable and stays editable
        gemini = tab.locator(f'.sm-row[data-helper="{GEMINI}"]')
        await expect(gemini).to_have_attribute("data-state", "signed_out")
        await expect(gemini.locator(".sm-note")).to_have_text("Gemini is not signed in.")
        colours = await tab.evaluate("""t => [...t.querySelectorAll('.sm-name')].map(n => getComputedStyle(n).color)""")
        assert colours[0] == colours[1] != colours[2]
        await expect(gemini.get_by_role("switch")).to_have_attribute("aria-checked", "false")
        await expect(gemini.get_by_role("switch")).to_be_enabled()
        await expect(gemini.get_by_label("Role for Gemini · Gemini 3.1 Pro")).to_be_enabled()
        await expect(gemini.get_by_role("button", name="Move Gemini · Gemini 3.1 Pro down")).to_be_disabled()
        # one box to add a model: only signed-in accounts' models that are not already rows
        add = tab.get_by_label("Add a model")
        assert await add.locator("option").all_inner_texts() == ["Choose a model…", "Claude · Haiku 5.5", "ChatGPT · Astra 6"]
        assert await tab.locator(".sm-out").all_inner_texts() == [
            "Gemini · not signed in", "GitHub Copilot · not signed in", "Local · no model loaded"]
        await expect(tab.locator(".sm-out button, .sm-out a")).to_have_count(0)
        # who checks finished work
        check = tab.get_by_label("Check finished work with")
        await expect(check).to_have_value("")
        assert await check.locator("option").all_inner_texts() == [
            "Dream picks", "Claude · Fable 5.2", "Grok · Grok 4.7", "Gemini · Gemini 3.1 Pro"]
        # what was used
        used = tab.locator(".sm-used")
        # DREAM-746: usage is one card for each account: what the account itself says is left of its limit, then what
        # each of its models used, as Dream counted it.
        await expect(used.locator("h3")).to_have_text("Usage")
        await expect(used.locator(".sm-cards-title")).to_have_text(
            "By account: what is left before its limit, and what each model used in the last 7 days")
        cards = used.locator(".sm-account")
        assert await cards.evaluate_all("els => els.map(e => [e.dataset.account, e.querySelector('.sm-card-name').textContent, "
                                        "e.querySelector('.sm-card-badge').textContent, e.dataset.level])") == [
            ["anthropic", "Claude", "62% left", "ok"], ["codex", "ChatGPT · Codex", "8% left", "low"],
            ["antigravity", "Gemini", "30% left", "mid"], ["grok", "Grok", "No reading", "none"],
            ["machx", "Local", "On this computer", "none"]]
        limit = "els => els.map(e => [e.querySelector('.sm-card-sub').textContent.split(' · resets ')[0], e.dataset.level])"
        assert await cards.nth(0).locator(".sm-limit").evaluate_all(limit) == [["Weekly limit", "ok"]]
        assert await cards.nth(2).locator(".sm-limit").evaluate_all(limit) == [          # a family of limits each, the weekly one
            ["Gemini Pro · 80% left · Weekly limit", "ok"], ["Gemini Flash · 30% left · Weekly limit", "mid"]]
        assert " · resets " in await cards.nth(0).locator(".sm-limit .sm-card-sub").inner_text()
        await expect(cards.nth(1).locator(".sm-card-said")).to_have_text("A limit is reached now.")
        await expect(cards.nth(3).locator(".sm-card-said")).to_have_text("Grok did not answer.")
        spent = await used.locator(".sm-limit .sm-usage-bar").evaluate_all(
            "els => els.map(e => Math.round(100 * e.firstChild.getBoundingClientRect().width / e.getBoundingClientRect().width))")
        assert spent == [38, 92, 20, 70]                                              # a limit's bar is what is used
        colours = await used.locator(".sm-limit .sm-usage-bar i").evaluate_all("els => els.map(e => getComputedStyle(e).backgroundColor)")
        assert len({colours[0], colours[1], colours[3]}) == 3 and colours[0] == colours[2]   # plenty, nearly out, getting low
        # each account's models: share of all the tokens counted this week, how it was used, tokens in and out
        models = "els => els.map(e => ['.sm-model-name', '.sm-model-share', '.sm-model-sub'].map(s => e.querySelector(s).textContent))"
        assert await cards.nth(0).locator(".sm-model").evaluate_all(models) == [["Fable 5.2", "22%", "14 asks · 198K in · 14K out"]]
        assert await cards.nth(3).locator(".sm-model").evaluate_all(models) == [["Grok 4.7", "10%", "3 jobs · 90K in · 6K out"]]
        assert await cards.nth(4).locator(".sm-model").evaluate_all(models) == [["Qwen3.8-Flash", "68%", "2 turns · 600K in · 40K out"]]
        await expect(cards.nth(1).locator(".sm-model-none")).to_have_text("No tokens counted in the last 7 days.")
        logos = await cards.evaluate_all(
            "els => els.map(e => (e.querySelector('img.sm-card-logo') || {getAttribute: () => e.querySelector('.sm-card-letter').textContent}).getAttribute('src'))")
        assert logos == ["/assets/provider-logos/claude.svg", "/assets/provider-logos/codex.svg", "/assets/provider-logos/gemini.svg",
                         "/assets/provider-logos/grok.svg", "L"]
        await expect(used.locator(".sm-usage-note")).to_contain_text("What is left is each account's own figure")
        # the total that never resets
        life = used.locator(".sm-lifetime")
        await expect(life.locator(".sm-card-name")).to_have_text("All time through Dream")
        await expect(life.locator(".sm-lifetime-total")).to_have_text("948K tokens")
        said = await life.locator(".sm-card-sub").inner_text()
        assert said.startswith("888K in · 60K out · 3 models · counted since ") and "2026" in said
        # cards: side by side, rounded, nothing spilling out of one
        boxes = await cards.evaluate_all("els => els.map(e => e.getBoundingClientRect().toJSON())")
        assert boxes[0]["top"] == boxes[1]["top"] and boxes[1]["left"] > boxes[0]["right"] and boxes[0]["width"] == boxes[1]["width"] >= 270
        assert await used.locator(".sm-card").evaluate_all(
            "els => els.every(e => parseFloat(getComputedStyle(e).borderRadius) >= 10 && e.scrollWidth <= e.clientWidth + 1)")
        assert await used.locator("img.sm-card-logo").evaluate_all("els => els.every(e => e.complete && e.naturalWidth > 0)")
        await life.scroll_into_view_if_needed()
        await shot(page, f"usage-{size['width']}")
        # nothing nested, no cards: every row is a plain line under the one before it
        assert await tab.evaluate("t => t.querySelectorAll('form, fieldset, details, article, dialog').length") == 0
        boxes = await tab.locator(".sm-row").evaluate_all("rows => rows.map(r => r.getBoundingClientRect().toJSON())")
        assert all(a["bottom"] <= b["top"] + 1 and a["left"] == b["left"] for a, b in zip(boxes, boxes[1:]))
        assert all(box["height"] < 100 for box in boxes)
        await fits(page)
        await shot(page, f"tab-{size['width']}")
        assert errors == []


async def test_nothing_used_yet_and_every_model_already_a_helper_are_said_plainly(home, monkeypatch):
    monkeypatch.setattr(sandman, "_signed_in", lambda provider: provider == "grok")
    async with studio() as (page, _server, errors):
        tab = await open_tab(page)
        assert await names(tab) == ["Grok · Grok 4.7"]                               # until a list is saved: the signed-in account
        # nothing counted yet: the accounts' limits are still shown, each card saying no tokens were counted, and no total
        await expect(tab.locator(".sm-account").first.locator(".sm-model-none")).to_have_text("No tokens counted in the last 7 days.")
        assert await tab.locator(".sm-lifetime").count() == 0 and await tab.locator(".sm-model").count() == 0
        add = tab.get_by_label("Add a model")
        await expect(add).to_be_disabled()
        assert await add.locator("option").all_inner_texts() == ["Every model you can use is already a helper"]
        assert not (home / "sandman.json").exists()                                   # looking saved nothing
        assert errors == []


async def test_auto_turns_sandman_on_and_turning_sandman_off_turns_auto_off(home):
    async with studio() as (page, _server, errors):
        tab = await open_tab(page)
        on, auto = (tab.get_by_role("switch", name=name, exact=True) for name in ("Sandman", "Auto Sandman"))
        rail = page.locator("#dream-nav-sandman")
        await auto.click()                                                            # the approval alone turns Sandman on
        await expect(auto).to_have_attribute("aria-checked", "true")
        await expect(on).to_have_attribute("aria-checked", "true")
        await expect(on.locator("span")).to_have_text("On")
        await expect(rail).to_have_attribute("aria-pressed", "true")                  # the rail agrees
        assert (sandman.on(), sandman.auto()) == (True, True)
        await auto.click()                                                            # taking the approval back leaves Sandman on
        await expect(auto).to_have_attribute("aria-checked", "false")
        await expect(on).to_have_attribute("aria-checked", "true")
        await expect(rail).to_have_attribute("aria-pressed", "false")
        assert (sandman.on(), sandman.auto()) == (True, False)
        await auto.click()
        await expect(auto).to_have_attribute("aria-checked", "true")
        await on.click()                                                              # Sandman off turns Auto off
        await expect(on).to_have_attribute("aria-checked", "false")
        await expect(auto).to_have_attribute("aria-checked", "false")
        await expect(rail).to_have_attribute("aria-pressed", "false")
        assert (sandman.on(), sandman.auto()) == (False, False)
        await on.click()
        await expect(on).to_have_attribute("aria-checked", "true")
        await expect(auto).to_have_attribute("aria-checked", "false")
        await expect(on).to_be_focused()                                              # the keyboard stays where it was
        assert errors == []


async def test_a_role_an_effort_and_the_owners_own_words_save_and_survive_a_reload(home):
    async with studio() as (page, _server, errors):
        tab = await open_tab(page)
        assert await names(tab) == ["Claude · Fable 5.2", "ChatGPT · Astra 6", "Grok · Grok 4.7"]
        assert not (home / "sandman.json").exists()
        await tab.get_by_label("Role for Grok · Grok 4.7").select_option("research")
        await expect(tab.get_by_label("Role for Grok · Grok 4.7")).to_have_value("research")
        await until(lambda: (home / "sandman.json").exists(), True)
        assert [(row["provider"], row["role"]) for row in saved(home)["helpers"]] == [
            ("anthropic", "anything"), ("codex", "anything"), ("grok", "research")]
        await tab.get_by_label("Effort for Claude · Fable 5.2").select_option("max")
        await until(lambda: saved(home)["helpers"][0]["effort"], "max")
        # Custom: one text field appears in that row, for the owner's own words
        astra = tab.locator(f'.sm-row[data-helper="{ASTRA}"]')
        await expect(astra.locator(".sm-words")).to_have_count(0)
        await tab.get_by_label("Role for ChatGPT · Astra 6").select_option("custom")
        words = astra.locator(".sm-words")
        await expect(words).to_have_attribute("placeholder", "What this model is for, in your words")
        await words.fill("You check the maths.")
        await words.press("Enter")
        await until(lambda: saved(home)["helpers"][1]["role_text"], "You check the maths.")
        await expect(words).to_have_value("You check the maths.")
        # words still being typed are carried by the next change, not lost to it
        await words.fill("You check the maths and the units.")
        await astra.get_by_role("switch").click()
        await expect(astra.get_by_role("switch")).to_have_attribute("aria-checked", "false")
        assert saved(home)["helpers"][1] == {"provider": "codex", "model": "gpt-6-astra", "on": False, "role": "custom",
                                             "role_text": "You check the maths and the units.", "effort": ""}
        await page.reload()
        await expect(page.locator("#dream-nav-sandman")).to_be_visible()
        tab = await open_tab(page)
        await expect(tab.get_by_label("Role for Grok · Grok 4.7")).to_have_value("research")
        await expect(tab.get_by_label("Effort for Claude · Fable 5.2")).to_have_value("max")
        await expect(tab.get_by_label("Role for ChatGPT · Astra 6")).to_have_value("custom")
        await expect(tab.locator(f'.sm-row[data-helper="{ASTRA}"] .sm-words')).to_have_value("You check the maths and the units.")
        await expect(tab.locator(f'.sm-row[data-helper="{ASTRA}"]').get_by_role("switch")).to_have_attribute("aria-checked", "false")
        await tab.get_by_label("Effort for Claude · Fable 5.2").select_option("")       # Default: the model's own
        await until(lambda: saved(home)["helpers"][0]["effort"], "")
        await tab.get_by_label("Role for ChatGPT · Astra 6").select_option("review")
        await expect(tab.locator(".sm-words")).to_have_count(0)
        await until(lambda: saved(home)["helpers"][1]["role_text"], "")
        await shot(page, "tab-edited")
        assert errors == []


async def test_add_move_and_remove_a_helper(home):
    async with studio() as (page, _server, errors):
        tab = await open_tab(page)
        await tab.get_by_label("Add a model").select_option(label="Claude · Haiku 5.5")
        await expect(tab.locator(".sm-row")).to_have_count(4)
        assert await names(tab) == ["Claude · Fable 5.2", "ChatGPT · Astra 6", "Grok · Grok 4.7", "Claude · Haiku 5.5"]
        assert saved(home)["helpers"][3] == {"provider": "anthropic", "model": "claude-haiku-5-5", "on": True,
                                             "role": "anything", "role_text": "", "effort": ""}
        assert await tab.get_by_label("Add a model").locator("option").all_inner_texts() == ["Every model you can use is already a helper"]
        up = tab.get_by_role("button", name="Move Claude · Haiku 5.5 up")
        await up.click()
        await expect(tab.locator(".sm-row").nth(2).locator(".sm-name")).to_have_text("Claude · Haiku 5.5")
        await expect(up).to_be_focused()
        await up.click()
        await up.click()
        await expect(tab.locator(".sm-row").first.locator(".sm-name")).to_have_text("Claude · Haiku 5.5")
        await expect(up).to_be_disabled()
        await expect(tab.get_by_role("button", name="Move Claude · Haiku 5.5 down")).to_be_focused()   # the keyboard is not dropped
        assert [row["model"] for row in saved(home)["helpers"]] == ["claude-haiku-5-5", "claude-fable-5-2", "gpt-6-astra", "grok-4.7"]
        await tab.get_by_role("button", name="Move Claude · Fable 5.2 down").click()
        await expect(tab.locator(".sm-row").nth(2).locator(".sm-name")).to_have_text("Claude · Fable 5.2")
        assert [row["model"] for row in saved(home)["helpers"]] == ["claude-haiku-5-5", "gpt-6-astra", "claude-fable-5-2", "grok-4.7"]
        # the model that checks finished work is removed: the choice goes back to "Dream picks" in the same save
        await tab.get_by_label("Check finished work with").select_option(label="ChatGPT · Astra 6")
        await until(lambda: saved(home)["verifier"], ASTRA)
        await tab.get_by_role("button", name="Remove ChatGPT · Astra 6").click()
        await expect(tab.locator(".sm-row")).to_have_count(3)
        assert await names(tab) == ["Claude · Haiku 5.5", "Claude · Fable 5.2", "Grok · Grok 4.7"]
        assert saved(home)["verifier"] == "" and [row["model"] for row in saved(home)["helpers"]] == [
            "claude-haiku-5-5", "claude-fable-5-2", "grok-4.7"]
        await expect(tab.get_by_label("Check finished work with")).to_have_value("")
        assert await tab.get_by_label("Add a model").locator("option").all_inner_texts() == ["Choose a model…", "ChatGPT · Astra 6"]
        await expect(tab.locator(".sm-problem")).to_have_count(0)
        assert errors == []


async def test_check_finished_work_with_saves_and_survives_a_reload(home):
    async with studio() as (page, _server, errors):
        tab = await open_tab(page)
        check = tab.get_by_label("Check finished work with")
        assert await check.locator("option").all_inner_texts() == ["Dream picks", "Claude · Fable 5.2", "ChatGPT · Astra 6", "Grok · Grok 4.7"]
        await check.select_option(label="Grok · Grok 4.7")
        await until(lambda: (home / "sandman.json").exists() and saved(home)["verifier"], GROK)
        await page.reload()
        await expect(page.locator("#dream-nav-sandman")).to_be_visible()
        tab = await open_tab(page)
        await expect(tab.get_by_label("Check finished work with")).to_have_value(GROK)
        await tab.get_by_label("Check finished work with").select_option("")
        await until(lambda: saved(home)["verifier"], "")
        assert errors == []


async def test_the_servers_sentence_is_shown_and_the_row_returns_to_what_is_saved(home):
    async with studio() as (page, _server, errors):
        tab = await open_tab(page)
        refused = []

        async def refuse(route):
            if route.request.method != "POST" or refused:
                return await route.fallback()
            refused.append(route.request.post_data_json)
            await route.fulfill(status=400, json={"error": "That role is not one of the choices."})
        await page.route("**/api/sandman", refuse)
        role = tab.get_by_label("Role for Grok · Grok 4.7")
        await role.select_option("design")
        problem = tab.locator(".sm-problem")
        await expect(problem).to_have_text("That role is not one of the choices.")      # the server's own words, as they are
        await expect(problem).to_have_attribute("role", "alert")
        await expect(role).to_have_value("anything")                                     # back to what is saved
        assert refused[0]["action"] == "save" and refused[0]["helpers"][2]["role"] == "design"
        assert not (home / "sandman.json").exists()
        await role.select_option("design")                                               # the next change that is saved clears it
        await expect(role).to_have_value("design")
        await expect(problem).to_have_count(0)
        assert saved(home)["helpers"][2]["role"] == "design"
        # the real server refusing: a verifier that is not in the list
        answer = await page.evaluate("""async () => { const r = await fetch('/api/sandman', {method:'POST', headers:{'X-Dream-Token':TOKEN,
            'Content-Type':'application/json'}, body:JSON.stringify({action:'save', helpers:[], verifier:'grok:grok-4.7'})}); return [r.status, await r.json()]; }""")
        assert answer == [400, {"error": "The model that checks finished work has to be in the list."}]
        assert errors == []


@pytest.mark.parametrize("size", [SIZE, SMALLER], ids=["2554x1338", "1920x1080"])
async def test_the_rail_switch_is_directly_under_understand_explains_itself_and_agrees_with_settings(home, size):
    async with studio(size) as (page, _server, errors):
        rail, under = page.locator("#dream-nav-sandman"), page.locator("#dream-nav-understand")
        order = await page.locator("#dream-nav > *").evaluate_all("ns => ns.map(n => n.id || n.className)")
        assert order[order.index("dream-nav-understand") + 1] == "dream-nav-sandman"
        assert order.index("dream-nav-sandman") < order.index("dream-frontiers")
        await expect(rail).to_have_class("dream-nav-toggle dream-nav-sandman")           # the same switch as Understand
        await expect(rail).to_have_attribute("aria-pressed", "false")
        await expect(rail.locator("span")).to_have_text("Auto Sandman")
        await expect(rail).to_have_accessible_name("Auto Sandman")
        await expect(rail).to_have_accessible_description(TIP)
        a, b = await under.bounding_box(), await rail.bounding_box()
        assert (a["x"], a["width"]) == (b["x"], b["width"]) and abs(a["height"] - b["height"]) <= 6   # the same row
        assert await rail.locator("span").evaluate("s => s.getClientRects().length") == 1    # its name is on one line
        assert 0 <= b["y"] - (a["y"] + a["height"]) <= 12
        assert await rail.evaluate("b => b.scrollWidth <= b.clientWidth")                # the name is whole
        same = "b => { const s = getComputedStyle(b, '::after'); return [s.width, s.height, s.backgroundColor]; }"
        assert await rail.evaluate(same) == await under.evaluate(same)                   # the same knob
        # the information mark: an "i" in a circle whose tip says what the switch does
        info, tip = rail.locator(".dream-nav-info"), page.locator("#dream-sandman-tip")
        await expect(info).to_have_text("i")
        assert await info.evaluate("i => { const s = getComputedStyle(i); return s.borderRadius === '50%' && s.borderTopStyle === 'solid' && i.offsetWidth === i.offsetHeight; }")
        await expect(tip).to_be_hidden()
        await info.hover()
        await expect(tip).to_be_visible()
        await expect(tip).to_have_text(TIP)
        await expect(tip).to_have_attribute("role", "tooltip")
        box = await tip.bounding_box()
        assert box["x"] >= b["x"] + b["width"] and box["x"] + box["width"] <= size["width"] and box["y"] >= 0 and box["y"] + box["height"] <= size["height"]
        await shot(page, f"rail-tip-{size['width']}")
        await page.mouse.move(size["width"] / 2, size["height"] / 2)
        await expect(tip).to_be_hidden()
        await under.focus()
        await page.keyboard.press("Tab")                                                 # reached by keyboard: the tip shows
        await expect(rail).to_be_focused()
        await expect(tip).to_be_visible()
        await page.keyboard.press("Escape")
        await expect(tip).to_be_hidden()
        # one click turns it on (and Sandman with it); Settings says the same, and what Settings changes shows here
        await rail.click()
        await expect(rail).to_have_attribute("aria-pressed", "true")
        assert (sandman.on(), sandman.auto()) == (True, True)
        assert await rail.evaluate(same) != await under.evaluate(same)                   # its knob shows on
        assert await page.evaluate("DreamSandman.state()") == {"on": True, "auto": True, "loaded": True, "pending": False}
        await shot(page, f"rail-on-{size['width']}")
        tab = await open_tab(page)
        on, auto = (tab.get_by_role("switch", name=name, exact=True) for name in ("Sandman", "Auto Sandman"))
        await expect(auto).to_have_attribute("aria-checked", "true")
        await expect(on).to_have_attribute("aria-checked", "true")
        await on.click()
        await expect(rail).to_have_attribute("aria-pressed", "false")
        await rail.click()
        await expect(auto).to_have_attribute("aria-checked", "true")
        await rail.click()
        await expect(rail).to_have_attribute("aria-pressed", "false")
        await expect(auto).to_have_attribute("aria-checked", "false")
        await expect(on).to_have_attribute("aria-checked", "true")
        assert (sandman.on(), sandman.auto()) == (True, False)
        # the desktop window drives the same module: its call changes what the page shows
        assert (await page.evaluate("DreamSandman.setAuto(true)"))["auto"] is True
        await expect(rail).to_have_attribute("aria-pressed", "true")
        await expect(auto).to_have_attribute("aria-checked", "true")
        # a change made somewhere else (the terminal, another window) shows when this page is looked at again
        sandman.set_on(False)
        await page.evaluate("DreamSandman.refresh()")
        await expect(rail).to_have_attribute("aria-pressed", "false")
        await expect(auto).to_have_attribute("aria-checked", "false")
        await fits(page)
        assert errors == []


async def test_a_conversation_brought_to_the_front_reads_the_switch_again_before_it_is_believed(home):
    """The desktop window shows one conversation's page at a time and follows what that page says. A page that was
    away while another changed the switch says "not settled" until it has read the server again."""
    async with studio() as (page, _server, errors):
        rail = page.locator("#dream-nav-sandman")
        await expect(rail).to_have_attribute("aria-pressed", "false")
        assert await page.evaluate("DreamSandman.state()") == {"on": False, "auto": False, "loaded": True, "pending": False}
        sandman.set_auto(True)                                                           # changed from another conversation

        async def slowly(route):
            await asyncio.sleep(0.4)
            await route.fallback()
        await page.route("**/api/sandman", slowly)
        during = await page.evaluate("""() => { window.dispatchEvent(new CustomEvent('dream:workspace-visibility', {detail:{active:true}}));
            return DreamSandman.state(); }""")
        assert during == {"on": False, "auto": False, "loaded": True, "pending": True}   # what the desktop's poll skips
        await expect(rail).to_have_attribute("aria-pressed", "true")
        assert await page.evaluate("DreamSandman.state()") == {"on": True, "auto": True, "loaded": True, "pending": False}
        assert errors == []


async def test_a_refused_click_on_the_rail_says_why_and_the_switch_stays_as_saved(home):
    async with studio() as (page, _server, errors):
        async def refuse(route):
            if route.request.method != "POST":
                return await route.fallback()
            await route.fulfill(status=500, json={"error": "Sandman settings could not be saved on this computer."})
        await page.route("**/api/sandman", refuse)
        rail, tip = page.locator("#dream-nav-sandman"), page.locator("#dream-sandman-tip")
        await rail.click()
        await expect(tip).to_be_visible()
        await expect(tip).to_have_text("Sandman settings could not be saved on this computer.")
        await expect(rail).to_have_attribute("aria-pressed", "false")
        assert await page.evaluate("DreamSandman.setAuto(true)") == {
            "on": False, "auto": False, "loaded": True, "pending": False, "ok": False,
            "error": "Sandman settings could not be saved on this computer."}            # never an unhandled failure
        assert (sandman.on(), sandman.auto()) == (False, False)
        assert errors == []


async def test_a_sandman_call_is_one_plain_line_in_the_conversation_and_nothing_is_added_by_the_message_box(home):
    async with studio() as (page, server, errors):
        composer = "() => { const f = document.querySelector('footer'); return [f.innerText, f.querySelectorAll('*').length, JSON.stringify(f.getBoundingClientRect())]; }"

        async def settled():
            """The message box area once the page has stopped changing it (any turn redraws parts of it)."""
            seen = await page.evaluate(composer)
            for _ in range(40):
                await page.wait_for_timeout(250)
                again = await page.evaluate(composer)
                if again == seen:
                    return seen
                seen = again
            raise AssertionError("the message box area never settled")
        bus = server.bus
        cards = page.locator("#stream .tool")
        # an ordinary turn first: any other tool reads as it always did, and this is the message box to compare with
        bus.publish(Event("turn_start", {}))
        bus.publish(Event("tool_use", {"id": "r1", "name": "read_file", "input": {"path": "importer.py"}}))
        bus.publish(Event("tool_result", {"id": "r1", "content": "def load(lines): ..."}))
        other = cards.nth(0)
        await expect(other.locator(".badge")).to_have_text("Completed")
        assert [await other.locator(part).inner_text() for part in (".tname", ".targ", ".badge")] == ["read_file", "importer.py", "Completed"]
        assert await other.get_attribute("data-sandman") is None
        bus.publish(Event("turn_end", {}))
        await expect(page.locator("#cw-phase")).to_have_text("Ready")
        before = await settled()
        bus.publish(Event("turn_start", {}))
        bus.publish(Event("tool_use", {"id": "s1", "name": "sandman_advise", "input": {}}))
        first = cards.nth(1)
        await expect(first.locator(".tname")).to_have_text("Sandman · Advising…")       # while it runs
        await expect(first).to_have_attribute("data-active", "true")
        assert (await first.locator(".targ").inner_text(), await first.locator(".badge").inner_text()) == ("", "")
        await expect(page.locator("#cw-phase")).to_have_text("Asking Sandman")
        bus.publish(Event("tool_result", {"id": "s1", "content": ADVICE}))
        await expect(first.locator(".tname")).to_have_text("Sandman · Fable 5.2 · Reviewed")
        await expect(first).to_have_attribute("data-active", "false")
        assert await first.locator(".badge").inner_text() == ""
        assert await first.evaluate("card => card.open") is False                         # one compact line until opened
        line = await first.locator("summary").bounding_box()
        assert line["height"] <= 44
        await first.locator("summary").click()                                            # opening it shows the advice
        advice = first.locator(".feed-advice")
        await expect(advice).to_be_visible()
        assert await advice.inner_text() == ADVICE                                        # all of it, not the first ten lines
        await shot(page, "chat-line-open")
        await first.locator("summary").click()
        # checking finished work, answered by the second helper after the first could not be asked
        bus.publish(Event("tool_use", {"id": "s2", "name": "mcp__dream__sandman_verify", "input": {"helper": "Astra 6"}}))
        second = cards.nth(2)
        await expect(second.locator(".tname")).to_have_text("Sandman · Checking the work…")
        bus.publish(Event("tool_result", {"id": "s2", "content": "Sandman · Astra 6 · Reviewed (Fable 5.2: out of usage or rate limited)\nIts check of your work:\nPass."}))
        await expect(second.locator(".tname")).to_have_text("Sandman · Astra 6 · Reviewed (Fable 5.2: out of usage or rate limited)")
        assert await second.locator(".tname").evaluate("n => n.scrollWidth <= n.clientWidth")   # the whole line shows
        # the owner said no to the question, or the call failed: no such first line
        bus.publish(Event("tool_use", {"id": "s3", "name": "sandman_advise", "input": {}}))
        bus.publish(Event("tool_result", {"id": "s3", "is_error": True, "content": "Permission denied by the user."}))
        third = cards.nth(3)
        await expect(third.locator(".tname")).to_have_text("Sandman · Not asked")
        await expect(third).to_have_class("tool err")
        for n, (said, shown) in enumerate([("Sandman · Grok 4.7 · Declined\nI cannot help with that.\nCarry on with your own judgment.", "Sandman · Grok 4.7 · Declined"),
                                           ("Sandman · Unavailable (no helper is switched on. The owner chooses helpers in Settings, Sandman)\nNo other model could be asked just now.",
                                            "Sandman · Unavailable (no helper is switched on. The owner chooses helpers in Settings, Sandman)")], start=4):
            bus.publish(Event("tool_use", {"id": f"s{n}", "name": "sandman_advise", "input": {}}))
            bus.publish(Event("tool_result", {"id": f"s{n}", "content": said}))
            await expect(cards.nth(n).locator(".tname")).to_have_text(shown)
        bus.publish(Event("turn_end", {}))
        await expect(page.locator("#cw-phase")).to_have_text("Ready")
        await shot(page, "chat-lines")
        # nothing near the message box: the same words, the same elements, the same place as after an ordinary turn
        await page.locator("#dream-nav-sandman").click()
        await expect(page.locator("#dream-nav-sandman")).to_have_attribute("aria-pressed", "true")
        after = await settled()
        assert after == before and "Sandman" not in after[0]
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        assert errors == []


async def test_the_workers_view_says_the_same_line_and_shows_the_helper_as_an_agent_with_its_advice(home):
    async with studio() as (page, server, errors):
        bus = server.bus
        await page.locator("#dream-nav-nested").click()
        view = page.locator("#dream-nested-page")
        await expect(view).to_be_visible()
        bus.publish(Event("turn_start", {}))
        bus.publish(Event("tool_use", {"id": "s1", "name": "sandman_advise", "input": {}}))
        line = view.locator("#nd-convo .nd-tool-msg").first
        await expect(line.locator(".nd-tool-name")).to_have_text("Sandman")
        await expect(line.locator(".nd-tool-args")).to_have_text("Advising…")
        # the helper as the backend reports it (tests/test_sandman_738.py: one row per helper tried)
        run = {"run_id": "sandman-0a1b2c3d4e5f", "agent": "Sandman · Astra 6", "phase": "advise", "model": "gpt-6-astra"}
        bus.publish(Event("agent_activity", {**run, "kind": "status", "status": "running", "text": "Advising"}))
        row = view.locator('.nd-item[data-run-id="sandman-0a1b2c3d4e5f"]')
        await expect(row).to_contain_text("Sandman · Astra 6")
        await expect(row).to_contain_text("gpt-6-astra")
        await expect(row).to_contain_text("Advising")
        bus.publish(Event("agent_activity", {**run, "kind": "response", "text": "Skip lines where line.strip() is empty, in load().",
                                             "usage": {"prompt_tokens": 900, "completion_tokens": 40}, "duration_ms": 2100,
                                             "context": {"used": 900, "window": 157333}}))
        bus.publish(Event("agent_activity", {**run, "kind": "status", "status": "completed", "text": "Reviewed"}))
        bus.publish(Event("tool_result", {"id": "s1", "content": "Sandman · Astra 6 · Reviewed\nIts advice:\nSkip lines where line.strip() is empty, in load()."}))
        await expect(line.locator(".nd-tool-args")).to_have_text("Astra 6 · Reviewed")
        await expect(line.locator(".nd-badge")).to_have_text("Completed")
        await expect(row).to_contain_text("Reviewed")
        await expect(row.locator(".nd-cnum")).to_have_text("900 / 157,333 · 1%")          # its own context
        await row.click()
        feed = view.locator('.nd-win[data-run-id="sandman-0a1b2c3d4e5f"]')
        await expect(feed).to_contain_text("Skip lines where line.strip() is empty, in load().")   # its feed is the advice
        await shot(page, "workers-helper")
        bus.publish(Event("turn_end", {}))
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        assert errors == []
