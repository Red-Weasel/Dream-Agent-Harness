"""DREAM-707 (the owner, 2026-11-21): each agent's row in the list is about twice as tall and shows its context used
of its own limit, what it is writing, its coloured state, and Pause and Stop; a quiz problem can be paused, resumed
and stopped by itself, and reports its context. Model-free."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
from playwright.async_api import expect

from dream import quiz_eval
from test_nested_controls import fake_control, result
from test_nested_drawer import lanes
from test_nested_view import _activity, open_nested, studio  # noqa: F401
from test_quiz_eval_697 import Recorded, begin, children, tool  # noqa: F401

SIZE = dict(width=2554, height=1338)
Event = SimpleNamespace


def say(s, run, kind, **fields):
    s.srv.bus.publish(_activity(run, "writer", kind, **fields))


def process_state(pid):
    with open(f"/proc/{pid}/stat") as handle:
        return handle.read().rsplit(")", 1)[1].split()[0]


async def until(check, seconds=10):
    for _ in range(int(seconds / 0.05)):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("it did not happen in time")


# --- the quiz runner ----------------------------------------------------------------------------------------------------


async def test_one_problem_is_shown_paused_and_stopped_and_the_quiz_goes_on(tool, monkeypatch):
    run, folder = begin(monkeypatch, parallel=1)
    Plain, made = children({"p2": "ok", "p3": "ok"}, []), []

    class Real:
        """A problem's session as a real process of its own, so the stop is a real signal."""
        def __init__(self, command, **kwargs):
            self.process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
            self.pid = self.process.pid
            made.append(self)

        def poll(self):
            return self.process.poll()

        def wait(self, timeout=None):
            return self.process.wait(timeout)
    monkeypatch.setattr(quiz_eval, "_spawn", lambda command, **kw: (Real if command[-1] == "p1" else Plain)(command, **kw))

    def row(ident="p1"):
        return next(r for r in quiz_eval.load(run["id"])["problems"] if r["id"] == ident)
    job = asyncio.create_task(quiz_eval._run(folder))
    marker = folder / "results" / "p1.paused"
    try:
        await until(lambda: made and row()["state"] == "running")
        pid = made[0].pid
        assert quiz_eval.control(run["id"], "p1", "pause") == {"id": run["id"], "problem": "p1", "action": "pause"}
        await asyncio.sleep(1.2)
        assert process_state(pid) != "T" and row()["state"] == "running"       # never frozen; not paused until it says so
        marker.write_text("paused\n")                                         # the session, waiting between requests
        await until(lambda: row()["state"] == "paused")
        assert quiz_eval.summary(quiz_eval.load(run["id"]))["finished"] == 0   # paused is not finished
        assert row("p2")["state"] == "waiting"                                 # it still holds its place
        quiz_eval.control(run["id"], "p1", "resume")
        marker.unlink()
        await until(lambda: row()["state"] == "running")
        quiz_eval.control(run["id"], "p1", "stop")
        await asyncio.wait_for(job, 30)
    finally:
        for child in made:
            if child.process.poll() is None:
                child.process.kill()
        if not job.done():
            job.cancel()
    assert made[0].process.poll() is not None
    done = quiz_eval.load(run["id"])
    rows = {r["id"]: r for r in done["problems"]}
    assert rows["p1"]["state"] == "stopped" and rows["p1"]["ended"] == "stopped_by_owner" and "pass" not in rows["p1"]
    assert rows["p2"]["pass"] is True and rows["p3"]["pass"] is True and done["status"] == "done"   # the quiz went on
    said = [(e["status"], e["text"]) for e in quiz_eval.live(run["id"], 0)["events"] if e["p"] == "p1"]
    assert [s for s, _ in said] == ["running", "interrupted"] and said[-1][1].startswith("Stopped by you")


def test_a_paused_problem_finishes_its_request_then_waits_before_the_next_one(tool, monkeypatch):
    """The engine's lane must be idle while a problem is paused: the session is never frozen mid-reply. It waits
    after a round's results and before the next request, says so, and its clock stops for the wait."""
    import time
    seen = {}

    class Pausing(Quiet):
        async def ask(self, text):
            yield Event(kind="tool_use", data={"id": "c1", "name": "read_file", "input": {"path": "TASK.md"}})
            seen["folder"].joinpath("control").mkdir(exist_ok=True)
            (seen["folder"] / "control" / "p1.pause").write_text("pause\n")     # the owner presses Pause mid-request
            yield Event(kind="tool_result", data={"id": "c1", "content": "the task", "is_error": False})
            seen["went_on"] = time.monotonic()                                  # the next request would go out here
            yield Event(kind="assistant_done", data="It is done.")
            yield Event(kind="result", data={"is_error": False, "num_turns": 1, "usage": {}})
    run, folder = one_problem(monkeypatch, Pausing, minutes=0.02)               # 1.2 seconds of work allowed
    seen["folder"] = folder

    async def owner():
        await until(lambda: (folder / "results" / "p1.paused").exists())       # it says it is waiting
        await asyncio.sleep(2.0)                                                # longer than its whole time limit
        seen["released"] = time.monotonic()
        (folder / "control" / "p1.pause").unlink()

    async def both():
        waiter = asyncio.create_task(owner())
        await asyncio.wait_for(quiz_eval._problem(folder, "p1"), 20)
        await waiter
    asyncio.run(both())
    result = json.loads((folder / "results" / "p1.json").read_text())
    assert result["ended"] == "finished"                                        # the wait did not use up its time
    assert seen["went_on"] >= seen["released"]                                  # nothing was sent while it was paused
    assert not (folder / "results" / "p1.paused").exists()
    rows = quiz_eval.live(run["id"], 0)["events"]
    assert [(r["kind"], r.get("status")) for r in rows] == [
        ("request", None), ("tool_use", None), ("tool_result", None), ("status", "paused"), ("status", "running"),
        ("request", None), ("response", None)]
    assert rows[3]["text"] == "Paused by you between requests. Its clock is stopped." and rows[4]["text"] == "Resumed by you."


def test_a_control_is_for_a_problem_that_is_running(tool, monkeypatch):
    run, folder = begin(monkeypatch)
    assert quiz_eval.control(run["id"], "nope", "stop") is None and quiz_eval.control("20200101-000000-abcdef", "p1", "stop") is None
    assert quiz_eval.control(run["id"], "../p1", "stop") is None
    with pytest.raises(ValueError, match="not running"):
        quiz_eval.control(run["id"], "p1", "pause")                    # still waiting
    record = json.loads((folder / "run.json").read_text())
    record["status"] = "running"
    record["problems"][0]["state"] = "running"
    (folder / "run.json").write_text(json.dumps(record))
    with pytest.raises(ValueError, match="started before"):
        quiz_eval.control(run["id"], "p1", "pause")                    # a run whose runner predates the controls
    record["controls"] = True
    (folder / "run.json").write_text(json.dumps(record))
    with pytest.raises(ValueError, match="not understood"):
        quiz_eval.control(run["id"], "p1", "dance")
    quiz_eval.control(run["id"], "p1", "pause")
    assert (folder / "control" / "p1.pause").exists()
    quiz_eval.control(run["id"], "p1", "resume")
    assert not (folder / "control" / "p1.pause").exists()
    assert not quiz_eval._signal_group(SimpleNamespace(pid=0), 0) and not quiz_eval._signal_group(SimpleNamespace(pid=1), 0)


def one_problem(monkeypatch, engine_class, **settings):
    run, folder = begin(monkeypatch, ids=["p1"])
    (folder / "kit" / "p1").mkdir(parents=True)
    for name in ("results", "sessions"):
        (folder / name).mkdir()
    (folder / "prompts.json").write_text(json.dumps({"p1": "Read TASK.md and do what it asks."}))
    record = json.loads((folder / "run.json").read_text())
    record["settings"].update(settings)
    (folder / "run.json").write_text(json.dumps(record))
    import dream.core.engine as engine_module
    monkeypatch.setattr(engine_module, "Engine", engine_class)
    return run, folder


class Quiet:
    backend = None

    def __init__(self, **kwargs):
        self.backend = self.backend or SimpleNamespace(messages=[{"role": "user", "content": "x"}], _text_recovered_calls=0)

    async def start(self):
        pass

    async def stop(self, consolidate=True):
        pass


def test_a_problem_reports_its_context_with_each_request(tool, monkeypatch):
    fill = iter([4800, 6100, 7000, 7400, 7800])

    class Working(Quiet):
        backend = SimpleNamespace(messages=[], _text_recovered_calls=0, _ctx_fill=lambda: next(fill), n_ctx=60000)

        async def ask(self, text):
            yield Event(kind="tool_use", data={"id": "c1", "name": "read_file", "input": {"path": "TASK.md"}})
            yield Event(kind="tool_result", data={"id": "c1", "content": "the task", "is_error": False})
            yield Event(kind="assistant_done", data="It is done.")
            yield Event(kind="result", data={"is_error": False, "num_turns": 1, "usage": {}})
    run, folder = one_problem(monkeypatch, Working)
    asyncio.run(quiz_eval._problem(folder, "p1"))
    rows = quiz_eval.live(run["id"], 0)["events"]
    assert [(r["kind"], r.get("context")) for r in rows if r["kind"] in ("request", "response")] == [
        ("request", {"used": 4800, "window": 60000}), ("request", {"used": 6100, "window": 60000}),
        ("response", {"used": 7000, "window": 60000})]
    Working.backend = SimpleNamespace(messages=[], _text_recovered_calls=0, _ctx_fill=lambda: 900, n_ctx=222222,
                                      _lane_ctx=lambda: 24576)             # several lanes: the lane's own limit
    assert quiz_eval._context(Working()) == {"context": {"used": 900, "window": 24576}}
    assert quiz_eval._context(Quiet()) == {} and quiz_eval._context(None) == {}
    # DREAM-708: when the engine says which lane served the request and what it holds, that is the limit shown
    Working.backend._served_lane = {"lane": 0, "ctx": 222222}
    assert quiz_eval._context(Working()) == {"context": {"used": 900, "window": 222222}}
    for nothing in (None, {}, {"ctx": 0}, {"ctx": "big"}, {"ctx": True}, "lane 0"):
        Working.backend._served_lane = nothing
        assert quiz_eval._context(Working()) == {"context": {"used": 900, "window": 24576}}, nothing
    from pathlib import Path
    import dream.core.backends.openai_compat as compat
    source = Path(compat.__file__).read_text()
    assert 'served = usage.get("ie")' in source and "self._served_lane = served if isinstance(served, dict) else None" in source


def test_the_time_limit_counts_working_time_and_keeps_the_conversation(tool, monkeypatch):
    class Slow(Quiet):
        async def ask(self, text):
            yield Event(kind="text_delta", data="Still thinking about it")
            await asyncio.sleep(60)
    run, folder = one_problem(monkeypatch, Slow, minutes=0.02)              # 1.2 seconds of work allowed
    asyncio.run(asyncio.wait_for(quiz_eval._problem(folder, "p1"), 15))
    result = json.loads((folder / "results" / "p1.json").read_text())
    saved = json.loads((folder / "sessions" / "p1.json").read_text())
    assert result["ended"] == "time_limit" and saved["unfinished_reply"]["text"] == "Still thinking about it"


def test_the_route_controls_one_problem(tool, monkeypatch):
    from starlette.testclient import TestClient
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    run, folder = begin(monkeypatch)
    record = json.loads((folder / "run.json").read_text())
    record.update(status="running", controls=True)
    record["problems"][1]["state"] = "running"
    (folder / "run.json").write_text(json.dumps(record))
    srv = StudioServer(EventBus())
    token = {"X-Dream-Token": srv.token}
    with TestClient(srv.app, base_url="http://127.0.0.1") as client:
        body = {"action": "problem", "id": run["id"], "problem": "p2", "do": "stop"}
        assert client.post("/api/quiz", json=body).status_code == 401
        assert client.post("/api/quiz", headers=token, json=body).status_code == 200
        assert (folder / "control" / "p2.stop").exists()
        assert client.post("/api/quiz", headers=token, json={**body, "problem": "p9"}).status_code == 404
        refused = client.post("/api/quiz", headers=token, json={**body, "problem": "p1"})
        assert refused.status_code == 400 and refused.json() == {"error": "That problem is not running."}


# --- the list ---------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_row_shows_context_live_text_state_and_working_controls(studio):
    async with studio(**SIZE) as s:
        page = await open_nested(s)
        lanes(s, 4, {"r-4": "completed"})
        say(s, "r-5", "status", status="running", text="Subagent started.")
        panel, row = page.locator("#nd-drawer"), page.locator('.nd-item[data-run-id="r-2"]')
        await expect(row.locator(".nd-cnum")).to_have_text("2,048 / 32,768 · 6%")     # its own context, of its own limit
        assert await row.locator(".nd-cbar i").evaluate("e => e.style.width") == "6%"
        await expect(row.locator(".nd-lctx .nd-md")).to_have_text("fixture-27b")
        await expect(row.locator(".nd-lhead")).to_have_text("Subagent started.")
        await expect(row.locator(".nd-l2")).to_have_text("Report on shelf 2.")
        await expect(row.locator(".nd-state")).to_have_text("Waiting for the model")
        await expect(page.locator('.nd-item[data-run-id="r-5"] .nd-cnum')).to_have_text("context not reported yet")
        size, width = await row.bounding_box(), (await panel.bounding_box())["width"]
        assert size["height"] >= 104 and 500 <= width <= 560                          # about twice 56; a little wider than 460
        # what it writes shows as it comes, and the row and its buttons are the same elements afterwards
        await row.evaluate("e => { e.dataset.mark = 'kept'; e.querySelector('[data-ctl=agent_stop]').dataset.mark = 'kept'; }")
        say(s, "r-2", "request", status="awaiting_response", request_index=2, model="fixture-27b",
            context={"used": 30000, "window": 32768})
        say(s, "r-2", "text_delta", request_index=2, text="Now comparing the two shelves side by side.")
        await expect(row.locator(".nd-l2")).to_have_text("Now comparing the two shelves side by side.")
        await expect(row.locator(".nd-state")).to_have_text("Writing")
        await expect(row.locator(".nd-cnum")).to_have_text("30,000 / 32,768 · 92%")
        await expect(row.locator(".nd-cbar")).to_have_class("nd-cbar nd-hot")
        assert await row.get_attribute("data-mark") == "kept"
        assert await row.locator("[data-ctl=agent_stop]").get_attribute("data-mark") == "kept"
        # Stop on a row stops that worker and does not change which worker the feed shows
        bodies = []

        async def respond(body):
            return 200, {"ok": True, "result": result(body["run_id"], "stopping")}
        await fake_control(s, bodies, respond)
        feed = page.locator(".nd-win[data-run-id]")
        await expect(feed).to_have_attribute("data-run-id", "r-1")
        await row.locator("[data-ctl=agent_stop]").click()
        await expect(row.locator(".nd-state")).to_have_text("Stopping")
        assert bodies == [{"action": "agent_stop", "run_id": "r-2"}]
        await expect(feed).to_have_attribute("data-run-id", "r-1")
        await page.locator('.nd-item[data-run-id="r-3"] [data-ctl=agent_pause]').click()
        assert bodies[-1] == {"action": "agent_pause", "run_id": "r-3"}
        await expect(page.locator('.nd-item[data-run-id="r-4"] [data-ctl=agent_stop]')).to_be_disabled()   # it has finished
        # the keyboard chooses a row too, and thinking in the feed opens
        await page.locator('.nd-item[data-run-id="r-3"]').focus()
        await s.page.keyboard.press("Enter")
        await expect(feed).to_have_attribute("data-run-id", "r-3")
        think = feed.locator("details.nd-think").first
        await expect(think.locator(".nd-full")).to_be_hidden()
        await think.locator("summary").click()
        await expect(think.locator(".nd-full")).to_have_text("Reading shelf 3.")
        assert await s.page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")


@pytest.mark.asyncio
async def test_a_quiz_problem_is_paused_and_stopped_from_its_row(tool, monkeypatch):
    from playwright.async_api import async_playwright
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    from dream.local import machx
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    monkeypatch.setattr(machx, "served_model_id", lambda: "fixture-27b")
    run, folder = begin(monkeypatch)
    record = json.loads((folder / "run.json").read_text())
    record.update(status="running", lanes=1, controls=True)
    record["problems"][0].update(state="running", started="01:07:08", started_at=1)
    (folder / "run.json").write_text(json.dumps(record))
    said = quiz_eval._Live(folder, "p1")
    said.write(kind="status", status="running", text="do the implement thing for p1")
    said.write(kind="request", request_index=1, context={"used": 5800, "window": 60000})
    said.write(kind="text_delta", request_index=1, text="Reading the task.")
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture-27b", session_id="quiz-rows"))
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport=SIZE)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await page.locator("#dream-nav-nested").click()
            row = page.locator(f'.nd-item[data-run-id="quiz-{run["id"]}-p1"]')
            await expect(row.locator(".nd-cnum")).to_have_text("5,800 / 60,000 · 10%")       # the problem's own context
            await expect(row.locator(".nd-l2")).to_have_text("Reading the task.")
            await row.locator("[data-ctl=agent_pause]").click()
            await expect(row.locator(".nd-state")).to_have_text("Pausing")
            assert (folder / "control" / "p1.pause").exists()
            said.write(kind="status", status="paused", text="Paused by you between requests. Its clock is stopped.")   # the session's word
            await expect(row.locator(".nd-state")).to_have_text("Paused")
            await expect(row.locator(".nd-lhead")).to_have_text("Paused by you between requests. Its clock is stopped.")
            await row.locator("[data-ctl=agent_resume]").click()
            await until(lambda: not (folder / "control" / "p1.pause").exists())
            said.write(kind="status", status="running", text="Resumed by you.")
            await expect(row.locator(".nd-state")).to_have_text("Writing")
            await row.locator("[data-ctl=agent_stop]").click()
            await expect(row.locator(".nd-state")).to_have_text("Stopping")
            assert (folder / "control" / "p1.stop").exists()
            feed = page.locator(f'.nd-win[data-run-id="quiz-{run["id"]}-p1"]')
            assert await feed.locator("textarea").get_attribute("placeholder") == "Read-only"   # it still takes no messages
            assert "takes no messages" in await feed.locator(".nd-say-note").inner_text()
            assert errors == []
            await browser.close()
    finally:
        said.close()
        await server.stop()
