"""DREAM-702 (the owner, 2026-11-21: [feedback]). A finished worker's box is grey and
its number says how it went; the quiz checks each answer as its problem ends, so the colour is known at once."""
import asyncio
import json

from dream import quiz_eval
from test_quiz_eval_697 import Recorded, begin, children, tool  # noqa: F401  (tool is the fixture)


def lines(run):
    return [(row["p"], row["status"], row["text"]) for row in quiz_eval.live(run["id"], 0)["events"]]


def test_each_answer_is_checked_as_its_problem_ends_and_the_end_check_stands(tool, monkeypatch):
    run, folder = begin(monkeypatch, parallel=1)
    order = []
    real = quiz_eval._early_verdict
    monkeypatch.setattr(quiz_eval, "_early_verdict", lambda *a: order.append(("checked", a[1])) or real(*a))
    Plain = children({"p1": "ok", "p3": "ok"}, [])

    class Child(Plain):
        def __init__(self, command, **kwargs):
            order.append(("started", command[-1]))
            super().__init__(command, **kwargs)
    monkeypatch.setattr(quiz_eval, "_spawn", Child)
    asyncio.run(quiz_eval._run(folder))
    done = quiz_eval.load(run["id"])
    rows = {row["id"]: row for row in done["problems"]}
    assert [rows[i]["pass"] for i in ("p1", "p2", "p3")] == [True, False, True] and done["status"] == "done"
    assert [rows[i]["early_pass"] for i in ("p1", "p2", "p3")] == [True, False, True]
    mine = {ident: [row[1:] for row in lines(run) if row[0] == ident] for ident in ("p1", "p2", "p3")}
    assert [[s for s, _ in rows_] for rows_ in mine.values()] == [["running", "completed"], ["running", "failed"],
                                                                 ["running", "completed"]]          # each said once
    assert mine["p1"][1][1].startswith("Passed · ") and mine["p2"][1][1] == "Did not pass: solution.txt not written"
    assert sorted(order) == [("checked", "p1"), ("checked", "p2"), ("checked", "p3"),
                             ("started", "p1"), ("started", "p2"), ("started", "p3")]
    assert order.index(("started", "p2")) < order.index(("checked", "p2"))   # a check follows its own session


def test_a_check_at_the_end_that_disagrees_is_the_one_that_stands(tool, monkeypatch):
    run, folder = begin(monkeypatch, ids=["p1"])
    monkeypatch.setattr(quiz_eval, "_early_verdict", lambda *a: (False, "a flaky early check"))
    monkeypatch.setattr(quiz_eval, "_spawn", children({"p1": "ok"}, []))
    asyncio.run(quiz_eval._run(folder))
    row = quiz_eval.load(run["id"])["problems"][0]
    assert row["pass"] is True and row["early_pass"] is False and row["detail"] == "all checks passed"
    assert [(s, t) for _, s, t in lines(run)][1:] == [("failed", "Did not pass: a flaky early check"), ("completed", "Passed")]


def test_a_quiz_tool_that_cannot_check_one_answer_leaves_the_card_unchecked_not_green(tool, monkeypatch):
    run, folder = begin(monkeypatch, ids=["p1"])
    tool.write_text(tool.read_text().replace('elif cmd == "grade":', 'elif cmd == "never":'))   # an older quiz tool
    monkeypatch.setattr(quiz_eval, "_spawn", children({"p1": "ok"}, []))
    asyncio.run(quiz_eval._run(folder))
    said = lines(run)
    assert said[1][1] == "unknown" and said[1][2].endswith("waiting to be checked")     # yellow until it is checked
    assert said[2][1:] == ("completed", "Passed") and quiz_eval.load(run["id"])["problems"][0]["pass"] is True


def test_an_answer_never_written_is_a_fail_without_asking_and_the_file_names_come_from_the_tool(tool, monkeypatch):
    assert quiz_eval._answer_files(tool) == {"p1": "solution.txt", "p2": "solution.txt", "p3": "solution.txt"}
    assert quiz_eval._early_verdict(tool, "p1", tool.parent / "nowhere" / "solution.txt") == (False, "solution.txt not written")
    assert quiz_eval._early_verdict(tool, "p1", None) is None
    answer = tool.parent / "solution.txt"
    answer.write_text("ok")
    assert quiz_eval._early_verdict(tool, "p1", answer) == (True, "all checks passed")
    answer.write_text("no")
    assert quiz_eval._early_verdict(tool, "p1", answer) == (False, "solution.txt is missing or wrong")


async def test_the_numbered_boxes_say_how_each_worker_ended_in_a_real_browser(tool, monkeypatch):
    """Grey box; green number: finished well; red: failed; yellow: stopped, or finished and not checked yet. A worker
    still going keeps its solid green box. Every number keeps 4.5:1 on its box."""
    from playwright.async_api import async_playwright, expect
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    from dream.local import machx
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    monkeypatch.setattr(machx, "served_model_id", lambda: "fixture-27b")
    run, folder = begin(monkeypatch)
    record = json.loads((folder / "run.json").read_text())
    record.update(status="running", lanes=3)
    record["problems"][0].update(state="finished", seconds=40, tool_calls=3, **{"pass": True})
    record["problems"][1].update(state="finished", seconds=50, tool_calls=2, **{"pass": False})
    record["problems"][2].update(state="running", started_at=1)
    (folder / "run.json").write_text(json.dumps(record))
    for ident, status, text in (("p1", "completed", "Passed · 3 tool calls · 40 s"),
                                ("p2", "failed", "Did not pass: solution.txt is missing or wrong"),
                                ("p3", "running", "do the tests thing for p3"),
                                ("p4", "interrupted", "Stopped at the 30-minute limit"),
                                ("p5", "completed", "Finished · 1 tool calls · 9 s · waiting to be checked")):
        said = quiz_eval._Live(folder, ident)
        said.write(kind="status", status="running", text="started")
        if status != "running":
            said.write(kind="status", status=status, text=text)
        said.close()
    server = StudioServer(EventBus(), session=dict(provider="machx", model="fixture-27b", session_id="quiz-pips"))
    url = await server.start()
    grey = "rgb(80, 80, 80)"
    want = {"p1": ("nd-done", grey, "rgb(143, 240, 184)"), "p2": ("nd-failed", grey, "rgb(255, 179, 187)"),
            "p3": ("nd-working", "rgb(88, 201, 138)", "rgb(7, 7, 7)"), "p4": ("nd-stopped", grey, "rgb(242, 193, 78)"),
            "p5": ("nd-unknown", grey, "rgb(242, 193, 78)")}

    def contrast(a, b):
        def lum(c):
            parts = [int(x) / 255 for x in c[4:-1].split(",")]
            r, g, bl = [p / 12.92 if p <= 0.03928 else ((p + 0.055) / 1.055) ** 2.4 for p in parts]
            return 0.2126 * r + 0.7152 * g + 0.0722 * bl
        hi, lo = sorted((lum(a), lum(b)), reverse=True)
        return (hi + 0.05) / (lo + 0.05)
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport={"width": 2554, "height": 1338})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(url.replace("/#", "/?companion=1#"))
            await page.locator("#dream-nav-nested").click()
            for ident, (state, box, number) in want.items():
                pip = page.locator(f'.nd-pips .nd-pip[data-run-id="quiz-{run["id"]}-{ident}"]')
                await expect(pip).to_have_class(f"nd-pip {state}")
                await expect(pip).to_have_css("background-color", box)
                await expect(pip).to_have_css("color", number)
                assert contrast(box, number) >= 4.5, (ident, box, number)
                await pip.hover()                                               # hovered, it keeps saying it
                await expect(pip).to_have_css("color", number)
            ring = await page.locator(f'.nd-pips .nd-pip[data-run-id="quiz-{run["id"]}-p1"]').evaluate("e => getComputedStyle(e).boxShadow")
            assert "rgb(88, 201, 138)" in ring and "inset" in ring
            await expect(page.locator("#qz-chip")).to_have_text("Quiz 2 / 3 · 1 passed")
            await page.locator("#qz-chip").click()
            card = page.locator("#qz-card")
            await expect(card.locator(".qz-row-pass")).to_contain_text("p1 · passed")
            await expect(card.locator(".qz-row-fail")).to_contain_text("p2 · did not pass")
            assert errors == []
            await browser.close()
    finally:
        await server.stop()


def test_a_command_that_exits_with_an_error_is_not_a_failed_tool_call(tool, monkeypatch):
    """DREAM-703: the owner's third run called 29 results failed; 18 were test programs exiting non-zero."""
    from types import SimpleNamespace as Event
    made = [("c1", "run_bash", "(exit 1) — FAILED\ntest.cpp:41: error"), ("c2", "run_bash", "(exit 139) — no output."),
            ("c3", "str_replace_edit", "Invalid arguments for str_replace_edit: Invalid tool arguments at arguments: missing path"),
            ("c4", "read_file", "No file at /somewhere/TASK.md"), ("c5", "run_bash", "Invalid arguments for run_bash: missing command"),
            ("c6", "write_file", "[loop guard] Not executed: this exact call has already returned identical output")]

    class Engine:
        def __init__(self, **kwargs):
            self.backend = SimpleNamespace(messages=[], _text_recovered_calls=0)

        async def start(self):
            pass

        async def stop(self, consolidate=True):
            pass

        async def ask(self, text):
            for ident, name, content in made:
                yield Event(kind="tool_use", data={"id": ident, "name": name, "input": {}})
                yield Event(kind="tool_result", data={"id": ident, "content": content, "is_error": True})
            yield Event(kind="tool_use", data={"id": "c7", "name": "run_bash", "input": {}})
            yield Event(kind="tool_result", data={"id": "c7", "content": "all 9 tests passed", "is_error": False})
            yield Event(kind="assistant_done", data="It is done.")
            yield Event(kind="result", data={"is_error": False, "num_turns": 1, "usage": {}})
    from types import SimpleNamespace
    run, folder = begin(monkeypatch, ids=["p1"])
    (folder / "kit" / "p1").mkdir(parents=True)
    for name in ("results", "sessions"):
        (folder / name).mkdir()
    (folder / "prompts.json").write_text(json.dumps({"p1": "Read TASK.md and do what it asks."}))
    import dream.core.engine as engine_module
    monkeypatch.setattr(engine_module, "Engine", Engine)
    asyncio.run(quiz_eval._problem(folder, "p1"))
    result = json.loads((folder / "results" / "p1.json").read_text())
    assert (result["tool_calls"], result["nonzero_exits"], result["failed_tool_calls"], result["wrong_calls"]) == (7, 2, 4, 2)
