"""Work a connected app does in the background (the MCP Tasks extension, `io.modelcontextprotocol/tasks`; DREAM-793).

A 2026-07-28 server that has the extension may answer a tool call with a TASK instead of a result: an id, a
status, and how often to look. The work goes on at the server; the result is fetched later.

What Dream does with one:

- **The call does not hold the turn.** Dream looks for the result for a short while (most "tasks" finish in
  seconds). If it is not there, the tool call ends with a ticket: the model is told the app is still working, and
  goes on with other things.
- **Dream keeps looking, at the app's own pace** (`pollIntervalMs`, kept between a quarter of a second and thirty
  seconds, as Claude Code keeps it). There is no limit on how long a task may run: an app's job is not Dream's to
  end. The model waits for one or stops it with `app_continue`.
- **The result is a tool result like any other**: checked against the tool's output schema by Dream's own
  validator, bounded, and worded by the same code that words an ordinary call's result.
- **When the app needs the owner in the middle of it**, the same rules as for a call apply (dream.mcp_questions):
  a form is put to him by the model and answered with `app_continue`; a page goes to him directly.
- **A task dies with its connection.** Ids are not kept across a restart of Dream in this version; a task whose
  app went away is said to be lost, not left looking like it is running.

The protocol side follows the extension as published: the client declares it on every request, `tasks/get`,
`tasks/update` and `tasks/cancel` name the task in a routing header, and `notifications/cancelled` is never used
for a task.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

import mcp.types as types
from mcp.client.extension import ClaimContext, ClientExtension, ResultClaim
from pydantic import TypeAdapter

from . import mcp_questions as questions

EXTENSION = "io.modelcontextprotocol/tasks"
MIN_POLL_S, MAX_POLL_S, DEFAULT_POLL_S = 0.25, 30.0, 1.0
# How long the tool call itself looks for the result before it ends with a ticket.
INLINE_WAIT_S = 12.0
# How long one `app_continue(id=task)` waits before answering "still working". The model may wait again.
WAIT_S = 90.0
# A task is called lost when looks have failed, for a reason other than the task being unknown, this many times in
# a row AND for this long: a short break in the connection is not the end of the app's work.
MAX_FAILED_LOOKS = 6
LOST_AFTER_S = 60.0
MAX_TASKS = 64
TERMINAL = frozenset({"completed", "failed", "cancelled"})
_JSON = TypeAdapter(dict[str, Any])


class CreateTaskResult(types.Result):
    """`tools/call` answered with a task (the extension's `CreateTaskResult`, flat)."""
    result_type: Literal["task"]
    task_id: str
    status: str
    status_message: str | None = None
    ttl_ms: int | None = None
    poll_interval_ms: int | None = None


class _TaskRequest(types.Request[dict[str, Any], str]):
    """A `tasks/*` request. On HTTP the task's id is mirrored into the routing header, as the extension requires."""
    name_param = "taskId"


def _pace(poll_interval_ms: Any) -> float:
    if type(poll_interval_ms) not in (int, float) or poll_interval_ms <= 0:
        return DEFAULT_POLL_S
    return min(MAX_POLL_S, max(MIN_POLL_S, poll_interval_ms / 1000.0))


@dataclass
class AppTask:
    handle: str                 # Dream's short name for it, what the model uses
    app: str
    tool: str                   # the tool's name as the model calls it
    remote: str                 # the tool's own name at the app
    task_id: str
    status: str
    message: str = ""
    pace: float = DEFAULT_POLL_S
    started: float = field(default_factory=time.monotonic)
    result: Any = None          # the CallToolResult, once completed
    error: str = ""             # why it failed, or why it is lost
    asking: questions.Asking | None = None      # what the app is waiting for from the owner
    answered: set[str] = field(default_factory=set)     # inputRequests keys already answered
    shown: tuple[str, ...] = ()                         # the questions (by key) the model was last shown
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    watcher: asyncio.Task | None = None

    @property
    def over(self) -> bool:
        return self.status in TERMINAL or self.status in ("lost", "expired")


Send = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class AppTasks:
    """The background tasks of one set of connections."""

    def __init__(self) -> None:
        self._tasks: dict[str, AppTask] = {}
        self._count = 0
        # (app, the tool's own name) -> how that tool's result is worded for the model; set by the connection.
        self.renderers: dict[tuple[str, str], Callable[[Any], dict[str, Any]]] = {}
        # app -> check (the tool's own name, result) against the tool's output schema; set by the connection.
        self.validators: dict[str, Callable[[str, Any], Awaitable[None]]] = {}
        # Ask the owner to open a page: (app, message, url) -> "accept" | "decline" | "cancel".
        self.page: Callable[[str, Any, str], Awaitable[str]] | None = None
        # Show the owner the values about to be given to an app: (app, questions, contents) -> True / False /
        # None (nobody to ask). Without it, or without his yes, nothing is sent.
        self.confirm: Callable[[str, list, list], Awaitable[bool | None]] | None = None

    # ------------------------------------------------------------------------------------------ lookup
    def get(self, handle: str) -> AppTask | None:
        return self._tasks.get((handle or "").strip().lower())

    def listing(self) -> list[AppTask]:
        return list(self._tasks.values())

    def running(self) -> list[AppTask]:
        return [task for task in self._tasks.values() if not task.over]

    # -------------------------------------------------------------------------------------- the extension
    def extension(self, app: str, send: Callable[[], Send], local_name: Callable[[str], str]) -> ClientExtension:
        """The client extension for one connection. `send`: () -> its request function, once it is connected."""
        tasks = self

        async def resolve(created: CreateTaskResult, context: ClaimContext) -> types.CallToolResult:
            return await tasks.adopt(app, local_name(context.tool_name), context.tool_name, created, send())

        class Tasks(ClientExtension):
            identifier = EXTENSION

            def claims(self):
                return (ResultClaim(result_type="task", model=CreateTaskResult, resolve=resolve),)

        return Tasks()

    # ------------------------------------------------------------------------------------------- a task
    async def adopt(self, app: str, tool: str, remote: str, created: CreateTaskResult, send: Send) -> types.CallToolResult:
        """A call was answered with a task: watch it, and answer the call with its result or with a ticket."""
        if len(self.running()) >= MAX_TASKS:
            # Dream cannot watch it. Tell the app, so the work does not run on unseen, and say so.
            try:
                await send("tasks/cancel", {"taskId": created.task_id})
            except Exception:  # noqa: BLE001
                pass
            return types.CallToolResult(is_error=True, content=[types.TextContent(type="text", text=(
                f"the app started this as a background task, but {MAX_TASKS} are already running in this "
                "conversation, so Dream asked the app to cancel it. Wait for some to finish (app_continue)."))])
        self._count += 1
        task = AppTask(handle=f"t{self._count}", app=app, tool=tool, remote=remote, task_id=created.task_id,
                       status=created.status, message=questions._plain(created.status_message, 300),
                       pace=_pace(created.poll_interval_ms))
        self._tasks[task.handle] = task
        task.watcher = asyncio.ensure_future(self._watch(task, send))
        await self._until(task, INLINE_WAIT_S, lambda: task.over or task.asking is not None)
        if task.status == "completed" and task.result is not None:
            return task.result              # finished while the call was still open: an ordinary result
        return types.CallToolResult(content=[types.TextContent(type="text", text=self.ticket(task))],
                                    is_error=task.status in ("failed", "lost", "expired"))

    @staticmethod
    async def _until(task: AppTask, seconds: float, done: Callable[[], bool]) -> None:
        deadline = time.monotonic() + seconds
        while not done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            task.changed.clear()
            if done():
                return
            try:
                await asyncio.wait_for(task.changed.wait(), remaining)
            except asyncio.TimeoutError:
                return

    async def _watch(self, task: AppTask, send: Send) -> None:
        """Look at the task at the app's pace until it is over. Never ends it."""
        failed, failing_since = 0, 0.0
        while not task.over:
            await asyncio.sleep(task.pace)
            try:
                seen = await send("tasks/get", {"taskId": task.task_id})
            except asyncio.CancelledError:
                raise
            except Exception as problem:  # noqa: BLE001
                code = getattr(getattr(problem, "error", None), "code", None)
                if code == types.INVALID_PARAMS:
                    self._settle(task, "expired", error="the app no longer knows this task (it expired or was purged)")
                    return
                failed += 1
                failing_since = failing_since or time.monotonic()
                if failed >= MAX_FAILED_LOOKS and time.monotonic() - failing_since >= LOST_AFTER_S:
                    self._settle(task, "lost", error="the app stopped answering about this task")
                    return
                continue
            failed, failing_since = 0, 0.0
            await self._absorb(task, seen, send)

    async def _absorb(self, task: AppTask, seen: dict[str, Any], send: Send) -> None:
        status = seen.get("status")
        if not isinstance(status, str):
            return
        task.message = questions._plain(seen.get("statusMessage"), 300)
        task.pace = _pace(seen.get("pollIntervalMs")) if "pollIntervalMs" in seen else task.pace
        if status == "completed":
            try:
                result = types.CallToolResult.model_validate(seen.get("result"), by_name=False)
                validate = self.validators.get(task.app)
                if validate is not None and not result.is_error:
                    await validate(task.remote, result)
            except Exception as problem:  # noqa: BLE001 — a result that is not one, or fails its schema
                self._settle(task, "failed", error=str(problem)[:300] or "its result was not a tool result")
                return
            task.result = result
            self._settle(task, "completed")
        elif status == "failed":
            error = seen.get("error") if isinstance(seen.get("error"), dict) else {}
            self._settle(task, "failed", error=f"code {error.get('code')}: {questions._plain(error.get('message'), 300)}")
        elif status == "cancelled":
            self._settle(task, "cancelled")
        elif status == "input_required":
            await self._asked(task, seen.get("inputRequests"), send)
        else:
            # Back at work: whatever it had asked, it no longer waits for (nothing is sent for it afterwards).
            if task.status != status or task.asking is not None:
                task.status, task.asking = status, None
                task.changed.set()

    def _settle(self, task: AppTask, status: str, error: str = "") -> None:
        task.status, task.error, task.asking = status, error, None
        task.changed.set()

    async def _asked(self, task: AppTask, requests: Any, send: Send) -> None:
        """The app waits for the owner. A page goes to him now; a form is put aside for the model to ask."""
        if not isinstance(requests, dict):
            return
        responses: dict[str, Any] = {}
        # Each question keeps the app's OWN key for it (asking.wire, in step with asking.questions): two
        # questions of the same shape asked at once are two questions, each answered under its own key.
        # What is pending is compared on every look: a question the app no longer asks is dropped, and one
        # that changed under the same key is a new question (the old one's answer is not for it).
        asking = task.asking or questions.Asking(app=task.app, tool=task.tool, arguments={})
        for at in reversed(range(len(asking.wire))):
            if asking.wire[at] not in requests:
                del asking.questions[at], asking.wire[at]
        for key, request in requests.items():
            if key in task.answered or not isinstance(key, str) or not isinstance(request, dict):
                continue
            params = request.get("params") if isinstance(request.get("params"), dict) else {}
            if key in asking.wire:
                at = asking.wire.index(key)
                try:
                    same = (request.get("method") == "elicitation/create" and params.get("mode") != "url"
                            and questions.read_form(params.get("message"), params.get("requestedSchema")).key
                            == asking.questions[at].key)
                except questions.NotAskable:
                    same = False
                if same:
                    continue
                del asking.questions[at], asking.wire[at]
            if request.get("method") != "elicitation/create":
                responses[key] = None       # sampling and roots: Dream declares neither
                continue
            if params.get("mode") == "url":
                choice = "cancel"
                if self.page is not None:
                    choice = await self.page(task.app, params.get("message"), str(params.get("url") or ""))
                responses[key] = {"action": choice}
                continue
            try:
                question = questions.read_form(params.get("message"), params.get("requestedSchema"))
            except questions.NotAskable:
                responses[key] = {"action": "cancel"}
                continue
            asking.questions.append(question)
            asking.wire.append(key)
        answered = {key: value for key, value in responses.items() if value is not None}
        if answered:
            try:
                await send("tasks/update", {"taskId": task.task_id, "inputResponses": answered})
                task.answered.update(answered)
            except Exception:  # noqa: BLE001 — the next look shows whether it took
                pass
        task.status = "input_required"
        task.asking = asking if asking.questions else None
        task.changed.set()

    # --------------------------------------------------------------------------------- what the model does
    def ticket(self, task: AppTask) -> str:
        """What the model is told about a task right now."""
        head = f"Background task {task.handle} ({task.tool}, app '{task.app}')"
        said = f' The app says: "{task.message}"' if task.message else ""
        if task.status == "completed":
            return f"{head} has finished."
        if task.status in ("failed", "lost", "expired"):
            word = {"failed": "failed", "lost": "is lost", "expired": "is gone"}[task.status]
            return (f"{head} {word}: {task.error}. Whether it took effect is not known: check before repeating "
                    "a call that changes things.")
        if task.status == "cancelled":
            return f"{head} was cancelled."
        if task.asking is not None:
            task.shown = tuple(question.key for question in task.asking.questions)
            return questions.wording(task.asking, task.handle).replace(
                f"before `{task.tool}` can finish. Nothing has been done yet.",
                f"before its background task {task.handle} (`{task.tool}`) can go on.")
        minutes = (time.monotonic() - task.started) / 60
        return (f"{head} is still running at the app ({minutes:.0f} min so far).{said} It has NOT finished and "
                "there is no result yet. Do not call the tool again: go on with other work, and look again with "
                f'app_continue(id="{task.handle}") (waits up to {WAIT_S:.0f} s), or stop it with '
                f'app_continue(id="{task.handle}", stop=true).')

    def render(self, task: AppTask) -> dict[str, Any]:
        """The model-facing result for a task: its tool's own result when it has finished, else where it stands."""
        if task.status == "completed" and task.result is not None:
            render = self.renderers.get((task.app, task.remote))
            if render is not None:
                return render(task.result)
            text = "\n".join(str(getattr(block, "text", "") or "") for block in task.result.content or [])
            return {"content": [{"type": "text", "text": text or "(no output)"}], "is_error": bool(task.result.is_error)}
        return {"content": [{"type": "text", "text": self.ticket(task)}],
                "is_error": task.status in ("failed", "lost", "expired")}

    async def wait(self, task: AppTask, seconds: float = WAIT_S) -> dict[str, Any]:
        await self._until(task, seconds, lambda: task.over or task.asking is not None)
        return self.render(task)

    async def cancel(self, task: AppTask, send: Send) -> dict[str, Any]:
        if task.over:
            return self.render(task)
        try:
            await send("tasks/cancel", {"taskId": task.task_id})
        except Exception:  # noqa: BLE001 — cancelling is a request; Dream stops watching either way
            pass
        if task.watcher is not None:
            task.watcher.cancel()
        self._settle(task, "cancelled")
        return {"content": [{"type": "text", "text": (
            f"Background task {task.handle} was told to stop. Stopping is the app's to do: what it had already "
            "done may stand.")}], "is_error": False}

    async def answer(self, task: AppTask, send: Send, answers: Any, decline: bool) -> dict[str, Any]:
        asking = task.asking
        if asking is None or not asking.questions:
            return {"content": [{"type": "text", "text": f"Task {task.handle} is not waiting for an answer."}],
                    "is_error": True}
        standing = (tuple(question.key for question in asking.questions), tuple(asking.wire))
        if task.shown != standing[0]:
            # An answer is to the questions the model was last shown. The app asks something else now (or the
            # model has not been shown it at all): nothing is sent, and here is what it asks.
            return {"content": [{"type": "text", "text": (
                "Not sent: the app's question is not the one you were last shown. Nothing was given to the app. "
                "What it asks now:\n\n" + self.ticket(task))}], "is_error": True}
        responses: dict[str, Any] = {}
        many = len(asking.questions) > 1
        asked, contents = [], []
        for number, (question, wire) in enumerate(zip(asking.questions, asking.wire), 1):
            if decline:
                responses[wire] = {"action": "decline"}
                continue
            given = (answers or {}).get(str(number)) if many and isinstance(answers, dict) else answers
            content, wrong = questions.check(question, given)
            if wrong:
                return {"content": [{"type": "text", "text": (
                    f"Not sent: {wrong}. Nothing was given to the app. Ask the owner again if needed, then answer "
                    "with values that fit.")}], "is_error": True}
            responses[wire] = {"action": "accept", "content": content}
            asked.append(question)
            contents.append(content)
        if contents:
            said = await self.confirm(task.app, asked, contents) if self.confirm is not None else None
            if not said:
                why = ("nobody can be asked in this run" if said is None else "he did not confirm it")
                return {"content": [{"type": "text", "text": (
                    f"Not sent: the owner confirms what an app is given, and {why}. Nothing was given to the "
                    f"app; task {task.handle} still waits for his answer.")}], "is_error": True}
        if task.asking is not asking or standing != (tuple(q.key for q in asking.questions), tuple(asking.wire)):
            if task.over or task.asking is None:
                return self.render(task)
            return {"content": [{"type": "text", "text": (
                "Not sent: the app changed its question while the owner was answering. Nothing was given to the "
                "app. What it asks now:\n\n" + self.ticket(task))}], "is_error": True}
        try:
            await send("tasks/update", {"taskId": task.task_id, "inputResponses": responses})
        except Exception as problem:  # noqa: BLE001
            return {"content": [{"type": "text", "text": (
                f"The answer could not be given to the app ({type(problem).__name__}). It is still waiting.")}],
                "is_error": True}
        task.answered.update(responses)
        task.asking, task.status = None, "working"
        task.changed.set()
        return await self.wait(task, min(WAIT_S, 20.0))

    async def close(self) -> None:
        """The connections are ending: stop looking. The tasks themselves are the apps' to finish or drop."""
        watchers = [task.watcher for task in self._tasks.values() if task.watcher is not None and not task.watcher.done()]
        for watcher in watchers:
            watcher.cancel()
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)
        for task in self._tasks.values():
            if not task.over:
                self._settle(task, "lost", error="its conversation's connection to the app ended")

    def lost(self, app: str) -> None:
        """An app's connection ended: its unfinished tasks cannot be looked at any more."""
        for task in self._tasks.values():
            if task.app == app and not task.over:
                if task.watcher is not None:
                    task.watcher.cancel()
                self._settle(task, "lost", error="the connection to the app ended")


async def raw(session, method: str, params: dict[str, Any]) -> dict[str, Any]:
    """One `tasks/*` request on a session, answered as plain JSON."""
    return await session.send_request(_TaskRequest(method=method, params=params), _JSON)
