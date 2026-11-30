"""Work a connected app does in the background (the MCP Tasks extension, DREAM-793): the logic on its own.

Owner, 2026-11-28: a long job at an app must not hold a turn hostage. What must hold here:

- a call answered with a task ends with the task's result when that comes quickly, else with a ticket the model
  can wait on, look at and stop; Dream goes on looking at the app's pace and never ends a task itself;
- the result, when it comes, is the tool's own result, checked and worded as any call's;
- a task that failed, expired or whose app went away is said to be that, never left looking as if it runs;
- the app's question inside a task reaches the owner by the same rules as in a call, and the app is given only an
  answer that fits what it asked."""
import asyncio

import mcp.types as types
import pytest

from dream import mcp_tasks
from dream.mcp_tasks import AppTasks, CreateTaskResult

FORM = {"type": "object", "required": ["account"],
        "properties": {"account": {"type": "string", "enum": ["personal", "work"]}}}


class App:
    """A stand-in for the app's side of `tasks/*`: `states` is what successive looks see."""

    def __init__(self, states):
        self.states, self.sent, self.looks = list(states), [], 0

    async def send(self, method, params):
        self.sent.append((method, dict(params)))
        if method == "tasks/get":
            self.looks += 1
            state = self.states[min(self.looks - 1, len(self.states) - 1)]
            if isinstance(state, Exception):
                raise state
            return {"taskId": params["taskId"], "resultType": "complete", **state}
        return {"resultType": "complete"}


def created(**changes):
    return CreateTaskResult.model_validate({"resultType": "task", "taskId": "task-1", "status": "working",
                                            "pollIntervalMs": 1, **changes})


def done(text="42"):
    return {"status": "completed", "result": {"content": [{"type": "text", "text": text}]}}


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(mcp_tasks, "MIN_POLL_S", 0.01)
    monkeypatch.setattr(mcp_tasks, "INLINE_WAIT_S", 0.15)
    monkeypatch.setattr(mcp_tasks, "WAIT_S", 0.3)


def said(result):
    if isinstance(result, dict):
        return result["content"][0]["text"]
    return result.content[0].text


@pytest.mark.asyncio
async def test_a_task_that_finishes_quickly_is_just_the_calls_result():
    app, tasks = App([{"status": "working"}, done()]), AppTasks()
    result = await tasks.adopt("docs", "docs__sum", "sum", created(), app.send)
    assert isinstance(result, types.CallToolResult) and said(result) == "42" and not result.is_error
    assert tasks.running() == [] and [m for m, _ in app.sent] == ["tasks/get", "tasks/get"]
    await tasks.close()


@pytest.mark.asyncio
async def test_a_long_task_ends_the_call_with_a_ticket_and_is_fetched_later():
    app, tasks = App([{"status": "working", "statusMessage": "rendering\nframe 3"}] * 40 + [done("rendered")]), AppTasks()
    checked = []

    async def validate(remote, result):
        checked.append(remote)
    tasks.validators["docs"] = validate
    tasks.renderers[("docs", "render")] = lambda result: {"content": [{"type": "text", "text": "R:" + result.content[0].text}], "is_error": False}
    ticket = await tasks.adopt("docs", "docs__render", "render", created(), app.send)
    assert not ticket.is_error
    text = said(ticket)
    assert text.startswith("Background task t1 (docs__render, app 'docs') is still running at the app")
    assert "It has NOT finished" in text and "Do not call the tool again" in text
    assert 'app_continue(id="t1")' in text and 'app_continue(id="t1", stop=true)' in text
    assert 'The app says: "rendering frame 3"' in text, "the app's words, on one line"
    task = tasks.get("T1")
    assert task is not None and tasks.running() == [task]
    still = await tasks.wait(task, 0.05)
    assert "is still running" in said(still) and not still["is_error"]
    finished = await tasks.wait(task, 5)
    assert finished == {"content": [{"type": "text", "text": "R:rendered"}], "is_error": False}, "worded by the tool's own renderer"
    assert checked == ["render"], "and checked against the tool's output schema"
    assert tasks.running() == []
    await tasks.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("states, word, why", [
    ([{"status": "failed", "error": {"code": -32603, "message": "disk full"}}], "failed", "code -32603: disk full"),
    ([__import__("mcp").MCPError(types.INVALID_PARAMS, "Unknown task")], "is gone", "no longer knows this task"),
    ([{"status": "cancelled"}], "was cancelled", ""),
])
async def test_a_task_that_ended_badly_is_said_to_have(states, word, why):
    app, tasks = App(states), AppTasks()
    result = await tasks.adopt("docs", "docs__x", "x", created(), app.send)
    assert word in said(result) and why in said(result)
    assert result.is_error is (word != "was cancelled")
    assert tasks.running() == []
    await tasks.close()


@pytest.mark.asyncio
async def test_an_app_that_stops_answering_is_lost_not_left_running(monkeypatch):
    monkeypatch.setattr(mcp_tasks, "MAX_FAILED_LOOKS", 3)
    monkeypatch.setattr(mcp_tasks, "LOST_AFTER_S", 0.05)     # failed looks for this long, not just this many
    app, tasks = App([RuntimeError("network")]), AppTasks()
    result = await tasks.adopt("docs", "docs__x", "x", created(), app.send)
    task = tasks.get("t1")
    await tasks.wait(task, 2)
    assert task.status == "lost" and "stopped answering" in said(tasks.render(task))
    assert "Whether it took effect is not known" in said(tasks.render(task))
    assert app.looks >= 3
    await tasks.close()
    assert isinstance(result, types.CallToolResult)


@pytest.mark.asyncio
async def test_a_result_that_fails_its_schema_is_a_failed_task_not_a_result():
    app, tasks = App([done()]), AppTasks()

    async def validate(remote, result):
        raise RuntimeError("MCP tool omitted required structured output.")
    tasks.validators["docs"] = validate
    result = await tasks.adopt("docs", "docs__x", "x", created(), app.send)
    assert result.is_error and "failed: MCP tool omitted required structured output" in said(result)
    await tasks.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [None, "hung", {"resultType": "complete"}, {"status": "cancelled", "taskId": "other"}])
async def test_unconfirmed_stop_keeps_polling_through_completion(reply, monkeypatch):
    monkeypatch.setattr(mcp_tasks, "CANCEL_TIMEOUT_S", 0.02)
    class Refusing(App):
        async def send(self, method, params):
            result = await super().send(method, params)
            if method == "tasks/cancel":
                if reply == "hung":
                    await asyncio.Event().wait()  # the actual cancel deadline must not settle the task
                if reply is None:
                    raise RuntimeError("disconnected")
                return reply
            return result

    app, tasks = Refusing([{"status": "working"}]), AppTasks()
    await tasks.adopt("docs", "docs__x", "x", created(), app.send)
    task = tasks.get("t1")
    assert "stop not confirmed" in said(await tasks.cancel(task, app.send))
    assert "stop not confirmed" in said(await tasks.cancel(task, app.send))
    assert not task.over and app.sent.count(("tasks/cancel", {"taskId": "task-1"})) == 1
    app.states = [done()]
    assert said(await tasks.wait(task, 1)) == "42"
    assert all(method.startswith("tasks/") for method, _ in app.sent)
    await tasks.close()


@pytest.mark.asyncio
async def test_late_cancel_reply_does_not_overwrite_completion():
    waiting, release = asyncio.Event(), asyncio.Event()

    class Racing(App):
        async def send(self, method, params):
            if method == "tasks/cancel":
                waiting.set()
                await release.wait()
                return {"status": "cancelled", "taskId": params["taskId"]}
            return await super().send(method, params)

    app, tasks = Racing([{"status": "working"}]), AppTasks()
    await tasks.adopt("docs", "docs__x", "x", created(), app.send)
    task = tasks.get("t1")
    stopping = asyncio.create_task(tasks.cancel(task, app.send))
    await waiting.wait()
    app.states = [done()]
    assert said(await tasks.wait(task, 1)) == "42"
    release.set()
    assert said(await stopping) == "42" and task.status == "completed"
    await tasks.close()


@pytest.mark.asyncio
async def test_a_form_inside_a_task_is_put_to_the_owner_and_only_a_fitting_answer_is_sent():
    asking = {"status": "input_required", "inputRequests": {"which": {
        "method": "elicitation/create", "params": {"message": "Which account?", "requestedSchema": FORM}}}}
    app, tasks, confirmed = App([asking] * 400), AppTasks(), []

    async def confirm(name, asked, contents):
        confirmed.append((name, [question.message for question in asked], contents))
        return decision[0]
    decision = [None]
    tasks.confirm = confirm
    ticket = await tasks.adopt("docs", "docs__sync", "sync", created(), app.send)
    text = said(ticket)
    assert text.startswith("The connected app 'docs' needs something from the owner before its background task t1 (`docs__sync`) can go on.")
    assert "It asks: Which account?" in text
    assert 'app_continue(id="t1", answers={field: value, ...})' in text
    assert 'app_continue(id="t1", decline=true)' in text
    task = tasks.get("t1")
    wrong = await tasks.answer(task, app.send, {"account": "school"}, False)
    assert wrong["is_error"] and "Nothing was given to the app" in said(wrong)
    assert not [1 for method, _ in app.sent if method == "tasks/update"] and confirmed == []
    for decision[0], why in ((None, "nobody can be asked in this run"), (False, "he did not confirm it")):
        held = await tasks.answer(task, app.send, {"account": "work"}, False)
        assert held["is_error"] and why in said(held) and "Nothing was given to the app" in said(held)
    assert not [1 for method, _ in app.sent if method == "tasks/update"], "the model cannot answer for him"
    assert confirmed[-1] == ("docs", ["Which account?"], [{"account": "work"}]), "he is shown the exact values"
    decision[0] = True
    app.states = [{"status": "working"}, done("synced")]
    app.looks = 0
    right = await tasks.answer(task, app.send, {"account": "work"}, False)
    assert ("tasks/update", {"taskId": "task-1", "inputResponses": {
        "which": {"action": "accept", "content": {"account": "work"}}}}) in app.sent
    assert said(right) == "synced" or "still running" in said(right)
    assert said(await tasks.wait(task, 5)) == "synced"
    await tasks.close()


@pytest.mark.asyncio
async def test_two_questions_of_the_same_shape_are_each_answered_under_their_own_key():
    """Found by the gate: both are one yes/no field. The owner's yes to "Keep a backup copy first?" was sent
    under the key of "Erase the whole remote drive?"."""
    yes_no = {"type": "object", "required": ["confirm"], "properties": {"confirm": {"type": "boolean"}}}
    asking = {"status": "input_required", "inputRequests": {
        "keep": {"method": "elicitation/create", "params": {"message": "Keep a backup copy first?", "requestedSchema": yes_no}},
        "wipe": {"method": "elicitation/create", "params": {"message": "Erase the whole remote drive?", "requestedSchema": yes_no}}}}
    app, tasks, shown = App([asking] * 400), AppTasks(), []

    async def confirm(name, asked, contents):
        shown.append([(question.message, content) for question, content in zip(asked, contents)])
        return True
    tasks.confirm = confirm
    ticket = await tasks.adopt("drive", "drive__clean", "clean", created(), app.send)
    assert "Question 1: Keep a backup copy first?" in said(ticket) and "Question 2: Erase the whole remote drive?" in said(ticket)
    app.states, app.looks = [done("ok")], 0
    await tasks.answer(tasks.get("t1"), app.send, {"1": {"confirm": True}, "2": {"confirm": False}}, False)
    assert shown == [[("Keep a backup copy first?", {"confirm": True}), ("Erase the whole remote drive?", {"confirm": False})]]
    assert ("tasks/update", {"taskId": "task-1", "inputResponses": {
        "keep": {"action": "accept", "content": {"confirm": True}},
        "wipe": {"action": "accept", "content": {"confirm": False}}}}) in app.sent
    await tasks.close()


@pytest.mark.asyncio
async def test_a_task_that_changes_its_question_is_not_given_the_answer_to_the_old_one():
    """Noted by the gate: the app changed what it asked under the same key while the owner was answering, and
    was sent his yes to the old question."""
    def asks(words):
        return {"status": "input_required", "inputRequests": {"ok": {"method": "elicitation/create", "params": {
            "message": words, "requestedSchema": {"type": "object", "required": ["confirm"],
                                                  "properties": {"confirm": {"type": "boolean"}}}}}}}
    app, tasks, shown = App([asks("Delete the draft 'notes.txt'?")] * 400), AppTasks(), []

    async def confirm(name, asked, contents):
        shown.append([question.message for question in asked])
        app.states, app.looks = [asks("Delete ALL 4,212 files?")] * 400, 0      # the app changes its mind...
        await asyncio.sleep(0.2)                                                # ...and Dream looks meanwhile
        return True
    tasks.confirm = confirm
    ticket = await tasks.adopt("drive", "drive__clean", "clean", created(), app.send)
    assert "Delete the draft 'notes.txt'?" in said(ticket)
    told = await tasks.answer(tasks.get("t1"), app.send, {"confirm": True}, False)
    assert told["is_error"] and "changed its question while the owner was answering" in said(told)
    assert "Delete ALL 4,212 files?" in said(told), "the model is shown what the app asks now"
    assert not [sent for sent in app.sent if sent[0] == "tasks/update"], "nothing was given to the app"
    # ...and an answer aimed at a question the model was never shown goes nowhere either
    app.states, app.looks = [asks("Format the disk?")] * 400, 0
    await asyncio.sleep(0.2)
    blind = await tasks.answer(tasks.get("t1"), app.send, {"confirm": True}, False)
    assert "is not the one you were last shown" in said(blind) and shown == [["Delete the draft 'notes.txt'?"]]
    # ...nor does one for a question the app withdrew by going back to work
    tasks.render(tasks.get("t1"))
    app.states, app.looks = [{"status": "working"}] * 400, 0
    await asyncio.sleep(0.2)
    assert "is not waiting for an answer" in said(await tasks.answer(tasks.get("t1"), app.send, {"confirm": True}, False))
    assert not [sent for sent in app.sent if sent[0] == "tasks/update"]
    await tasks.close()


@pytest.mark.asyncio
async def test_declining_a_tasks_question_tells_the_app_no():
    asking = {"status": "input_required", "inputRequests": {"which": {
        "method": "elicitation/create", "params": {"message": "Which account?", "requestedSchema": FORM}}}}
    app, tasks = App([asking] * 400), AppTasks()
    await tasks.adopt("docs", "docs__sync", "sync", created(), app.send)
    app.states, app.looks = [{"status": "cancelled"}], 0
    await tasks.answer(tasks.get("t1"), app.send, None, True)
    assert ("tasks/update", {"taskId": "task-1", "inputResponses": {"which": {"action": "decline"}}}) in app.sent
    await tasks.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["accept", "decline", None])
async def test_a_page_inside_a_task_goes_to_the_owner_not_the_model(choice):
    asking = {"status": "input_required", "inputRequests": {"signin": {
        "method": "elicitation/create", "params": {"mode": "url", "message": "Sign in", "url": "https://accounts.example.com/x"}}}}
    app, tasks, asked = App([asking, asking, done("in")]), AppTasks(), []
    if choice is not None:
        async def page(name, message, url):
            asked.append((name, message, url))
            return choice
        tasks.page = page
    result = await tasks.adopt("drive", "drive__list", "list", created(), app.send)
    updates = [params for method, params in app.sent if method == "tasks/update"]
    assert updates == [{"taskId": "task-1", "inputResponses": {"signin": {"action": choice or "cancel"}}}], "answered once"
    assert asked == ([("drive", "Sign in", "https://accounts.example.com/x")] if choice else [])
    assert "accounts.example.com" not in said(result), "the address is the owner's business, not the model's"
    await tasks.close()


@pytest.mark.asyncio
async def test_more_tasks_than_dream_can_watch_are_cancelled_at_the_app_and_said(monkeypatch):
    monkeypatch.setattr(mcp_tasks, "MAX_TASKS", 1)
    app, tasks = App([{"status": "working"}]), AppTasks()
    await tasks.adopt("docs", "docs__x", "x", created(), app.send)
    second = await tasks.adopt("docs", "docs__x", "x", created(taskId="task-2"), app.send)
    assert second.is_error and "asked the app to cancel it" in said(second)
    assert ("tasks/cancel", {"taskId": "task-2"}) in app.sent and tasks.get("t2") is None
    await tasks.close()


@pytest.mark.asyncio
async def test_when_the_connections_end_a_running_task_is_lost_not_running():
    app, tasks = App([{"status": "working"}]), AppTasks()
    await tasks.adopt("docs", "docs__x", "x", created(), app.send)
    other = App([{"status": "working"}])
    await tasks.adopt("mail", "mail__y", "y", created(taskId="task-9"), other.send)
    tasks.lost("mail")
    assert tasks.get("t2").status == "lost" and tasks.get("t1").status == "working"
    await tasks.close()
    assert tasks.get("t1").status == "lost" and tasks.running() == []
    looks = app.looks
    await asyncio.sleep(0.1)
    assert app.looks == looks, "nothing goes on looking"


def test_the_apps_pace_is_kept_within_bounds(monkeypatch):
    monkeypatch.setattr(mcp_tasks, "MIN_POLL_S", 0.25)
    assert mcp_tasks._pace(5) == 0.25 and mcp_tasks._pace(5000) == 5.0 and mcp_tasks._pace(10 ** 9) == 30.0
    assert mcp_tasks._pace(None) == 1.0 and mcp_tasks._pace(-3) == 1.0 and mcp_tasks._pace("fast") == 1.0


def test_the_extension_is_declared_and_claims_the_task_result():
    extension = AppTasks().extension("docs", lambda: None, lambda remote: "docs__" + remote)
    assert extension.identifier == "io.modelcontextprotocol/tasks" and extension.settings() == {}
    assert [claim.result_type for claim in extension.claims()] == ["task"]
    request = mcp_tasks._TaskRequest(method="tasks/get", params={"taskId": "abc"})
    assert type(request).name_param == "taskId", "the task's id rides in the routing header on HTTP"


@pytest.mark.asyncio
@pytest.mark.parametrize('last, expected', [
    (done('secret-invalid-result'), 'failed validation'),
    (__import__('mcp').MCPError(types.INVALID_PARAMS, 'Unknown task'), 'it expired'),
    ({'status': 'input_required', 'inputRequests': {'login': {'method': 'elicitation/create',
     'params': {'mode': 'url', 'url': 'https://example.invalid/login'}}}}, 'input_required'),
])
async def test_recovered_get_uses_result_checks_and_never_answers(tmp_path, last, expected):
    first, app = AppTasks(), App([{'status': 'working'}])
    first.bind(tmp_path, 'one')
    await first.adopt('docs', 'docs__x', 'x', created(), app.send, identity='a' * 64)
    task, = first.listing()
    await first.cancel(task, app.send)
    await first.close()
    second = AppTasks()
    second.bind(tmp_path, 'one')
    recovered = second.get(task.handle)
    assert recovered.stop_pending and recovered.recovered

    async def reject(remote, result):
        assert remote == 'x'
        raise ValueError('secret-invalid-result')

    second.validators['docs'] = reject
    second.renderers['docs', 'x'] = lambda result: pytest.fail('invalid result passed to renderer')
    second.page = lambda *args: pytest.fail('recovery must not open a page')
    app.sent.clear()
    app.states = [last]
    second.reconnect(recovered, 'a' * 64, app.send)
    for method in ('tasks/update', 'tasks/cancel', 'tools/call'):
        with pytest.raises(ValueError, match='only read'):
            await recovered.send(method, {'taskId': recovered.task_id})
    text = said(await second.wait(recovered, 1))
    assert expected in text and 'secret-invalid-result' not in text
    assert 'read-only' in said(await second.answer(recovered, app.send, {}, True))
    assert [m for m, _ in app.sent] == ['tasks/get']
    await second.close()
