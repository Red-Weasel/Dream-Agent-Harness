"""DREAM-746 (the owner, 2026-11-23, of the Accounts tab: [feedback]; [feedback]; and of his picture of
account cards: [feedback]). The Accounts tab: each account's card
has its logo, a status badge, what the account says is left of its limits with a bar coloured by how much is left,
and what each of its models used as Dream counted it; under the accounts, the local models and the total that never
resets. The real page and server; the accounts' answers and Dream's counts are fixtures."""
import os
from pathlib import Path

from playwright.async_api import expect

import test_studio_controls
from test_cleanup_ui import setup

controls = test_studio_controls.controls


def _row(ident, label, turns, asks, jobs, tokens_in, tokens_out, share):
    return {"id": ident, "label": label, "turns": turns, "asks": asks, "jobs": jobs, "tokens_in": tokens_in,
            "tokens_out": tokens_out, "tokens": tokens_in + tokens_out, "share": share}


WEEK = [_row("machx:Qwen3.8-Flash", "Qwen3.8-Flash", 40, 0, 0, 2400000, 100000, 0.625),
        _row("anthropic:claude-fable-5-2", "Fable 5.2", 3, 14, 0, 980000, 20000, 0.25),
        _row("anthropic:claude-haiku-5-5", "Haiku 5.5", 9, 0, 0, 490000, 10000, 0.125)]
ALL = [_row("machx:Qwen3.8-Flash", "Qwen3.8-Flash", 400, 0, 0, 30000000, 1000000, 0.775),
       _row("anthropic:claude-fable-5-2", "Fable 5.2", 30, 90, 0, 8300000, 200000, 0.2125),
       _row("anthropic:claude-haiku-5-5", "Haiku 5.5", 9, 0, 0, 490000, 10000, 0.0125)]
SANDMAN = {"on": True, "auto": False, "helpers": [], "verifier": "", "roles": [], "providers": [], "usage": WEEK, "usage_all": ALL,
           "usage_days": 7, "lifetime": {"tokens_in": 38790000, "tokens_out": 1210000, "tokens": 40000000, "turns": 439,
                                         "asks": 90, "jobs": 0, "models": 3, "since": 1795300000}}
LIMITS = {"usage": [
    {"provider": "anthropic", "label": "Claude", "state": "ready", "error": None, "plan": "max", "models": [], "limit_reached": False,
     "checked_at": "2026-11-23T08:00:00+00:00", "windows": [
         {"id": "week", "label": "Weekly", "used_percent": 72.0, "left_percent": 28.0, "resets_at": "2026-11-28T20:59:00+00:00",
          "window_minutes": 10080, "models": ""},
         {"id": "five", "label": "5-hour", "used_percent": 91.0, "left_percent": 9.0, "resets_at": None, "window_minutes": 300, "models": ""},
         {"id": "opus", "label": "Opus weekly", "used_percent": 12.0, "left_percent": 88.0, "resets_at": None, "window_minutes": 10080, "models": ""}]}]}


async def _open(page, url, sandman=SANDMAN):
    async def limits(route):
        await route.fulfill(json=LIMITS)

    async def counts(route):
        await route.fulfill(json=sandman)
    await page.route("**/api/accounts/usage*", limits)
    await page.route("**/api/sandman", counts)
    await page.goto(url)
    await page.evaluate("window.DreamAccounts.open()")


async def _shot(page, name):
    folder = os.environ.get("DREAM_746_SHOTS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(Path(folder) / f"{name}.png"))


async def test_an_accounts_card_has_its_logo_its_limits_coloured_by_what_is_left_and_its_models_tokens(controls):
    server, page, api, url, errors = controls
    await page.set_viewport_size({"width": 1600, "height": 1200})
    calls, state, accounts = await setup(page)
    await _open(page, url)
    claude = page.locator(".da-account", has_text="Claude")
    await expect(claude.locator(".da-models .da-model")).to_have_count(2)
    # the head of a card: the account's logo, its name, a badge that says signed in and looks it
    assert await claude.locator("img.da-logo").get_attribute("src") == "/assets/provider-logos/claude.svg"
    assert await claude.locator("img.da-logo").evaluate("e => e.complete && e.naturalWidth > 0")
    await expect(claude.locator(".da-account-heading h3")).to_have_text("Claude")
    await expect(claude.locator(".da-badge")).to_have_text("Signed in")
    codex = page.locator(".da-account", has_text="Codex")
    await expect(codex.locator(".da-badge")).to_have_text("Signed out")
    colour = "e => getComputedStyle(e).color"
    assert await claude.locator(".da-badge").evaluate(colour) != await codex.locator(".da-badge").evaluate(colour)
    assert (await claude.get_attribute("data-status"), await codex.get_attribute("data-status")) == ("signed_in", "signed_out")
    # its limits, as the account reports them: every window, the bar coloured by how much is left
    rows = claude.locator(".da-usage-row")
    assert await rows.evaluate_all("els => els.map(e => [e.querySelector('.da-usage-label').textContent, e.dataset.level])") == [
        ["Weekly", "mid"], ["5-hour", "low"], ["Opus weekly", "ok"]]
    fills = await rows.locator(".da-usage-bar > span").evaluate_all("els => els.map(e => getComputedStyle(e).backgroundColor)")
    assert len(set(fills)) == 3
    await expect(rows.nth(0).locator(".da-usage-left")).to_contain_text("28% left · resets ")
    # what each of its models used, as Dream counted it: share of the week, how it was used, tokens in and out, all time
    assert await claude.locator(".da-models .da-usage-title").inner_text() == "TOKENS BY MODEL · LAST 7 DAYS"
    assert await claude.locator(".da-model").evaluate_all(
        "els => els.map(e => ['.da-model-name', '.da-model-share', '.da-model-sub'].map(s => e.querySelector(s).textContent))") == [
        ["Fable 5.2", "25%", "3 turns · 14 asks · 980K in · 20K out · 8.5M all time"],
        ["Haiku 5.5", "13%", "9 turns · 490K in · 10K out"]]            # no "all time" when it is the same as the week
    widths = await claude.locator(".da-model-bar > span").evaluate_all("els => els.map(e => Math.round(e.getBoundingClientRect().width))")
    assert widths[0] > widths[1] > 0
    # a signed-out account shows no usage and no models; its one button rests on the card's bottom edge, as Claude's do
    assert await codex.locator(".da-usage, .da-models").count() == 0
    for card in (claude, codex):
        box, actions = await card.bounding_box(), await card.locator(".da-actions").bounding_box()
        assert box["y"] + box["height"] - (actions["y"] + actions["height"]) < 24
    usage, buttons = await claude.locator(".da-usage").bounding_box(), await claude.locator(".da-actions").bounding_box()
    assert usage["y"] < buttons["y"]                                        # what is read first comes first
    # under the accounts: models of no signed-in account here, and the total that never resets
    others = page.locator(".da-others")
    await expect(others.locator("h3")).to_have_text("Local and other models")
    assert await others.locator(".da-model").evaluate_all(
        "els => els.map(e => ['.da-model-name', '.da-model-share', '.da-model-sub'].map(s => e.querySelector(s).textContent))") == [
        ["Qwen3.8-Flash", "63%", "40 turns · 2.4M in · 100K out · 31M all time"]]
    life = page.locator(".da-lifetime")
    await expect(life.locator("h3")).to_have_text("All time through Dream")
    await expect(life.locator(".da-total-figure")).to_have_text("40M tokens")
    said = await life.locator(".da-model-sub").inner_text()
    assert said.startswith("38.8M in · 1.2M out · 3 models · counted since ") and "2026" in said
    # cards: side by side, rounded, nothing spilling out, the page not scrolling sideways
    boxes = await page.locator(".da-account").evaluate_all("els => els.map(e => e.getBoundingClientRect().toJSON())")
    assert boxes[0]["top"] == boxes[1]["top"] and boxes[1]["left"] > boxes[0]["right"] and boxes[0]["height"] == boxes[1]["height"]
    assert await page.locator(".da-account, .da-card").evaluate_all(
        "els => els.every(e => parseFloat(getComputedStyle(e).borderRadius) >= 12 && e.scrollWidth <= e.clientWidth + 1)")
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    await _shot(page, "accounts-1600")
    await page.set_viewport_size({"width": 800, "height": 900})               # and in a narrow window
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert await page.locator(".da-model-name, .da-usage-label").evaluate_all(
        "els => els.filter(e => e.scrollWidth > e.clientWidth + 1 || e.clientWidth < 20).length") == 0
    await _shot(page, "accounts-800")
    assert errors == []


async def test_without_dreams_counts_the_accounts_and_their_limits_are_still_shown(controls):
    server, page, api, url, errors = controls
    calls, state, accounts = await setup(page)

    async def refused(route):
        await route.fulfill(status=503, json={"error": "Sandman settings are not available here."})
    await page.route("**/api/accounts/usage*", lambda route: route.fulfill(json=LIMITS))
    await page.route("**/api/sandman", refused)
    await page.goto(url)
    await page.evaluate("window.DreamAccounts.open()")
    claude = page.locator(".da-account", has_text="Claude")
    await expect(claude.locator(".da-usage-row")).to_have_count(3)
    assert await claude.locator(".da-models").count() == 0 and await page.locator(".da-totals > *").count() == 0
    await expect(page.locator(".da-totals")).to_be_hidden()
    assert errors == []


async def test_nothing_counted_yet_says_so_on_the_card_and_shows_no_total(controls):
    server, page, api, url, errors = controls
    calls, state, accounts = await setup(page)
    await _open(page, url, {**SANDMAN, "usage": [], "usage_all": [], "lifetime": {"tokens": 0, "tokens_in": 0, "tokens_out": 0, "models": 0, "since": None}})
    claude = page.locator(".da-account", has_text="Claude")
    await expect(claude.locator(".da-models .da-model-none")).to_have_text("None counted in the last 7 days.")
    assert await page.locator(".da-totals > *").count() == 0
    assert errors == []
