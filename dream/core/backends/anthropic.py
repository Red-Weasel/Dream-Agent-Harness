"""Anthropic (Claude) backend — wraps the Claude Agent SDK. Tools run in-process via
the SDK's MCP server; this backend just translates SDK messages into Events."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time

from collections import deque
from typing import Any, AsyncIterator

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIConnectionError,
    PermissionResultAllow,
    PermissionResultDeny,
    ProcessError,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from ... import __version__, config
from ...agent_activity import bounded_agent_activity
from .base import Backend, Event, PermissionCallback, ProviderDisconnectedError, content_to_text

SAFE_BUILTINS = ["Read", "Glob", "Grep", "LS", "NotebookRead", "TodoWrite"]
DISALLOWED_BUILTINS = ["WebSearch", "WebFetch", "Bash"]

# DREAM-212: the SDK's sub-agent tool (Task; newer CLIs name it Agent), and why Dream cannot steer what it runs.
SUBAGENT_TOOLS = frozenset({"Task", "Agent"})
WORKER_REFUSAL = "This worker runs inside the Claude SDK; Dream cannot stop, pause or message it."
WORKERS_REFUSAL = "These workers run inside the Claude SDK; Dream cannot stop, pause or message them."
BACKGROUND_TEXT = "Running in the background; the lead was told it started and goes on."
_LOG = logging.getLogger(__name__)
# Max agents on a Claude-led session (the owner's settings plan of 2026-10-01). Read from the bundled CLI (2.1.259): the
# Agent tool's own permission check allows a launch without asking the host in the "default" mode Dream runs, so
# can_use_tool never sees one. With the owner's limit set when the session starts, Dream's settings for the CLI carry
# an "ask" rule for the launch tool (Agent; Task its older name), so each launch comes to can_use_tool, where the
# lead's launch waits in line while `limit` of them run (_AgentSlots). Never refused for count.
AGENT_ASK_RULES = ("Agent", "Task")
SESSION_AUTOMATION_TOOLS = frozenset({"cron_create", "cron_list", "cron_delete", "schedule_wakeup"})
_SETTINGS = '{"disableAllHooks":true}'
# The SDK reads the Claude CLI's JSON messages up to max_buffer_size (1 MiB by default) and fails the turn past it
# ("CLIJSONDecodeError: ... JSON message exceeded maximum buffer size of 1048576 bytes", the owner's Claude session of
# 2026-10-13, a `view_image` of a page screenshot). One `view_image` result carries its images base64 in one message: up to
# tools/vision._MAX_IMAGES x _MAX_BYTES (6 x 8 MB, 64 MB as base64). This leaves room for that and the text around it;
# the SDK grows its buffer only as far as a message needs.
SDK_MAX_BUFFER = 96 * 1024 * 1024
# DREAM-294: Claude Code's tool search is on (ENABLE_TOOL_SEARCH in sdk_options), so it defers every MCP tool not
# marked "always load". Dream's own tools carry the mark; an external MCP server's tools (REA's 139 are ~583k
# characters of schemas, the owner's tools/list of 2026-10-13) wait behind the search until Claude asks for them.
ALWAYS_LOAD_META = "anthropic/alwaysLoad"


def always_load(server: dict, names) -> dict:
    """Mark `names` of an SDK MCP server for Claude Code to load whole into every request. The bundled CLI (2.1.259)
    reads the mark from each listed tool's `_meta`; the SDK writes none of its own there, so the server's tools/list
    answer is stamped. The server's other tools stay deferred."""
    names = frozenset(names)
    instance = server["instance"]
    # MCP SDK 2: a low-level Server keeps one (params type, handler) entry per method; the handler takes the
    # request's context and params and returns the ListToolsResult itself.
    entry = instance.get_request_handler("tools/list")
    listed = entry.handler

    async def list_tools(ctx, params):
        result = await listed(ctx, params)
        tools = [tool.model_copy(update={"meta": {**(tool.meta or {}), ALWAYS_LOAD_META: True}})
                 if tool.name in names else tool for tool in result.tools]
        return result.model_copy(update={"tools": tools})

    instance.add_request_handler("tools/list", entry.params_type, list_tools)
    return server


class _AgentSlots:
    """How many of the lead's sub-agents run at once on a Claude-led session, and the launches waiting their turn, in
    order. A launch holds a slot from its admission until its result comes back to the lead (release) -- for one the
    SDK runs in the background, until its task ends -- and the turn's end lets every slot and every waiting launch go
    (reset). `limit` None: no limit (a session that started with one and had it cleared)."""

    def __init__(self, limit: int | None):
        self.limit = limit
        self.running: set[str] = set()
        self._line: deque[tuple[str, asyncio.Future]] = deque()
        self._background: set[str] = set()                 # launches answered with a background receipt, still running
        self._tasks: dict[str, str] = {}                   # the SDK's task id -> the launch it is

    def _free(self) -> bool:
        return self.limit is None or len(self.running) < self.limit

    async def acquire(self, call: str, waiting=None) -> bool:
        """Admit launch `call` (its tool use id): at once when a slot is free and no launch waits before it, else in
        line, calling `waiting()` first. True when it waited. Cancelled while it waits, it leaves the line."""
        if call in self.running:
            return False
        if self._free() and not self._line:
            self.running.add(call)
            return False
        future = asyncio.get_running_loop().create_future()
        self._line.append((call, future))
        if waiting is not None:
            waiting()
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                self.release(call)                          # admitted as it was cancelled: the slot goes back
            else:
                self._line = deque(entry for entry in self._line if entry[1] is not future)
            raise
        return True

    def release(self, call: str) -> None:
        self.running.discard(call)
        self._admit()

    def set_limit(self, limit: int | None) -> None:
        self.limit = limit
        self._admit()

    def background(self, call: str, task_id=None) -> None:
        """Launch `call` was answered with a background receipt: it runs on, holding its slot until its task ends."""
        self._background.add(call)
        self.task_started(task_id, call)

    def task_started(self, task_id, call) -> None:
        if isinstance(task_id, str) and task_id and isinstance(call, str):
            self._tasks[task_id] = call

    def task_ended(self, task_id, call=None) -> None:
        """A background launch's task ended (the SDK's task notification or update): its slot goes."""
        call = call if call in self._background else self._tasks.get(task_id)
        if call in self._background:
            self._background.discard(call)
            self.release(call)

    def reset(self) -> None:
        """The lead's turn ended: nothing it launched runs on in the foreground; a launch still in line goes."""
        self.running.clear()
        self._background.clear()
        self._tasks.clear()
        while self._line:
            _, future = self._line.popleft()
            if not future.done():
                future.set_result(None)

    def _admit(self) -> None:
        while self._line and self._free():
            call, future = self._line.popleft()
            if future.done():
                continue
            self.running.add(call)
            future.set_result(None)


def _agent_slots() -> _AgentSlots | None:
    """The owner's max agents for a Claude session that starts now, or None: no limit (no rule, no hold) -- also when
    the settings file cannot be read (its problem is reported elsewhere)."""
    from ..settings import max_agents
    try:
        limit = max_agents()
    except ValueError:
        return None
    return _AgentSlots(limit) if limit is not None else None


class _SubagentCards:
    """DREAM-212: a Claude-led turn's sub-agents as Nested cards (read-only). The SDK runs them itself and sends their
    messages with parent_tool_use_id = the call that launched them; each becomes agent_activity rows on the contract
    the OpenAI-compatible workers keep (docs/nested-dream.md): run id "claude-<that call's id>", agent its
    subagent_type ("subagent" when none), "Subagent started." at the launch, then per request its request row, any
    streamed text and thinking pieces (coalesced as the workers' are), the response (its text, the SDK's token counts,
    the time from its request to its last block) and the tool rows, and a terminal row when the call's result comes
    back -- or, at the turn's end, for every card still open. The model is the SDK's; no context row: the SDK gives no
    sub-agent's context window.

    DREAM-212 gate, round 1 (the bundled CLI's shapes): the CLI sends a sub-agent's reply one content block at a time,
    with no stream events, so the response row and its tool rows go out when the reply's first tool call comes (tool
    calls end a reply), and the next request row when the tool results go back; a reply's duration ends at its last
    block, not when its tool has run. The CLI runs a sub-agent in the background unless told otherwise: the lead's
    result for the call is then a receipt (tool_use_result status async_launched), the card stays open, and the SDK's
    task notification or update for it ends it -- or the turn's end, as unknown. Display only: AnthropicBackend.ask
    contains its faults, and a broken subscriber cannot abort the turn."""

    def __init__(self, emit):
        from .openai_compat import _DeltaCoalescer        # the workers' coalescing policy (DREAM-190), not a copy
        self.emit, self._coalescer = emit, _DeltaCoalescer
        self.runs: dict[str, dict[str, Any]] = {}          # the launching call's tool_use id -> its card
        self._tasks: dict[str, str] = {}                   # the SDK's task id (a receipt's agentId) -> the call

    def live(self) -> list[str]:
        return [run["activity"]["run_id"] for run in self.runs.values() if not run["ended"]]

    def tool_use(self, block) -> None:
        """A tool call, the lead's or a sub-agent's: a sub-agent launch opens its card, or names the one its frames
        opened before it."""
        data = block.input if isinstance(block.input, dict) else {}
        if block.name in SUBAGENT_TOOLS or "subagent_type" in data:
            agent = data.get("subagent_type")
            run = self._run(block.id, agent)
            if run["activity"]["agent"] == "subagent" and isinstance(agent, str) and agent:
                run["activity"]["agent"] = agent

    def queued(self, call: str, agent, text: str) -> None:
        """Max agents: launch `call` waits its turn in Dream's line. Its card opens queued when this comes first (the
        permission request can come before Dream reads the launching reply), else says queued."""
        if call in self.runs:
            run = self.runs[call]
            if not run["ended"]:
                self._row(run, "status", status="queued", text=text)
        else:
            self._run(call, agent, first=("queued", text))

    def admitted(self, call: str) -> None:
        """Max agents: a launch that waited its turn starts now."""
        run = self.runs.get(call)
        if run is not None and not run["ended"]:
            self._row(run, "status", status="running", text="Subagent started.")

    def tool_result(self, block, result=None) -> None:
        """A launch's result: its card ends -- completed, or failed with what the lead got -- unless it is the receipt
        of a background launch (`result`, that message's tool_use_result, says so; the CLI's receipt text counts only
        when there is no such result): then the card says so and stays open."""
        run = self.runs.get(block.tool_use_id)
        if run is None or run["ended"]:
            return
        text = content_to_text(block.content)
        self._close_response(run)
        if not block.is_error and (result.get("status") == "async_launched" if isinstance(result, dict)
                                   else text.startswith("Async agent launched successfully")):
            run["background"] = True
            agent_id = result.get("agentId") if isinstance(result, dict) else None
            if isinstance(agent_id, str) and agent_id:
                self._tasks[agent_id] = block.tool_use_id
            self._row(run, "status", status="running", text=BACKGROUND_TEXT)
        elif block.is_error:
            self._end(run, "failed", f"Subagent returned a failed or incomplete result: {text}")
        else:
            self._end(run, "completed", "Subagent finished; its result was returned to the lead agent.")

    def system(self, msg) -> None:
        """The SDK's task messages: which task a launch is (task_started), and a background sub-agent's end (a task
        notification for its call, or a task update for its task)."""
        task_id, call = getattr(msg, "task_id", None), getattr(msg, "tool_use_id", None)
        if isinstance(msg, TaskStartedMessage):
            if call in self.runs and isinstance(task_id, str):
                self._tasks[task_id] = call
            return
        if isinstance(msg, TaskNotificationMessage):
            status, summary = msg.status, msg.summary
        elif isinstance(msg, TaskUpdatedMessage):
            status, summary = msg.status or (msg.patch or {}).get("status"), None
        else:
            return
        run = self.runs.get(call) if call in self.runs else self.runs.get(self._tasks.get(task_id))
        if run is None or run["ended"] or not run["background"]:
            return
        self._close_response(run)
        if status == "completed":
            self._end(run, "completed", "Subagent finished in the background" + (f": {summary}" if summary else "."))
        elif status == "failed":
            self._end(run, "failed", "Subagent returned a failed or incomplete result: "
                      + (summary or "the SDK reports that it failed in the background."))
        elif status in ("stopped", "killed"):
            self._end(run, "interrupted", "Subagent was stopped in the background.")

    def message(self, msg) -> None:
        """A message of a launched sub-agent (parent_tool_use_id): its card's rows."""
        run = self._run(msg.parent_tool_use_id)
        if run["ended"]:
            return
        if isinstance(msg, StreamEvent):
            event = msg.event if isinstance(msg.event, dict) else {}
            if event.get("type") == "message_start":
                message = event.get("message") if isinstance(event.get("message"), dict) else {}
                self._response(run, message.get("id"), message.get("model"), message.get("usage"))
            elif event.get("type") == "content_block_delta":
                delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
                if delta.get("type") in ("text_delta", "thinking_delta"):
                    self._response(run, None, None, None)["streamed"] = True
                    run["deltas"].add(delta["type"], delta.get("text" if delta["type"] == "text_delta" else "thinking"))
            elif event.get("type") == "message_delta" and run["open"] is not None:
                self._response(run, None, None, event.get("usage"))
        elif isinstance(msg, AssistantMessage):
            response = self._response(run, msg.message_id, msg.model, msg.usage)
            response["said"] = True
            for block in msg.content:
                if isinstance(block, TextBlock):
                    response["text"].append(block.text)
                elif isinstance(block, ThinkingBlock):
                    response["thinking"].append(block.thinking)
                elif isinstance(block, ToolUseBlock):
                    self._show_response(run)                 # a tool call ends the reply: it is shown now
                    tool_id = f"{run['activity']['run_id']}:{run['activity']['round']}:{response['calls']}:{block.id[:100]}"
                    response["calls"] += 1
                    run["tools"][block.id] = (tool_id, block.name)
                    self._row(run, "tool_use", status="requested",
                              data={"id": tool_id, "name": block.name, "input": block.input})
                    self.tool_use(block)                     # a launch of its own opens its card, after this row
        elif isinstance(msg, UserMessage):
            self._close_response(run)
            blocks = [block for block in msg.content if isinstance(block, ToolResultBlock)] \
                if isinstance(msg.content, list) else []
            for block in blocks:
                self.tool_result(block, msg.tool_use_result if len(blocks) == 1 else None)
                tool_id, name = run["tools"].pop(block.tool_use_id, (
                    f"{run['activity']['run_id']}:{run['activity']['round']}:-:{block.tool_use_id[:100]}", "tool"))
                self._row(run, "tool_result", status="failed" if block.is_error else "returned", data={
                    "id": tool_id, "name": name, "content": content_to_text(block.content),
                    "is_error": bool(block.is_error)})
            if blocks:
                self._request(run, time.monotonic())         # the results go back with its next request

    def close(self, interrupted: bool) -> None:
        """The turn is over: every card still open ends (gate P4). A background sub-agent's as unknown -- it may still
        run -- any other interrupted when the turn was cancelled or closed, failed when it ended before the sub-agent's
        result came back. A reply that came is shown first; of a cut one, the pieces it sent; a tool call whose result
        never came, as of unknown outcome."""
        for run in self.runs.values():
            if run["ended"]:
                continue
            self._close_response(run)
            if run["background"]:
                self._end(run, "unknown", "Still running in the background when the lead's turn ended; Dream shows no "
                          "more of it.")
                continue
            for tool_id, name in run["tools"].values():
                self._row(run, "tool_result", status="interrupted" if interrupted else "failed", data={
                    "id": tool_id, "name": name, "content": "Tool observation interrupted; outcome is unknown.",
                    "is_error": True})
            run["tools"].clear()
            if interrupted:
                self._end(run, "interrupted", "Subagent observation was interrupted. In-flight effects may need checking.")
            else:
                self._end(run, "failed", "Subagent returned no result: the lead's turn ended before it came back.")

    def _run(self, parent: str, agent=None, first=("running", "Subagent started.")) -> dict[str, Any]:
        run = self.runs.get(parent)
        if run is None:
            activity = {"run_id": f"claude-{parent}", "agent": agent if isinstance(agent, str) and agent else "subagent",
                        "phase": "subagent", "round": 0}
            run = self.runs[parent] = {"activity": activity, "ended": False, "background": False, "open": None,
                                       "tools": {}, "since": time.monotonic()}
            run["deltas"] = self._coalescer(lambda kind, text: self._row(
                run, kind, text=text, request_index=run["activity"]["round"]))
            self._row(run, "status", status=first[0], text=first[1])
        return run

    def _request(self, run, sent_at: float | None = None) -> dict[str, Any]:
        """The run's next request and its row: sent at `sent_at` (with the tool results before it) or, the first, at the
        launch."""
        if sent_at is not None:
            run["since"] = sent_at
        run["activity"]["round"] += 1
        response = run["open"] = {"id": None, "text": [], "thinking": [], "counts": {}, "streamed": False,
                                  "said": False, "shown": False, "last": None, "calls": 0}
        self._row(run, "request", status="awaiting_response", request_index=run["activity"]["round"])
        return response

    def _response(self, run, message_id, model, usage) -> dict[str, Any]:
        """The response a sub-agent frame belongs to, stamped with the frame's time: the open one, or -- another message
        id, or none open -- a new request (the one before it closed first). The CLI sends one message per content block,
        all with the message's id."""
        response = run["open"]
        new = response is None or (message_id is not None and response["id"] not in (None, message_id))
        if new:
            self._close_response(run)                        # the one before keeps its own model on its rows
        if isinstance(model, str) and model:
            run["activity"]["model"] = model
        if new:
            response = self._request(run)
        if response["id"] is None:
            response["id"] = message_id
        response["last"] = time.monotonic()
        self._count(response, usage)
        return response

    @staticmethod
    def _count(response, usage) -> None:
        """The response's token counts, from each partial view the SDK gives (they only grow within a response)."""
        if isinstance(usage, dict):
            for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
                if type(usage.get(key)) is int and usage[key] >= 0:
                    response["counts"][key] = max(response["counts"].get(key, 0), usage[key])

    def _show_response(self, run) -> None:
        """The open reply's rows, once it has a block: its pieces, the response row (its text, its counts so far, the
        time from its request to its last block), then its reasoning when it was not streamed."""
        response = run["open"]
        if response is None or response["shown"] or not response["said"]:
            return
        response["shown"] = True
        run["deltas"].flush()
        counts = response["counts"]
        usage = {**({"prompt_tokens": counts["input_tokens"] + counts.get("cache_creation_input_tokens", 0)
                     + counts.get("cache_read_input_tokens", 0)} if "input_tokens" in counts else {}),
                 **({"completion_tokens": counts["output_tokens"]} if "output_tokens" in counts else {})}
        text, thinking = "".join(response["text"]), "".join(response["thinking"])
        self._row(run, "response", status="received", request_index=run["activity"]["round"],
                  duration_ms=round(((response["last"] or run["since"]) - run["since"]) * 1000),
                  **({"text": text} if text.strip() else {}), **({"usage": usage} if usage else {}))
        if not response["streamed"] and thinking.strip():
            self._row(run, "thinking_report", text=thinking)

    def _close_response(self, run) -> None:
        """The open response ends: shown if it had a block, its streamed pieces sent either way. A reply Dream cannot
        show (a malformed block) loses its rows only (gate round 2): its card still ends, and so does every other card
        at the turn's end -- this is the one step of a card's close that can fail."""
        if run["open"] is None:
            return
        try:
            self._show_response(run)
        except Exception:
            _LOG.exception("Nested card reply could not be shown; dropped")
        run["deltas"].flush()
        run["open"] = None

    def _end(self, run, status: str, text: str) -> None:
        self._row(run, "status", status=status, text=text)
        run["ended"] = True

    def _row(self, run, kind: str, **fields) -> None:
        if self.emit is None:
            return
        try:
            payload = bounded_agent_activity({**run["activity"], "kind": kind, **fields})
            if payload is not None:
                self.emit(Event("agent_activity", payload))
        except Exception:
            pass


def sdk_options(*, system_prompt, mcp_servers, preapproved_tool_ids, agents, can_use_tool, model, effort, cwd,
                stderr=None, disallowed_tools=(), agent_limit: int | None = None) -> ClaudeAgentOptions:
    """The main Claude path's SDK options. Council and review consultations build theirs
    here too (DREAM-137), so their posture cannot drift from the main path's. `agent_limit` (the main path only, with
    the owner's max agents set) adds the ask rule that brings each sub-agent launch to can_use_tool; without it the
    settings are today's, byte for byte."""
    from ..policy import _short
    automation_ids = [name for name in preapproved_tool_ids if _short(name) in SESSION_AUTOMATION_TOOLS]
    ask_rules = (list(AGENT_ASK_RULES) if agent_limit is not None else []) + automation_ids
    return ClaudeAgentOptions(
        system_prompt=system_prompt,
        mcp_servers=mcp_servers,
        strict_mcp_config=True,
        max_buffer_size=SDK_MAX_BUFFER,
        # Only the exempt subset is pre-approved; everything else (Write/Edit/
        # Bash, mutating Dream tools, custom tools) routes through can_use_tool.
        allowed_tools=[name for name in preapproved_tool_ids if name not in automation_ids] + SAFE_BUILTINS,
        disallowed_tools=DISALLOWED_BUILTINS + list(disallowed_tools),
        # "default" routes the rest through can_use_tool, making the TUI's mode
        # cycle + workspace boundary the single permission authority.
        # (acceptEdits would silently bypass the callback.)
        permission_mode="default",
        can_use_tool=can_use_tool,
        agents=agents,
        cwd=cwd,
        # Dream assembles project guidance and runs its reviewed hooks.
        # Importing a second settings tree would reintroduce independent
        # hooks and automatic permission grants behind those controls.
        setting_sources=[],
        settings=_SETTINGS if not ask_rules else json.dumps(
            {"disableAllHooks": True, "permissions": {"ask": ask_rules}}, separators=(",", ":")),
        include_partial_messages=True,
        # DREAM-447: current models return thinking as an empty block unless a summary is asked for (the owner,
        # 2026-11-14: [feedback]); and the CLI echoes each user message when the model is
        # given it, which is how Dream knows a message sent mid-turn was read (steer_live).
        extra_args={"thinking-display": "summarized", "replay-user-messages": None},
        model=model,
        effort=effort,
        env={
            "CLAUDE_AGENT_SDK_CLIENT_APP": f"dream/{__version__}",
            "ENABLE_TOOL_SEARCH": "true",   # DREAM-294: defers the tools always_load did not mark (auto:100 kept all)
            # The lead's decision after the DREAM-212 gate: sub-agents run in the foreground, inside the lead's turn,
            # as a local lead's workers do -- Dream reads a turn up to the SDK's first result, and the bundled CLI
            # would otherwise run them in the background. It also stops background Bash, which this path does not use:
            # native Bash is disallowed here and a sub-agent's "Bash" is Dream's run_bash (subagents.py).
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        },
        stderr=stderr,
    )


_STEER_PENDING = "Sent. Claude reads it as soon as its current step finishes."


# DREAM-137: a consultation may not convene the Council again from inside itself.
CONSULT_DISALLOWED = [config.tool_id("consult"), config.tool_id("council")]


# DREAM-137: Dream tools that reach the owner -- a form or question whose answer becomes the main
# session's next prompt, a page, card or widget in the owner's Studio, JS in the owner's open
# view, the Studio's shared hidden frame. Read-only on the main path, refused in every consult.
CONSULT_OWNER_FACING = frozenset({
    *SESSION_AUTOMATION_TOOLS,
    "questions_v2", "ask_user_input", "suggest_research", "visual_check", "image_search",
    "eval_js_user_view", "screenshot_user_view", "done", "show_html", "show_to_user", "eval_js",
    "get_webview_logs", "multi_screenshot", "present_fs_item_for_download", "visualize_show_widget",
    "save_screenshot", "end_conversation",
    # offer cards: they also spend the main session's once-per-session offer (plugin_tools._OFFERED)
    "suggest_plugin_install", "suggest_skills",
    # view_image mirrors what it looks at into the owner's pane; a consult views images with Read
    "view_image",
    "chart_display_v0", "comparison_card_display_v0", "featured_card_display_v0", "itinerary_display_v0",
    "link_preview_display_v0", "options_card_display_v0", "places_list_display_v0",
    "product_carousel_display_v0", "quiz_display_v0", "step_card_display_v0", "translation_display_v0",
})


def _session_tools() -> dict | None:
    """The main path's Dream tool bundle of the bound session, as the engine sets it."""
    from ...tools.context import ctx
    try:
        return getattr(ctx(), "claude_tools", None)
    except RuntimeError:
        return None


def consult_permission(mode: str, workspace: str, preapproved=(), execution=None):
    """The permission callback of a Claude consultation, which has no owner to ask.

    Dream's policy decides as on the main path, in the consult's mode: what the main
    path runs without a prompt runs; what it would ask the owner about, or denies, is
    refused with the reason. So plan and ask are read-only, and accept-edits/auto may
    write inside the workspace.

    One departure from the main path: Dream's own-mind tools (the session's plan, todos,
    skills, tasks, title, notes and memories), free in every mode there, belong to the
    main session. A consult may add a memory with ``remember`` in accept-edits/auto and
    is refused every other one in every mode, so the prompt optimizer (plan) gets none.
    Tools that reach the owner (CONSULT_OWNER_FACING) are refused in every mode."""
    from pathlib import Path

    from .. import policy

    async def decide(tool_name, tool_input, context):
        if policy._short(tool_name) in CONSULT_OWNER_FACING:
            return PermissionResultDeny(message="Not run: a consultation cannot show things to or ask the owner.")
        if tool_name in preapproved:
            return PermissionResultAllow()
        if policy.capability(tool_name) == policy.MEMORY:
            if policy._short(tool_name) == "remember" and mode in ("accept-edits", "auto"):
                return PermissionResultAllow()
            return PermissionResultDeny(message="Not run: a consultation may not change the main session's "
                                                "plan, todos, skills, tasks or memories.")
        scope, _ = execution() if execution is not None else (None, None)
        # No shell sandbox (2026-10-11): decide as run_bash itself does, without the sandbox probe's evidence; a
        # read-only command it would ask about is refused here with the reason, not later as "approval required".
        decision, reason = policy.decide(tool_name, tool_input, mode, Path(workspace), execution_scope=scope)
        if decision == "allow":
            return PermissionResultAllow()
        why = reason or decision
        if decision == "ask":
            return PermissionResultDeny(message=f"Not run: a consultation cannot ask the owner ({why}).")
        return PermissionResultDeny(message=f"Not run: blocked by Dream's policy ({why}).")

    return decide


def consult_options(*, system_prompt: str, cwd: str, mode: str | None, model, effort,
                    extra_servers: dict | None = None, extra_allowed=()) -> ClaudeAgentOptions:
    """A Claude consultation runs like the main-model Claude path (DREAM-137): the same
    options, the session's Dream tool server, and Dream's policy in the consult's mode
    (no mode runs as ask) in place of the owner's approval prompts, except that the main
    session's own-mind tools are not the consult's (see consult_permission)."""
    from ..subagents import subagents

    from .. import policy

    tools = _session_tools()
    servers = dict(extra_servers or {})
    preapproved = list(extra_allowed)
    execution = None
    if tools:
        servers[config.MCP_SERVER_NAME] = tools["server"]
        # Only the read-only exempt tools are pre-approved; the session's own-mind tools
        # go to consult_permission, which refuses them (see there).
        preapproved = [tool for tool in tools["exempt_tool_ids"]
                       if policy.capability(tool) == policy.READONLY
                       and policy._short(tool) not in CONSULT_OWNER_FACING] + preapproved
        execution = tools.get("execution")
    return sdk_options(
        system_prompt=system_prompt, mcp_servers=servers, preapproved_tool_ids=preapproved,
        agents=subagents(), can_use_tool=consult_permission(mode or "ask", cwd, preapproved, execution),
        model=model, effort=effort, cwd=cwd, disallowed_tools=CONSULT_DISALLOWED,
    )


def consult_provenance(cwd: str, mode: str | None, *, dream_tools: bool) -> dict:
    """How a Claude consultation ran, stored under the key DREAM-136's CLI rows use."""
    scope = ("Claude built-ins Read/Glob/Grep/LS/NotebookRead/TodoWrite (images through Read), Write/Edit by mode, "
             "and the session's Dream tool server (web_search, browse, media_read, run_bash, ...) as on the main path, "
             "except consult, council and the tools that show things to or ask the owner" if dream_tools else
             "Claude built-ins only: no Dream session tools were bound (no web or shell); consult and council "
             "are unavailable")
    return {
        "isolation": "none: runs like the main-model Claude path",
        "configuration": "the main Claude path's SDK options: Dream's own guidance and tools, no settings "
                         "sources, hooks off, strict MCP",
        "tool_scope": scope,
        "cwd": cwd,
        "permission_mode": mode or "ask",
        "sdk_permission_mode": "default",
        "without_asking": "what Dream's policy allows in this mode without a prompt, except the main session's "
                          "plan, todos, skills, tasks and memories (only remember, in accept-edits/auto) and "
                          "every tool that shows things to or asks the owner; "
                          "anything it would ask the owner about is refused",
        "credentials": "owner's own sign-in, used in place",
    }


# DREAM-140, the owner's decision: the Claude advisor and SDK reviewer run like Claude Code in
# VS Code (the owner's settings, Claude Code's prompt and native tools), LOOSER than Dream's own
# main Claude path. The prompt optimizer keeps consult_options above.
CLAUDE_CODE_PERMISSION_MODES = {"plan": "plan", "ask": "plan", "accept-edits": "acceptEdits",
                                "auto": "bypassPermissions"}
_EDIT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})


def _mcp_tool_names(tool_name: str) -> set[str]:
    """Every tool name `mcp__<server>__<tool>` can stand for. A server name may itself hold "__", so each "__"
    after the prefix -- overlapping ones too, for a server name ending in "_" -- may be the one that ends it
    (DREAM-148, the DREAM-140 gate's note): `mcp__my__bridge__consult` is `consult` on `my__bridge` as well as
    `bridge__consult` on `my`."""
    rest = tool_name.removeprefix("mcp__")
    return {rest[i + 2:] for i in range(len(rest) - 1) if rest.startswith("__", i)}


def claude_code_refusal(tool_name: str, mode: str) -> str | None:
    """Why a consultation may not run this tool whatever Claude Code's own rules say, or None.

    Dream's tools are matched by name on ANY MCP server, so a Dream bridge registered in the
    owner's Claude config under another name is caught too -- a server name holding "__" included:
    every reading of the name is checked, and one guarded reading refuses the call."""
    from .. import policy

    if tool_name.startswith("mcp__"):
        shorts = _mcp_tool_names(tool_name)
        if shorts & {"consult", "council"}:
            return "a consultation may not convene the Council again"
        if shorts & CONSULT_OWNER_FACING:
            return "a consultation cannot show things to or ask the owner"
        if any(policy.capability(config.tool_id(short)) == policy.MEMORY
               and not (short == "remember" and mode in ("accept-edits", "auto")) for short in shorts):
            return "a consultation may not change the main session's plan, todos, skills, tasks or memories"
    elif tool_name in _EDIT_TOOLS and CLAUDE_CODE_PERMISSION_MODES.get(mode, "plan") == "plan":
        return "plan mode is read-only"
    return None


def claude_code_options(*, system_prompt: str, cwd: str, mode: str | None, model, effort,
                        extra_servers: dict | None = None, extra_allowed=(), owner_settings: bool = True) -> ClaudeAgentOptions:
    """Claude Code's own posture for a consultation: the owner's user/project/local settings
    (CLAUDE.md, hooks, MCP servers, plugins, permission rules), Claude Code's preset prompt with
    ``system_prompt`` appended, its native tools, and a permission mode mapped from Dream's (no
    mode runs as ask). Dream's tool server is not attached. A consult has no UI, so whatever
    Claude Code would prompt the owner for is refused; a PreToolUse hook, which runs even under
    bypassPermissions, keeps claude_code_refusal's guards in every mode. ``owner_settings=False`` (Sleepwalk,
    DREAM-157) loads no user, project or local settings: no CLAUDE.md, hooks, MCP servers or plugins."""
    from claude_agent_sdk import HookMatcher

    mode = mode or "ask"
    preapproved = list(extra_allowed)

    async def decide(tool_name, tool_input, context):
        reason = claude_code_refusal(tool_name, mode)
        if reason is None and tool_name in preapproved:
            return PermissionResultAllow()
        return PermissionResultDeny(message=f"Not run: {reason or 'a consultation cannot ask the owner (Claude Code would prompt)'}.")

    async def guard(input_data, tool_use_id, context):
        reason = claude_code_refusal(str(input_data.get("tool_name", "")), mode)
        if reason is None:
            return {}  # no decision: Claude Code's own rules apply
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": f"Not run: {reason}."}}

    from ..cli_review import CLAUDE_SIGN_IN, runner_env
    return ClaudeAgentOptions(
        system_prompt={"type": "preset", "preset": "claude_code", "append": system_prompt},
        max_buffer_size=SDK_MAX_BUFFER,
        tools={"type": "preset", "preset": "claude_code"},
        setting_sources=["user", "project", "local"] if owner_settings else [],
        mcp_servers=dict(extra_servers or {}),
        allowed_tools=preapproved,
        disallowed_tools=list(CONSULT_DISALLOWED),
        permission_mode=CLAUDE_CODE_PERMISSION_MODES.get(mode, "plan"),
        can_use_tool=decide,
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[guard])]},
        cwd=cwd,
        model=model,
        effort=effort,
        # The SDK adds this to the parent's environment; an isolated run blanks everything outside the allowlist.
        env={**({} if owner_settings else {k: "" for k in os.environ if k not in runner_env(CLAUDE_SIGN_IN) and k != "CLAUDE_CODE_ENTRYPOINT"}),
             "CLAUDE_AGENT_SDK_CLIENT_APP": f"dream/{__version__}"},
    )


def claude_code_provenance(cwd: str, mode: str | None) -> dict:
    """How a Claude consultation ran under claude_code_options."""
    sdk_mode = CLAUDE_CODE_PERMISSION_MODES.get(mode or "ask", "plan")
    return {
        "isolation": "none: runs like Claude Code (owner's settings)",
        "configuration": "Claude Code's preset system prompt with Dream's text appended; the owner's user, "
                         "project and local settings (CLAUDE.md, hooks, MCP servers, plugins, permission rules)",
        "tool_scope": "Claude Code's native tools (Bash, WebSearch, WebFetch, Read incl. images, Write, Edit, "
                      "Glob, Grep, ...) and the owner's MCP servers; Dream's tool server is not attached; "
                      "consult, council, Dream's session-state tools and the tools that show things to or ask "
                      "the owner are refused on any MCP server",
        "cwd": cwd,
        "permission_mode": mode or "ask",
        "sdk_permission_mode": sdk_mode,
        "without_asking": f"what Claude Code runs without a prompt in {sdk_mode} under the owner's permission "
                          "rules; anything it would prompt the owner for is refused",
        "credentials": "owner's own sign-in, used in place",
    }


def _merged_usage(first, second):
    """Token usage of two SDK turns added up (DREAM-572): counts are summed, anything else is the later turn's."""
    if not isinstance(first, dict):
        return second
    if not isinstance(second, dict):
        return dict(first)
    merged = dict(second)
    for key, value in first.items():
        other = merged.get(key)
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and isinstance(other, (int, float)) and not isinstance(other, bool)):
            merged[key] = value + other
        elif key not in merged:
            merged[key] = value
    return merged


class AnthropicBackend(Backend):
    provider_label = "Claude · Anthropic"
    supports_reconnect = True
    _agent_slots: "_AgentSlots | None" = None   # no limit, no hold, for an instance built without __init__
    _retired_client = None
    _connection_owner = None
    _lifecycle_busy = False
    _turn_active = False
    provider_session_id: str | None = None

    def __init__(
        self,
        *,
        system_prompt: str,
        mcp_server: Any,
        preapproved_tool_ids: list[str],
        agents: dict[str, Any] | None,
        permission_cb: PermissionCallback | None,
        model: str | None,
        stderr_cb=None,
        cwd: str | None = None,
        activity_emit=None,
        local_helpers=None,
    ) -> None:
        self.system_prompt = system_prompt
        # DREAM-212: where the sub-agents' Nested rows go (the Engine's background emitter; None: no view, none sent).
        self.activity_emit = activity_emit
        self._cards: _SubagentCards | None = None
        # DREAM-213: the session's local helpers (delegate_local), whose workers the owner's controls reach.
        self.local_helpers = local_helpers
        if local_helpers is not None:
            # delegate_local uses a separate HTTP worker backend. Give the
            # session-owned helper the same frozen standing rules as SDK workers.
            capture = getattr(local_helpers, "capture_standing_rules", None)
            if capture is not None:
                capture(system_prompt, workspace=cwd)
        self.mcp_server = mcp_server
        # ONLY the exempt Dream tools (read-only + own-mind memory) are pre-approved
        # here. Mutating Dream tools and every self-built custom tool are omitted, so
        # the SDK routes them to can_use_tool → the mode policy. Pre-approving all of
        # them (the old behavior) let plan mode and workspace isolation be bypassed.
        self.preapproved_tool_ids = preapproved_tool_ids
        # Snapshot standing rules when the session is constructed. Agent definitions may
        # be shared between sessions, so never mutate a supplied definition in place.
        from dataclasses import replace
        from ..instructions import worker_prompt
        self.agents = ({name: replace(definition, prompt=worker_prompt(
            definition.prompt, system_prompt, workspace=cwd, agent=name))
            for name, definition in agents.items()} if agents else agents)
        self.permission_cb = permission_cb
        self.model = model
        self.stderr_cb = stderr_cb
        self.cwd = cwd
        self.client: ClaudeSDKClient | None = None
        self._effort = None
        self._budget_failures: list[str] | None = None
        # DREAM-447: messages the owner sent while Claude was working, by the uuid Claude echoes when it reads each
        # ({uuid: (receipt id, text)}); whether the running turn still takes one; turns Dream stopped reading before
        # their result (drained before the next prompt); and messages a stop cancelled unread (said next turn).
        self._steers: dict[str, tuple[str, str]] = {}
        self._accepting_steers = False
        self._unread_turns = 0
        self._maybe_followup = False
        self._undelivered: list[str] = []
        # The owner's max agents, taken when the session connects (_agent_slots); None: no limit, no hold.
        self._agent_slots: _AgentSlots | None = None

    async def _permission_handler(self, tool_name, tool_input, context):
        from ...telemetry.runtime import RunLimit
        from ..policy import _short
        if _short(tool_name) in SESSION_AUTOMATION_TOOLS:
            if getattr(context, 'agent_id', None) is not None:
                return PermissionResultDeny(message='Session scheduling is available to the lead only, not a delegated worker.')
        slots = self._agent_slots
        if slots is not None and tool_name in SUBAGENT_TOOLS:
            # Dream's own ask rule brought this launch here (max agents): the CLI allows a launch without asking in this
            # mode, so Dream allows it too -- after its turn in line when the lead launched it. A sub-agent's own
            # launch goes at once: holding it while its parent holds a slot could hold both forever.
            call = getattr(context, "tool_use_id", None)
            if getattr(context, "agent_id", None) is None and isinstance(call, str) and call:
                agent = tool_input.get("subagent_type") if isinstance(tool_input, dict) else None
                text = f"Waiting its turn ({len(slots.running)} of {slots.limit} running at once: your max agents)"
                if await slots.acquire(call, waiting=lambda: self._card("queued", call, agent, text)):
                    self._card("admitted", call)
            return PermissionResultAllow()
        if self.permission_cb is None:
            return PermissionResultDeny(message="No permission handler is attached.")
        budget_failures = getattr(self, "_budget_failures", None)
        try:
            ok = await self.permission_cb(tool_name, tool_input)
        except RunLimit as exc:
            if budget_failures is not None:
                budget_failures.append(str(exc))
            return PermissionResultDeny(message=str(exc))
        except Exception as exc:   # Dream's own refusal or a failing check -- not the owner's No (DREAM-085)
            from ..permission_refusal import refusal_text
            return PermissionResultDeny(message=refusal_text(exc))
        return PermissionResultAllow() if ok else PermissionResultDeny(message="Declined by the user.")

    def _card(self, update: str, *args) -> None:
        """A sub-agent card's row from outside the turn's stream (the permission callback); display only."""
        cards = self._cards
        if cards is None:
            return
        try:
            getattr(cards, update)(*args)
        except Exception:
            _LOG.exception("Nested card update %s failed; dropped", update)

    def _build_options(self) -> ClaudeAgentOptions:
        limit = self._agent_slots.limit if self._agent_slots is not None else None
        prompt = self.system_prompt
        if limit is not None and isinstance(prompt, str):
            prompt += (f"\n\n## Sub-agents at once\nAt most {limit} of your sub-agents (the Agent tool) run at the same "
                       "time in this session: the owner's limit. Launch as many as the job needs; the others wait their "
                       "turn and start as earlier ones finish.")
        options = sdk_options(
            system_prompt=prompt,
            mcp_servers={config.MCP_SERVER_NAME: self.mcp_server},
            preapproved_tool_ids=self.preapproved_tool_ids,
            agents=self.agents,
            can_use_tool=self._permission_handler,
            model=self.model,
            effort=self._effort,
            cwd=str(self.cwd or config.ROOT),
            stderr=self.stderr_cb,
            agent_limit=limit,
        )
        # Use the same installed CLI as sign-in/native panes. The SDK prefers
        # its older bundled executable, which can refuse newer account models.
        from ..cli_discovery import find_cli, node_child_env
        executable = find_cli('claude')
        if executable is not None:
            options.cli_path = executable
            child_env = node_child_env('claude', executable)
            if child_env is not None:
                options.env['PATH'] = child_env['PATH']
        return options

    async def connect(self) -> None:
        if self._lifecycle_busy or self._turn_active:
            raise RuntimeError("Claude connection is busy; wait for the current operation to finish.")
        if self.client is not None or self._retired_client is not None:
            raise RuntimeError("Claude already owns a connection. Use /reconnect to repair it.")
        self._lifecycle_busy = True
        try:
            await self._connect_client()
        finally:
            self._lifecycle_busy = False

    @property
    def connection_state(self) -> str:
        if self._lifecycle_busy:
            return "connecting"
        return "connected" if self.client is not None else "disconnected"

    def _connection_lost(self) -> None:
        # Keep the resource for explicit cleanup in its owning task, but never
        # offer the dead client to another prompt/model-control request.
        if self.client is not None:
            self._retired_client, self.client = self.client, None

    def _check_connection_owner(self) -> None:
        if self._connection_owner is not None and self._connection_owner is not asyncio.current_task():
            raise RuntimeError("Reconnect must run in the task that opened Claude's connection.")

    async def _connect_client(self, *, resume: str | None = None) -> None:
        self._agent_slots = _agent_slots()      # the owner's max agents for this session's CLI (its ask rule)
        options = self._build_options()
        if resume:
            options.resume = resume
        candidate = ClaudeSDKClient(options)
        self._connection_owner = asyncio.current_task()
        try:
            await candidate.connect()
        except BaseException as exc:
            self._retired_client = candidate
            try:
                await candidate.disconnect()
            except BaseException as cleanup:
                exc.add_note(f"Claude connection cleanup failed ({type(cleanup).__name__}); /reconnect can retry cleanup.")
            else:
                self._retired_client = None
                self._connection_owner = None
            raise
        self.client = candidate

    async def reconnect(self, *, allow_fresh: bool = False) -> dict[str, Any]:
        """Repair the transport; allow_fresh is the owner's explicit fresh-context choice."""
        if self._lifecycle_busy or self._turn_active:
            raise RuntimeError("Claude is still processing a turn or connection operation; stop it before reconnecting.")
        self._check_connection_owner()
        session_id = None if allow_fresh else self.provider_session_id
        if not session_id and not allow_fresh:
            raise ValueError("Claude has not reported a resumable session ID. Use /reconnect fresh to open a new "
                             "provider context. Dream history is retained; no previous prompt is replayed.")
        self._lifecycle_busy = True
        try:
            await self._disconnect_client()
            await self._connect_client(resume=session_id)
            if allow_fresh:
                self.provider_session_id = None
        finally:
            self._lifecycle_busy = False
        return {
            "resumed": False,
            "resume_requested": bool(session_id),
            "provider_session_id": session_id,
            "message": ("Claude reconnected; resuming the recorded provider session was requested. "
                        "Continuity is not confirmed until Claude reports that session again. "
                        if session_id else "Claude reconnected with a fresh provider context. Dream history is retained. ")
                       + "No prompt or tool action was replayed. Send your next instruction when ready.",
        }

    def apply_worker_cap(self) -> None:
        """The owner saved max agents (Studio, /settings): a session that started with a limit holds its launches by
        the new one from now (cleared: none is held). One that started without has no rule in its CLI to hold a
        launch by; the limit applies from its next start."""
        if self._agent_slots is None:
            return
        from ..settings import max_agents
        try:
            self._agent_slots.set_limit(max_agents())
        except ValueError:
            return

    async def ask(self, prompt: str) -> AsyncIterator[Event]:
        if self._lifecycle_busy or self._turn_active:
            raise RuntimeError("Claude is already processing a turn or connection operation.")
        if self.client is None:
            raise ProviderDisconnectedError("Claude is disconnected. Use /reconnect; no prompt was sent.")
        self._turn_active = True
        sent = settled = False
        try:
            import types
            inherited_exception = sys.exception()
            if self._unread_turns or self._maybe_followup:
                await self._drain_unread()
            if self._undelivered:
                missed, self._undelivered = self._undelivered, []
                for text in missed:
                    yield Event("system", "Claude was stopped before it read your message: \u201c"
                                + (text if len(text) <= 200 else text[:199] + "\u2026")
                                + "\u201d. It was not delivered; send it again if you still want it.")
            budget_failures: list[str] = []
            self._budget_failures = budget_failures
            try:
                await self.client.query(prompt)
            except BaseException:
                if self._budget_failures is budget_failures:
                    self._budget_failures = None
                raise
            sent = True
            self._accepting_steers = True
            tool_by_id: dict[str, str] = {}
            last_request_context = None
            # DREAM-212: this turn's sub-agents as Nested cards. Display only (gate round 1, finding 3): a fault in them is
            # logged and that update dropped, never raised into the lead's turn; a cancellation, not an Exception, still
            # goes through.
            try:
                cards = self._cards = _SubagentCards(self.activity_emit)
            except Exception:
                _LOG.exception("Nested cards unavailable for this turn")
                cards = self._cards = None

            def mapped(update, *args):
                if cards is None:
                    return
                try:
                    getattr(cards, update)(*args)
                except Exception:
                    _LOG.exception("Nested card update %s failed; dropped", update)

            slots = self._agent_slots

            def slot_done(block, result) -> None:
                """Max agents: a launch's result frees its slot -- unless it is a background receipt, whose task's end
                does (slot_task). Not display: a launch in line waits for this."""
                if slots is None or block.tool_use_id not in slots.running:
                    return
                if not block.is_error and (result.get("status") == "async_launched" if isinstance(result, dict)
                                           else content_to_text(block.content).startswith("Async agent launched successfully")):
                    slots.background(block.tool_use_id, result.get("agentId") if isinstance(result, dict) else None)
                else:
                    slots.release(block.tool_use_id)

            def slot_task(msg) -> None:
                """Max agents: which launch an SDK task is, and a background launch's end."""
                if slots is None:
                    return
                if isinstance(msg, TaskStartedMessage):
                    slots.task_started(msg.task_id, msg.tool_use_id)
                elif isinstance(msg, (TaskNotificationMessage, TaskUpdatedMessage)):
                    status = (msg.status if isinstance(msg, TaskNotificationMessage)
                              else msg.status or (msg.patch or {}).get("status"))
                    if status in ("completed", "failed", "stopped", "killed"):
                        slots.task_ended(getattr(msg, "task_id", None), getattr(msg, "tool_use_id", None))
            response = self.client.receive_response()
            result = None
            earlier = None      # DREAM-447: the result before a follow-up turn for a message Claude had not read
            failure = None
            failures = []
            closing = False
            read_cancels = []

            @types.coroutine
            def observe(awaitable, cancellations):
                iterator = awaitable.__await__()
                try:
                    value = next(iterator)
                    while True:
                        pending = None
                        try:
                            sent = yield value
                        except BaseException as exc:
                            pending = exc
                        # Forward outside the handler to preserve provider contexts.
                        if isinstance(pending, GeneratorExit):
                            close = getattr(iterator, 'close', None)
                            if close is not None:
                                close()
                            raise pending
                        if pending is not None:
                            if isinstance(pending, asyncio.CancelledError):
                                cancellations[:] = [pending]
                            throw = getattr(iterator, 'throw', None)
                            if throw is None:
                                raise pending
                            value = throw(pending)
                        else:
                            value = next(iterator) if sent is None else iterator.send(sent)
                except StopIteration as finished:
                    return finished.value

            try:
                iterator = aiter(response)
                while True:
                    read_cancels = []
                    try:
                        msg = await observe(anext(iterator), read_cancels)
                    except StopAsyncIteration:
                        if result is not None and self._steers and self.client is not None:
                            # DREAM-447: the turn ended before Claude read a message the owner sent; the CLI now
                            # runs a follow-up turn for it. That turn is the rest of this one.
                            if result.get("is_error"):
                                yield Event("system", "Claude's turn ended with a problem; it is now answering the "
                                                      "message you sent while it worked.")
                            await observe(response.aclose(), read_cancels)
                            response = self.client.receive_response()
                            iterator = aiter(response)
                            earlier, result, settled = result, None, False
                            continue
                        break
                    read_cancels = []
                    if getattr(msg, "parent_tool_use_id", None):
                        mapped("message", msg)   # a sub-agent's output: its Nested card, never the lead's events
                        continue
                    if isinstance(msg, StreamEvent):
                        self._remember_session(getattr(msg, "session_id", None))
                        ev = msg.event or {}
                        if ev.get("type") == "content_block_delta":
                            d = ev.get("delta", {})
                            if d.get("type") == "text_delta":
                                yield Event("text_delta", d.get("text", ""))
                            elif d.get("type") == "thinking_delta":
                                yield Event("thinking_delta", d.get("thinking", ""))
                    elif isinstance(msg, AssistantMessage):
                        # DREAM-640: the model the provider says produced this reply. The lead's own only: a
                        # sub-agent's reply has a parent tool call, and the SDK's synthetic messages name none.
                        if getattr(msg, "parent_tool_use_id", None) is None:
                            self._note_reported_model(getattr(msg, "model", None))
                        # ResultMessage usage covers every tool round; only an
                        # individual assistant response describes one context window.
                        usage = getattr(msg, "usage", None)
                        counts = [usage.get(key, 0) for key in (
                            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"
                        )] if isinstance(usage, dict) and "input_tokens" in usage else []
                        last_request_context = (sum(counts) if counts and all(
                            type(value) is int and value >= 0 for value in counts) else None)
                        text_parts: list[str] = []
                        for block in msg.content:
                            if isinstance(block, TextBlock):
                                text_parts.append(block.text)
                            elif isinstance(block, ToolUseBlock):
                                tool_by_id[block.id] = block.name
                                mapped("tool_use", block)    # a launch's card opens before this event can close the turn
                                yield Event("tool_use", {"name": block.name, "input": block.input, "id": block.id})
                            elif isinstance(block, ThinkingBlock):
                                pass
                        full = "".join(text_parts).strip()
                        if full:
                            yield Event("assistant_done", full)
                    elif isinstance(msg, UserMessage):
                        echoed = getattr(msg, "uuid", None)
                        read = self._steers.pop(echoed, None) if isinstance(echoed, str) else None
                        if read is not None:
                            # The CLI's echo: the model has now been given this message.
                            yield Event("steering", {"id": read[0], "status": "submitted",
                                                     "say": f"Claude has read {read[2]}."})
                        if isinstance(msg.content, list):
                            answers = sum(isinstance(block, ToolResultBlock) for block in msg.content)
                            for block in msg.content:
                                if isinstance(block, ToolResultBlock):
                                    # A sub-agent's card ends before the lead reads its result -- or, for the receipt of a
                                    # background launch (the message's tool_use_result), stays open (gate round 1).
                                    mapped("tool_result", block, msg.tool_use_result if answers == 1 else None)
                                    slot_done(block, msg.tool_use_result if answers == 1 else None)
                                    name = tool_by_id.get(block.tool_use_id, "tool")
                                    yield Event("tool_result", {
                                        "name": name,
                                        "content": content_to_text(block.content),
                                        "is_error": bool(block.is_error),
                                        "id": block.tool_use_id,  # correlate to its tool_use
                                    })
                    elif isinstance(msg, ResultMessage):
                        self._remember_session(getattr(msg, "session_id", None))
                        settled = True
                        if not self._steers:
                            self._accepting_steers = False   # in the same step as reading the result: none arrives late
                        result = {
                            "is_error": msg.is_error,
                            "num_turns": msg.num_turns,
                            "duration_ms": msg.duration_ms,
                            "total_cost_usd": msg.total_cost_usd,
                            "subtype": msg.subtype,
                            "usage": msg.usage,
                            "usage_scope": "turn",
                            "context_tokens": last_request_context,
                            "api_error_status": getattr(msg, "api_error_status", None),
                            "terminal_reason": getattr(msg, "terminal_reason", None),
                        }
                        if earlier is not None:
                            for key in ("num_turns", "duration_ms", "total_cost_usd"):
                                if (isinstance(result.get(key), (int, float)) and isinstance(earlier.get(key), (int, float))
                                        and not isinstance(result[key], bool) and not isinstance(earlier[key], bool)):
                                    result[key] += earlier[key]
                            # DREAM-572: the tokens of the turn before the follow-up were dropped; they are spent.
                            result["usage"] = _merged_usage(earlier.get("usage"), result.get("usage"))
                        if msg.is_error:
                            details = getattr(msg, 'errors', None)
                            if not isinstance(details, list):
                                details = []
                            details = [value[:1000] for value in details[:3] if isinstance(value, str) and value.strip()]
                            report = getattr(msg, 'result', None)
                            if not details and isinstance(report, str) and report.strip():
                                details = [report[:1000]]
                            if details:
                                result['provider_errors'] = details
                    elif isinstance(msg, SystemMessage):
                        if msg.subtype == "init" and isinstance(msg.data, dict):
                            self._remember_session(msg.data.get("session_id"))
                            self._note_reported_model(msg.data.get("model"))    # what the Claude runtime resolved
                        mapped("system", msg)   # the SDK's task messages end background sub-agents' cards (gate round 1)
                        slot_task(msg)
            except BaseException as exc:
                failure = exc
                failures.append((exc, read_cancels[0] if read_cancels else None))
                closing = isinstance(exc, GeneratorExit)
            finally:
                # Own just this response, in the task that entered it. The connected
                # SDK client survives turns; receive_response stops at its first result.
                close_cancels = []
                try:
                    await observe(response.aclose(), close_cancels)
                except BaseException as exc:
                    failures.append((exc, close_cancels[0] if close_cancels else None))
                    if failure is None or isinstance(failure, GeneratorExit):
                        failure = exc
                finally:
                    if self._budget_failures is budget_failures:
                        self._budget_failures = None
                    if slots is not None:
                        slots.reset()                # max agents: nothing of this turn holds a slot into the next
                    # DREAM-212: every sub-agent card ends with the turn -- interrupted when the turn was cancelled or
                    # closed, failed when it ended before that sub-agent's result came back.
                    mapped("close", failure is not None and not isinstance(failure, Exception))

            if failure is not None:
                connection_lost = any(isinstance(exc, (CLIConnectionError, ProcessError)) for exc, _ in failures)
                if connection_lost:
                    self._connection_lost()
                # Keep both boundary exceptions: explicit close can replace a new
                # cancellation even after an earlier read fault. Context inherited
                # from a caller's recovery handler belongs to the previous request.
                seen = set()
                # Reserve room for both boundary failures before their contexts,
                # so a long read error cannot hide a later cleanup failure.
                details = [f"{type(exc).__name__}: {str(exc)[:120]}" for exc, _ in failures]
                cancellation = None
                for boundary_error, injected in failures:
                    if cancellation is None and isinstance(boundary_error, asyncio.CancelledError):
                        cancellation = boundary_error
                    cause = boundary_error
                    while (cause is not None and cause is not inherited_exception
                           and id(cause) not in seen):
                        seen.add(id(cause))
                        if cancellation is None and cause is injected:
                            cancellation = cause
                        if cause is not boundary_error:
                            details.append(f"{type(cause).__name__}: {str(cause)[:120]}")
                        details.extend(str(note)[:120] for note in getattr(cause, "__notes__", ()))
                        cause = cause.__context__
                diagnostic = json.dumps("; ".join(details)[:500])
                if cancellation is not None:
                    if any(exc is not cancellation for exc, _ in failures):
                        cancellation.add_note("SDK response cleanup failed: " + diagnostic)
                    raise cancellation
                if closing or not isinstance(failure, Exception):
                    raise failure
                error = "SDK response failed: " + diagnostic
                if connection_lost:
                    error += " Claude is disconnected. Use /reconnect; nothing was replayed."
            elif result is None:
                self._connection_lost()
                error = ("SDK response ended without a terminal result. Review the partial results before continuing. "
                         "Claude is disconnected. Use /reconnect; nothing was replayed.")
            elif (result["is_error"] or result["subtype"] != "success"
                  or result["terminal_reason"] not in (None, "completed")):
                subtype = json.dumps(str(result["subtype"])[:120])
                reason = json.dumps(str(result["terminal_reason"])[:120])
                error = (f"SDK turn incomplete. Reported subtype: {subtype}; terminal reason: {reason}. "
                         "Review the partial results before continuing.")
                if result.get('provider_errors'):
                    error += ' Provider report: ' + json.dumps(result['provider_errors'], ensure_ascii=True)
            else:
                error = None
            if budget_failures:
                budget_error = budget_failures[0]
                error = f"{error} {budget_error}" if error else budget_error
            if result is not None:
                if error:
                    # Keep raw provider fields and accounting, but make contradictory
                    # or unsettled completion rejectable by existing consumers.
                    result["is_error"] = True
                    result["completion_error"] = error
                yield Event("result", result)
            if error:
                yield Event("error", error)
        except (CLIConnectionError, ProcessError) as exc:
            self._connection_lost()
            raise ProviderDisconnectedError("Claude's connection ended. Use /reconnect to repair it. "
                                            "Review partial results before continuing; nothing was replayed.") from exc
        finally:
            self._turn_active = False
            self._accepting_steers = False
            if self._steers:
                # Sent to Claude but not read when this turn stopped: cancelled with the interrupt, said next turn.
                self._undelivered.extend(entry[1] for entry in self._steers.values())
                self._steers.clear()
                self._maybe_followup = self.client is not None
            if sent and not settled and self.client is not None:
                self._unread_turns += 1      # stopped before its result: read off before the next prompt

    async def steer_live(self, text: str, identifier: str, *, label: str = "your message") -> dict:
        """DREAM-447: hand Claude a message from the owner while it is working.

        The owner, 2026-11-14: [feedback]. A message sent during a Claude turn
        waited in Dream until the whole turn ended, which can be half an hour. The CLI itself takes a user message
        at any time and gives it to the model as soon as the running tool calls finish, or starts a follow-up turn
        for it if the turn ends first (observed live 2026-11-14 on CLI 2.1.325, SDK 0.2.152: one result in the first
        case, a second result in the other). Each message carries a uuid; with --replay-user-messages the CLI echoes
        it back when the model has been given it, which is the receipt `ask` reports."""
        import uuid
        if not self._turn_active or not self._accepting_steers or self.client is None:
            raise ValueError("Claude is not in a turn that can take a message now. Use Send.")
        try:
            key = str(uuid.UUID(hex=identifier))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Steering receipt ID is invalid.") from None
        if key in self._steers:
            if self._steers[key][1] != text:
                raise ValueError("Steering receipt ID already belongs to different text.")
            return {"id": identifier, "status": "pending", "duplicate": True, "say": _STEER_PENDING}
        if len(self._steers) >= 8:
            raise ValueError("Claude already has 8 unread messages from you. Wait for it to read them.")
        # Registered before the write: the turn does not end while a message Claude has not read is on its way.
        self._steers[key] = (identifier, text, label)

        async def one():
            yield {"type": "user", "message": {"role": "user", "content": text}, "parent_tool_use_id": None, "uuid": key}

        try:
            await self.client.query(one())
        except BaseException as exc:
            self._steers.pop(key, None)
            if isinstance(exc, CLIConnectionError):
                self._connection_lost()
                raise ProviderDisconnectedError("Claude is disconnected. Use /reconnect; your message was not sent.") from exc
            raise
        return {"id": identifier, "status": "pending", "say": _STEER_PENDING}

    async def _interrupt_client(self) -> None:
        """Stop the running turn; with messages the model has not read, cancel those too (the CLI otherwise runs a
        follow-up turn for them that nobody is reading). The Python SDK's interrupt() has no such option yet, so the
        same control request is sent with it; an older CLI ignores the extra field."""
        send = getattr(getattr(self.client, "_query", None), "_send_control_request", None)
        if (self._steers or self._undelivered) and callable(send):
            try:
                await send({"subtype": "interrupt", "cancel_queued": True})
                return
            except CLIConnectionError:
                raise
            except Exception:
                _LOG.exception("Interrupt with cancel_queued failed; sending a plain interrupt")
        await self.client.interrupt()

    async def _drain_unread(self) -> None:
        """Read off what a stopped turn left behind before the next prompt is sent.

        Dream stops reading a turn the owner stops, then interrupts it; the CLI still ends that turn with a result,
        which stays in the SDK's buffer. Left there, the next turn read that stale result as its own and ended at
        once, and every later reply arrived one message late (observed live 2026-11-14)."""
        from contextlib import aclosing
        turns, self._unread_turns = self._unread_turns, 0
        followup, self._maybe_followup = self._maybe_followup, False
        client = self.client

        async def until_result(timeout, *, any_message=False):
            async def read():
                async with aclosing(client.receive_messages()) as stream:
                    async for message in stream:
                        if any_message or isinstance(message, ResultMessage):
                            return isinstance(message, ResultMessage)
                return None
            try:
                return await asyncio.wait_for(read(), timeout)
            except asyncio.TimeoutError:
                return None

        async def settle():
            if await until_result(4) is None:
                await self._interrupt_client()        # the stopped turn was never told to stop, or is slow to
                if await until_result(20) is None:
                    raise TimeoutError

        try:
            for _ in range(turns):
                await settle()
            if followup:
                # A message the model had not read may still have started a turn of its own (a CLI that does not
                # cancel queued messages): anything arriving now belongs to it.
                seen = await until_result(1.5, any_message=True)
                if seen is False:
                    await settle()
        except (CLIConnectionError, ProcessError) as exc:
            self._connection_lost()
            raise ProviderDisconnectedError("Claude's connection ended. Use /reconnect to repair it; "
                                            "nothing was replayed.") from exc
        except TimeoutError:
            self._connection_lost()
            raise ProviderDisconnectedError("Claude did not confirm that the stopped turn ended. Use /reconnect; "
                                            "no prompt was sent.") from None

    async def interrupt(self) -> None:
        if self.client is not None:
            try:
                await self._interrupt_client()
            except CLIConnectionError as exc:
                self._connection_lost()
                raise ProviderDisconnectedError("Claude is disconnected. Use /reconnect; nothing was replayed.") from exc

    def worker_control(self, action: str, run_id: Any = None, text: Any = None) -> dict[str, Any]:
        """DREAM-212: the SDK runs a Claude-led session's sub-agents itself, so Dream shows them (read-only cards) but
        cannot stop, pause, resume or message them. Checked as the OpenAI-compatible backends check first (an unknown
        action, Pause all with no worker, a malformed run id, a run id that is not a live worker here); then refused
        with that reason, as a ValueError, which /api/control answers as a 400 with the text. DREAM-213: a worker of
        the local helpers (delegate_local) is Dream's own, and its controls go to its helper; Pause all pauses them."""
        if action not in ("agent_stop", "agent_pause", "agent_resume", "agents_pause_all", "agent_message"):
            raise ValueError(f"Unknown worker action: {action!r}.")
        helpers = self.local_helpers
        live = self._cards.live() if self._cards is not None else []
        if action == "agents_pause_all":
            answered = helpers.control(action) if helpers is not None else None
            if answered is not None:
                return answered
            if not live:
                raise ValueError("No worker is running in this session; there is nothing to pause.")
            raise ValueError(WORKERS_REFUSAL)
        if not isinstance(run_id, str) or not 1 <= len(run_id) <= 100:
            raise ValueError("Choose a worker: run_id must be the run id its activity rows carry.")
        answered = helpers.control(action, run_id, text) if helpers is not None else None
        if answered is not None:
            return answered
        if run_id not in live:
            raise ValueError(f"No running worker has run id {run_id!r} in this session: it has finished, or it never "
                             "ran here.")
        raise ValueError(WORKER_REFUSAL)

    def _note_reported_model(self, said) -> None:
        """DREAM-640: keep the model the provider named, with the requested name it was named for."""
        from ..model_identity import usable
        said = usable(said)
        if said:
            self.reported_model, self.reported_for = said, self.model

    def model_identity(self) -> dict:
        """DREAM-640: {requested, reported, agrees}; see dream/core/model_identity.py."""
        from ..model_identity import identity
        return identity(self.model, getattr(self, "reported_model", None), getattr(self, "reported_for", None))

    async def set_model(self, model: str | None) -> None:
        if self._lifecycle_busy:
            raise RuntimeError("Wait for Claude's connection operation before changing its model.")
        if self.client is not None:
            try:
                await self.client.set_model(model)
            except CLIConnectionError as exc:
                self._connection_lost()
                raise ProviderDisconnectedError("Claude is disconnected. Use /reconnect before changing its model.") from exc
        self.model = model

    def set_effort(self, level: str | None) -> None:
        # SDK effort belongs to initial options. Engine recreates this backend
        # between turns when Council changes it on a connected session.
        self._effort = level

    async def context_usage(self) -> dict[str, Any] | None:
        if self.client is None:
            return None
        try:
            usage = await self.client.get_context_usage()
            return usage if isinstance(usage, dict) else getattr(usage, "__dict__", None)
        except CLIConnectionError:
            self._connection_lost()
            return None
        except Exception:
            return None

    async def disconnect(self) -> None:
        if self._lifecycle_busy or self._turn_active:
            raise RuntimeError("Stop the active Claude turn before disconnecting.")
        self._check_connection_owner()
        self._lifecycle_busy = True
        try:
            await self._disconnect_client()
        finally:
            self._lifecycle_busy = False

    async def _disconnect_client(self) -> None:
        self._connection_lost()
        if self._retired_client is not None:
            await self._retired_client.disconnect()
            self._retired_client = None
        self._connection_owner = None

    def _remember_session(self, value: Any) -> None:
        if (isinstance(value, str) and value and value.strip() == value and len(value) <= 256
                and not any(ord(c) < 32 or ord(c) == 127 for c in value)):
            self.provider_session_id = value
