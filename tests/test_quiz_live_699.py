"""DREAM-699 (the owner, 2026-11-21, with a screenshot of his first real quiz run showing one line and an empty bar:
[feedback]). Each quiz
problem says what it is doing as it does it; the page puts that on the agent cards, live; a session that is cut off
keeps its conversation; a stopped run scores only what ran. Model-free: stand-in sessions and a stand-in engine."""
import asyncio
import json
import os
import signal
from pathlib import Path
from types import SimpleNamespace

from dream import quiz_eval
from test_quiz_eval_697 import Recorded, begin, children, settings, tool  # noqa: F401  (tool is the fixture)

Event = SimpleNamespace


def one_problem(monkeypatch, engine_class):
    run, folder = begin(monkeypatch, ids=["p1"])
    (folder / "kit" / "p1").mkdir(parents=True)
    for name in ("results", "sessions"):
        (folder / name).mkdir()
    (folder / "prompts.json").write_text(json.dumps({"p1": "Read TASK.md and do what it asks."}))
    import dream.core.engine as engine_module
    monkeypatch.setattr(engine_module, "Engine", engine_class)
    return run, folder


class Quiet:
    def __init__(self, **kwargs):
        self.backend = SimpleNamespace(messages=[{"role": "user", "content": "Read TASK.md"}], _text_recovered_calls=0)

    async def start(self):
        pass

    async def stop(self, consolidate=True):
        pass


def test_each_problem_says_what_it_is_doing_as_it_does_it(tool, monkeypatch):
    class Working(Quiet):
        async def ask(self, text):
            for piece in ("I should ", "read the task ", "first."):
                yield Event(kind="thinking_delta", data=piece)
            yield Event(kind="text_delta", data="Reading it now.")
            yield Event(kind="tool_use", data={"id": "c1", "name": "write_file",
                                               "input": {"path": "solution.txt", "content": "x" * 9000}})
            yield Event(kind="tool_result", data={"id": "c1", "content": "wrote 9000 bytes", "is_error": False})
            yield Event(kind="assistant_done", data="")
            yield Event(kind="text_delta", data="It is done.")
            yield Event(kind="assistant_done", data="It is done.")
            yield Event(kind="result", data={"is_error": False, "num_turns": 2, "usage": {}})
    run, folder = one_problem(monkeypatch, Working)
    asyncio.run(quiz_eval._problem(folder, "p1"))
    seen = quiz_eval.live(run["id"], 0)
    rows = seen["events"]
    assert {row["p"] for row in rows} == {"p1"} and all(isinstance(row["at"], int) for row in rows)
    assert [row["kind"] for row in rows] == ["request", "thinking_delta", "text_delta", "tool_use", "tool_result", "request",
                                             "response", "text_delta", "response"]
    assert rows[1]["text"] == "I should read the task first." and rows[2]["text"] == "Reading it now."   # gathered, in order
    call = rows[3]["data"]
    assert call["id"] == "c1" and call["name"] == "write_file" and call["input"]["path"] == "solution.txt"
    assert call["input"]["content"].endswith("[Display truncated]") and len(call["input"]["content"]) < 2100   # shown cut, kept whole in the session
    assert rows[4]["data"] == {"id": "c1", "is_error": False, "content": "wrote 9000 bytes"}
    assert [row["request_index"] for row in rows] == [1, 1, 1, 1, 1, 1, 1, 2, 2]
    again = quiz_eval.live(run["id"], seen["next"])
    assert again["events"] == [] and again["next"] == seen["next"] and seen["model"] == "fixture-model"
    with open(folder / quiz_eval.LIVE_FILE, "ab") as handle:                     # a line still being written is not read
        handle.write(b'{"p": "p1", "kind": "text_delta", "text": "half')
    assert quiz_eval.live(run["id"], seen["next"])["events"] == []
    assert quiz_eval.live(run["id"], 10 ** 9)["next"] == seen["next"]            # a position from another file: from the start
    assert quiz_eval.live("20200101-000000-abcdef") is None and quiz_eval.live("../../etc") is None


def test_a_session_cut_off_by_stop_keeps_its_conversation_and_the_reply_it_was_in(tool, monkeypatch):
    class Cut(Quiet):
        async def ask(self, text):
            yield Event(kind="thinking_delta", data="Thinking about the queue's lock ")
            yield Event(kind="text_delta", data="I will start with")
            assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL      # the session takes the signal itself
            os.kill(os.getpid(), signal.SIGTERM)                               # Stop, as the runner sends it
            await asyncio.sleep(30)
    run, folder = one_problem(monkeypatch, Cut)
    asyncio.run(asyncio.wait_for(quiz_eval._problem(folder, "p1"), 10))
    result = json.loads((folder / "results" / "p1.json").read_text())
    saved = json.loads((folder / "sessions" / "p1.json").read_text())
    assert result["ended"] == "stopped" and result["error"] == ""
    assert saved["messages"] == [{"role": "user", "content": "Read TASK.md"}]
    assert saved["unfinished_reply"] == {"thinking": "Thinking about the queue's lock ", "text": "I will start with"}
    kinds = [row["kind"] for row in quiz_eval.live(run["id"], 0)["events"]]
    assert kinds == ["request", "thinking_delta", "text_delta"]                 # what it had said was already on the cards


def test_a_stopped_run_scores_only_what_ran_and_the_rest_is_not_run(tool, monkeypatch):
    run, folder = begin(monkeypatch, parallel=1)
    Plain = children({"p1": "ok"}, [])

    class Child(Plain):
        def __init__(self, command, **kwargs):
            super().__init__(command, **kwargs)
            if command[-1] == "p2":
                (folder / "stop").write_text("stop\n")                           # the owner presses Stop during p2
    monkeypatch.setattr(quiz_eval, "_spawn", Child)
    asyncio.run(quiz_eval._run(folder))
    done = quiz_eval.load(run["id"])
    rows = {row["id"]: row for row in done["problems"]}
    assert done["status"] == "stopped" and done["message"] == "Stopped after 1 of 3 problems finished. Only those are scored."
    assert rows["p1"]["state"] == "finished" and rows["p1"]["pass"] is True
    assert rows["p2"]["state"] == "stopped" and "pass" not in rows["p2"] and rows["p2"]["started_at"] > 0
    assert rows["p3"]["state"] == "stopped" and "pass" not in rows["p3"] and "started_at" not in rows["p3"]
    brief = quiz_eval.summary(done)
    assert (brief["passed"], brief["ran"], brief["of"]) == (1, 1, 3)
    said = [(row["p"], row["status"], row["text"]) for row in quiz_eval.live(run["id"], 0)["events"]]
    assert said[0] == ("p1", "running", "do the implement thing for p1")
    mine = {ident: [row[1:] for row in said if row[0] == ident] for ident in ("p1", "p2", "p3")}
    assert mine["p1"][1][0] == "completed" and mine["p1"][1][1].startswith("Passed · 3 tool calls")   # checked as it ended
    assert mine["p2"][0] == ("running", "do the fix thing for p2") and mine["p2"][1][0] == "interrupted"
    assert len(mine["p1"]) == 2 and len(mine["p2"]) == 2 and mine["p3"] == []   # nothing said twice, nothing of one never started
    assert done["lanes"] == 1


def test_a_whole_run_says_passed_or_not_on_each_card(tool, monkeypatch):
    run, folder = begin(monkeypatch)
    monkeypatch.setattr(quiz_eval, "_spawn", children({"p1": "ok", "p3": "ok"}, []))
    asyncio.run(quiz_eval._run(folder))
    last = {}
    for row in quiz_eval.live(run["id"], 0)["events"]:
        last[row["p"]] = (row["status"], row["text"])
    assert {ident: status for ident, (status, _) in last.items()} == {"p1": "completed", "p3": "completed", "p2": "failed"}
    assert last["p1"][1].startswith("Passed · 3 tool calls") and last["p2"][1] == "Did not pass: solution.txt not written"
    assert quiz_eval.load(run["id"])["message"] == ""


def test_the_status_says_how_many_problems_the_served_model_takes_at_once(tool, monkeypatch):
    from dream.local import machx
    monkeypatch.setattr(machx, "served_model_id", lambda: "fixture-27b")
    asked = []
    monkeypatch.setattr(quiz_eval, "_served_lanes", lambda: asked.append(1) or 1)
    listed, real = [], quiz_eval.problems
    monkeypatch.setattr(quiz_eval, "problems", lambda tool=None: listed.append(1) or real(tool))
    first = quiz_eval.status()
    assert first["lanes"] == 1 and len(first["problems"]) == 3
    assert quiz_eval.status()["lanes"] == 1 and len(asked) == 1                  # not asked again on every look
    assert len(quiz_eval.status()["problems"]) == 3 and len(listed) == 1         # nor is the quiz listed again each time
    begin(monkeypatch)
    assert quiz_eval.status()["lanes"] is None                                   # a run going says its own


def test_the_route_gives_the_live_lines(tool, monkeypatch):
    from starlette.testclient import TestClient
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    run, folder = begin(monkeypatch)
    live = quiz_eval._Live(folder, "p1")
    live.write(kind="status", status="running", text="do it")
    live.close()
    srv = StudioServer(EventBus())
    token = {"X-Dream-Token": srv.token}
    with TestClient(srv.app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/quiz?live=" + run["id"]).status_code == 401
        got = client.get(f"/api/quiz?live={run['id']}&after=0", headers=token).json()
        assert [row["text"] for row in got["events"]] == ["do it"] and got["next"] > 0 and got["run"] == run["id"]
        assert client.get(f"/api/quiz?live={run['id']}&after={got['next']}", headers=token).json()["events"] == []
        assert client.get("/api/quiz?live=20200101-000000-abcdef", headers=token).status_code == 404


async def test_the_work_shows_on_the_agent_cards_live_in_a_real_browser(tool, monkeypatch):
    """At the owner's window size: a quiz problem is a card among the agent cards with its thinking, its words and its
    tool calls as they are written; it cannot be paused, stopped or messaged from there; the quiz's place in the bar
    leads back to its score; a stopped run reads as stopped."""
    from playwright.async_api import async_playwright, expect
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    from dream.local import machx
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    monkeypatch.setattr(machx, "served_model_id", lambda: "fixture-27b")
    monkeypatch.setattr(quiz_eval, "_served_lanes", lambda: 1)
    run, folder = begin(monkeypatch)                                             # its runner is this process: alive
    record = json.loads((folder / "run.json").read_text())
    record.update(status="running", lanes=1)
    record["problems"][0].update(state="running", started="01:07:08", started_at=1)
    (folder / "run.json").write_text(json.dumps(record))
    said = quiz_eval._Live(folder, "p1")
    said.write(kind="status", status="running", text="do the implement thing for p1")
    said.write(kind="request", request_index=1)
    said.write(kind="thinking_delta", request_index=1, text="A bounded queue needs a lock and two conditions.")
    said.write(kind="text_delta", request_index=1, text="I will write the header first.")
    said.write(kind="tool_use", request_index=1, data={"id": "c1", "name": "write_file", "input": {"path": "solution.txt"}})
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture-27b", session_id="quiz-live"))
    url = await server.start()
    lane = f'quiz-{run["id"]}-p1'
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport={"width": 2554, "height": 1338})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await page.locator("#dream-nav-nested").click()                      # Lucid Dream: the run going is picked up
            window = page.locator(f'.nd-win[data-run-id="{lane}"]')
            await expect(window).to_be_visible()
            await expect(window.locator(".nd-nm")).to_have_text("p1")
            await expect(window.locator(".nd-state")).to_have_text("Editing")           # DREAM-704: what it is doing
            await expect(window.locator(".nd-state")).to_have_attribute("title", "Working")
            await expect(window.locator(".nd-headline")).to_have_text("do the implement thing for p1")
            await expect(window.locator(".nd-stream")).to_have_text("I will write the header first.")
            await expect(window.locator(".nd-tool")).to_contain_text("write_file")
            await expect(window.locator(".nd-think")).to_contain_text("A bounded queue needs a lock")
            for button in await window.locator(".nd-ctl").all():                 # DREAM-707: its own Pause and Stop work
                assert await button.is_enabled()
            assert await window.locator("textarea").get_attribute("placeholder") == "Read-only"
            chip = page.locator("#qz-chip")
            await expect(chip).to_have_text("Quiz 0 / 3")
            said.write(kind="tool_result", request_index=1, data={"id": "c1", "content": "wrote 40 bytes", "is_error": False})
            said.write(kind="text_delta", request_index=1, text=" Now the tests.")   # written while the page watches
            await expect(window.locator(".nd-stream")).to_have_text("I will write the header first. Now the tests.")
            await expect(window.locator(".nd-tool")).to_contain_text("Returned")
            await chip.click()                                                    # back to the quiz: what is working, how long
            card = page.locator("#qz-card")
            await expect(card.locator(".qz-progress")).to_contain_text("Problem 1 of 3 · one at a time")
            await expect(card.locator(".qz-going")).to_contain_text("p1 · working")
            await card.locator("#qz-watch").click()
            await expect(page.locator("#nd-tab-agents")).to_have_attribute("aria-selected", "true")
            # The run is stopped with p1 checked and the others never run.
            said.write(kind="status", status="completed", text="Finished · 1 tool calls · 40 s · waiting to be checked")
            said.write(kind="status", status="completed", text="Passed")
            said.close()
            record.update(status="stopped", message="Stopped after 1 of 3 problems finished. Only those are scored.")
            record["problems"][0].update(state="finished", seconds=40, tool_calls=1, **{"pass": True})
            for row in record["problems"][1:]:
                row["state"] = "stopped"
            (folder / "run.json").write_text(json.dumps(record))
            await expect(window.locator(".nd-headline")).to_have_text("Passed")
            await expect(window.locator(".nd-state")).to_contain_text("Done")
            pip = page.locator(f'.nd-pips .nd-pip[data-run-id="{lane}"]')            # DREAM-702: grey box, green number
            await expect(pip).to_have_css("background-color", "rgb(80, 80, 80)")
            await expect(pip).to_have_css("color", "rgb(143, 240, 184)")
            await expect(chip).to_be_hidden()
            assert await page.locator(".nd-handoff").count() == 0                # it handed nothing to the orchestrator
            await page.locator("#nd-tab-evaluations").click()
            await expect(card.locator(".qz-score strong")).to_have_text("Passed 1 of the 1 that finished")
            await expect(card.locator(".qz-score")).to_contain_text("Stopped after 1 of 3 problems finished.")
            await expect(card.locator(".qz-area").first).to_contain_text("not run")            # debugging: p2 never ran
            await expect(card.locator(".qz-area").nth(1)).to_contain_text("1 of 1 · 1 not run")
            await card.get_by_text("Each problem").click()
            await expect(card.locator(".qz-problem").nth(1)).to_contain_text("– p2 · not run")
            await expect(card.locator(".qz-hint")).to_contain_text("serving one request at a time")   # said before Run
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1") and errors == []
            await browser.close()
    finally:
        await server.stop()
