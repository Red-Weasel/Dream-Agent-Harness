"""DREAM-710 (the owner, 2026-11-21: [feedback]). The quiz runs on the account, model and effort chosen."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from playwright.async_api import expect

from dream import quiz_eval
from test_quiz_eval_697 import Recorded, begin, children, settings, tool  # noqa: F401

Event = SimpleNamespace


def test_the_accounts_a_quiz_can_run_on_with_their_models_and_efforts(tool):
    found = {row["key"]: row for row in quiz_eval.choices()}
    assert list(found) == ["anthropic", "codex", "grok", "antigravity"] or set(found) == set(quiz_eval.ACCOUNTS)
    claude = {m["id"]: m["efforts"] for m in found["anthropic"]["models"]}
    assert claude["claude-opus-5-5"] == ["low", "medium", "high", "xhigh", "max"]
    assert found["codex"]["models"] and found["grok"]["models"] and found["antigravity"]["models"]
    assert all(m["efforts"] == [] for m in found["antigravity"]["models"])       # a Gemini variant's level is in its name
    assert quiz_eval.status()["choices"] == quiz_eval.choices()
    assert quiz_eval.status()["defaults"]["provider"] == "machx"                  # with nothing chosen it is the local model


def test_a_run_keeps_the_account_model_and_effort_and_refuses_an_effort_the_model_lacks(tool, monkeypatch):
    run, folder = begin(monkeypatch, provider="anthropic", model="claude-opus-5-5", effort="max")
    kept = quiz_eval.load(run["id"])["settings"]
    assert (kept["provider"], kept["model"], kept["effort"]) == ("anthropic", "claude-opus-5-5", "max")
    (folder / "stop").write_text("stop\n")
    asyncio.run(quiz_eval._run(folder))                                          # ended, so another can be started
    monkeypatch.setattr(quiz_eval, "_spawn", Recorded)
    with pytest.raises(ValueError, match="not one this model takes"):
        quiz_eval.start(settings(provider="anthropic", model="claude-opus-5-5", effort="ultra"))
    with pytest.raises(ValueError, match="set when the model is loaded"):
        quiz_eval.start(settings(provider="machx", model="loaded-model", effort="high"))
    plain = quiz_eval.start(settings(provider="codex", model="gpt-6.2-sol"))
    assert plain["settings"]["effort"] is None and plain["settings"]["provider"] == "codex"


def test_a_problem_on_an_account_uses_the_shared_sign_in_and_the_chosen_effort(tool, monkeypatch):
    made = []

    class Engine:
        effort = None

        def __init__(self, **kwargs):
            self.kwargs, self.set, self.effort_at_start = kwargs, [], "unset"
            self.backend = SimpleNamespace(messages=[], _text_recovered_calls=0)
            made.append(self)

        async def start(self):
            self.effort_at_start = self.effort

        def set_effort(self, level):
            self.set.append(level)

        async def ask(self, text):
            yield Event(kind="assistant_done", data="It is done.")
            yield Event(kind="result", data={"is_error": False, "num_turns": 1, "usage": {}})

        async def stop(self, consolidate=True):
            pass
    import dream.core.engine as engine_module
    monkeypatch.setattr(engine_module, "Engine", Engine)

    def one(**chosen):
        run, folder = begin(monkeypatch, ids=["p1"], **chosen)
        (folder / "kit" / "p1").mkdir(parents=True)
        for name in ("results", "sessions"):
            (folder / name).mkdir()
        (folder / "prompts.json").write_text(json.dumps({"p1": "Read TASK.md and do what it asks."}))
        asyncio.run(quiz_eval._problem(folder, "p1"))
        (folder / "stop").write_text("stop\n")
        asyncio.run(quiz_eval._run(folder))
        return made[-1], json.loads((folder / "results" / "p1.json").read_text())
    engine, result = one(provider="anthropic", model="claude-opus-5-5", effort="high")
    assert engine.kwargs["provider"] == "anthropic" and engine.kwargs["model"] == "claude-opus-5-5"
    assert engine.kwargs["shared_signin"] is True
    assert engine.effort_at_start == "high" and engine.set == ["high"] and result["ended"] == "finished"
    engine, _ = one(provider="grok", model="grok-4.7")
    assert engine.kwargs["shared_signin"] is True and engine.effort_at_start is None and engine.set == []


async def test_choosing_claude_on_the_card_runs_the_quiz_on_claude(tool, monkeypatch):
    """The owner's case, in a real browser at his window size: choose Claude, a model and an effort; Run sends them."""
    from playwright.async_api import async_playwright
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    from dream.local import machx
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    monkeypatch.setattr(machx, "served_model_id", lambda: "fixture-27b")
    monkeypatch.setattr(quiz_eval, "_spawn", Recorded)
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture-27b", session_id="quiz-pick"))
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport={"width": 2554, "height": 1338})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await page.locator("#dream-nav-nested").click()
            await page.locator("#nd-tab-evaluations").click()
            card = page.locator("#qz-card")
            where, which, level = card.locator("#qz-provider"), card.locator("#qz-model-pick"), card.locator("#qz-effort")
            await expect(where).to_be_visible()                                   # in view without opening Options
            await expect(where).to_have_value("machx")                            # the local model until he chooses
            await expect(card.locator(".qz-line")).to_have_text("fixture-27b · Coding quiz (3)")
            await expect(which).to_be_hidden()
            labels = await where.locator("option").all_inner_texts()
            assert labels[0] == "The local model on this computer" and any("Claude" in text for text in labels)
            await where.select_option("anthropic")
            await expect(which).to_be_visible()
            await which.select_option("claude-opus-5-5")
            assert await level.locator("option").all_inner_texts() == ["The provider's default", "low", "medium", "high", "xhigh", "max"]
            await level.select_option("high")
            await expect(card.locator(".qz-line")).to_have_text("claude-opus-5-5 · Coding quiz (3)")
            await expect(card.locator(".qz-hint")).to_contain_text("uses that subscription")
            await card.get_by_text("Options").click()
            await expect(card.locator("#qz-temperature")).to_be_hidden()          # the local model's settings step aside
            await expect(card.locator("#qz-parallel")).to_be_visible()
            await card.locator("#qz-run").click()
            await expect(page.locator("#qz-chip")).to_be_visible()
            started = quiz_eval.active()["settings"]
            assert (started["provider"], started["model"], started["effort"]) == ("anthropic", "claude-opus-5-5", "high")
            assert started["parallel"] == 3 and started["minutes"] == 30
            await page.reload()                                                   # the choice is remembered
            await page.locator("#dream-nav-nested").click()
            await page.locator("#nd-tab-evaluations").click()
            await expect(page.locator("#qz-provider")).to_have_value("anthropic")
            await expect(page.locator("#qz-model-pick")).to_have_value("claude-opus-5-5")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1") and errors == []
            await browser.close()
    finally:
        await server.stop()


def test_a_run_says_which_model_it_used_and_how_much(tool, monkeypatch):
    """DREAM-712: the owner, 2026-11-21: [feedback]."""
    run, folder = begin(monkeypatch, provider="anthropic", model="claude-opus-5-5", effort="high")
    monkeypatch.setattr(quiz_eval, "_spawn", children({"p1": "ok", "p2": "ok", "p3": "ok"}, []))
    asyncio.run(quiz_eval._run(folder))
    brief = quiz_eval.summary(quiz_eval.load(run["id"]))
    assert (brief["model"], brief["provider"], brief["effort"]) == ("claude-opus-5-5", "anthropic", "high")
    assert (brief["input_tokens"], brief["output_tokens"]) == (2700, 360)       # three problems of 900 in and 120 out
    listed = next(row for row in quiz_eval.runs() if row["id"] == run["id"])
    assert listed["input_tokens"] == 2700 and listed["effort"] == "high"


def test_a_problems_tokens_are_the_whole_turns_and_its_limit_is_the_sessions_own(tool, monkeypatch):
    class Engine:
        def __init__(self, **kwargs):
            self.backend = SimpleNamespace(messages=[], _text_recovered_calls=0, _ctx_fill=lambda: 9000, n_ctx=None,
                                           _window=lambda: 1000000)

        async def start(self):
            pass

        async def ask(self, text):
            yield Event(kind="assistant_done", data="It is done.")
            yield Event(kind="result", data={"is_error": False, "num_turns": 6,
                                             "usage": {"prompt_tokens": 11089, "completion_tokens": 40},      # the last request
                                             "stats": {"prompt_tokens": 58000, "completion_tokens": 373}})     # the whole turn

        async def stop(self, consolidate=True):
            pass
    import dream.core.engine as engine_module
    monkeypatch.setattr(engine_module, "Engine", Engine)
    run, folder = begin(monkeypatch, ids=["p1"], provider="anthropic", model="claude-opus-5-5")
    (folder / "kit" / "p1").mkdir(parents=True)
    for name in ("results", "sessions"):
        (folder / name).mkdir()
    (folder / "prompts.json").write_text(json.dumps({"p1": "Read TASK.md and do what it asks."}))
    asyncio.run(quiz_eval._problem(folder, "p1"))
    result = json.loads((folder / "results" / "p1.json").read_text())
    assert (result["input_tokens"], result["output_tokens"]) == (58000, 373)
    lines = quiz_eval.live(run["id"], 0)["events"]
    assert lines[0]["context"] == {"used": 9000, "window": 1000000}             # an account's session has a limit too


async def test_the_card_shows_each_runs_model_effort_and_usage(tool, monkeypatch):
    from playwright.async_api import async_playwright
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    from dream.local import machx
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    monkeypatch.setattr(machx, "served_model_id", lambda: "fixture-27b")
    for chosen in (dict(provider="anthropic", model="claude-opus-5-5", effort="high"), dict(provider="codex", model="gpt-6.2-sol")):
        run, folder = begin(monkeypatch, **chosen)
        monkeypatch.setattr(quiz_eval, "_spawn", children({"p1": "ok", "p3": "ok"}, []))
        await quiz_eval._run(folder)
        await asyncio.sleep(1.1)
    monkeypatch.setattr(quiz_eval, "_spawn", Recorded)
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture-27b", session_id="quiz-usage"))
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport={"width": 2554, "height": 1338})
            await page.goto(url.replace("/#", "/?companion=1#"))
            await page.locator("#dream-nav-nested").click()
            await page.locator("#nd-tab-evaluations").click()
            card = page.locator("#qz-card")
            await expect(card.locator(".qz-score .qz-meta")).to_contain_text("gpt-6.2-sol · took")
            await expect(card.locator(".qz-score .qz-meta")).to_contain_text("used 3K tokens in, 360 out")
            await expect(card.locator(".qz-score")).not_to_contain_text("last run")           # the other run was another model's
            rows = card.locator(".qz-run-row")
            await expect(rows.nth(1)).to_contain_text("claude-opus-5-5 at high effort · passed 2 of 3")
            await expect(rows.nth(1)).to_contain_text("used 3K tokens in, 360 out")
            await browser.close()
    finally:
        await server.stop()
