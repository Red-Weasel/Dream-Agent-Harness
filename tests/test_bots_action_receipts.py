"""Concrete bot handlers journal attempts without retaining their private payloads."""
import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest
from claude_agent_sdk import SdkMcpTool

from dream.bots.action_receipts import ReceiptPersistenceError, wrap_action_receipt


def tool(handler, name="write_file"):
    return SdkMcpTool(name=name, description="fixture", input_schema={"type": "object"}, handler=handler)


def journal(events, *, fail=None):
    def record(event, **payload):
        if event == fail:
            raise OSError("private-secret-in-disk-error")
        events.append((event, payload))
        if event == "intent":
            return "a" * 32
    return record


async def test_success_records_only_tool_digest_and_disposition():
    events, effects = [], []
    async def handler(args):
        assert events[0][0] == "intent"
        effects.append(args)
        return {"content": [{"type": "text", "text": "private-result"}]}
    engine = SimpleNamespace(_bot_action_receipt=journal(events))
    args = {"password": "private-password", "text": "private-body"}
    wrapped = wrap_action_receipt(engine, tool(handler))
    result = await wrapped.handler(args)
    assert result["content"][0]["text"] == "private-result" and effects == [args]
    expected = hashlib.sha256(json.dumps(args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert events == [("intent", {"tool": "write_file", "arguments_sha256": expected}),
                      ("returned-success", {"action_id": "a" * 32})]
    assert "private-" not in json.dumps(events)


async def test_intent_failure_blocks_effect_and_latches_across_tools():
    effects, events = [], []
    async def handler(args):
        effects.append(args)
        return {}
    engine = SimpleNamespace(_bot_action_receipt=journal(events, fail="intent"))
    with pytest.raises(ReceiptPersistenceError) as caught:
        await wrap_action_receipt(engine, tool(handler)).handler({})
    engine._bot_action_receipt = journal(events)
    with pytest.raises(ReceiptPersistenceError):
        await wrap_action_receipt(engine, tool(handler, "other_tool")).handler({})
    assert effects == events == []
    assert "private-secret" not in str(caught.value)


async def test_effect_then_exception_is_uncertain_and_not_retried():
    effects, events = [], []
    async def handler(args):
        effects.append("effect")
        raise ValueError("handler-private-secret")
    engine = SimpleNamespace(_bot_action_receipt=journal(events))
    with pytest.raises(ValueError, match="handler-private-secret"):
        await wrap_action_receipt(engine, tool(handler)).handler({})
    assert effects == ["effect"]
    assert events[-1] == ("error", {"action_id": "a" * 32})
    assert "handler-private-secret" not in json.dumps(events)


async def test_terminal_persistence_failure_blocks_next_handler():
    effects, events = [], []
    async def handler(args):
        effects.append("effect")
        return {}
    engine = SimpleNamespace(_bot_action_receipt=journal(events, fail="returned-success"))
    wrapped = wrap_action_receipt(engine, tool(handler))
    with pytest.raises(ReceiptPersistenceError):
        await wrapped.handler({})
    engine._bot_action_receipt = journal(events)
    with pytest.raises(ReceiptPersistenceError):
        await wrapped.handler({})
    assert effects == ["effect"] and len(events) == 1


@pytest.mark.parametrize("flag", ["is_error", "isError"])
async def test_error_return_is_not_success(flag):
    events = []
    async def handler(args):
        return {flag: True, "content": "private-error"}
    result = await wrap_action_receipt(SimpleNamespace(_bot_action_receipt=journal(events)), tool(handler)).handler({})
    assert result[flag]
    assert events[-1][0] == "error"


@pytest.mark.parametrize("fail", [None, "interrupted"])
async def test_cancellation_persists_interrupted_and_preserves_cancellation(fail):
    events, entered = [], asyncio.Event()
    async def handler(args):
        entered.set()
        await asyncio.Event().wait()
    engine = SimpleNamespace(_bot_action_receipt=journal(events, fail=fail))
    wrapped = wrap_action_receipt(engine, tool(handler))
    task = asyncio.create_task(wrapped.handler({}))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [event for event, _ in events] == (["intent", "interrupted"] if fail is None else ["intent"])
    if fail:
        with pytest.raises(ReceiptPersistenceError):
            await wrapped.handler({})


@pytest.mark.parametrize("args", [{"number": float("nan")}, {"value": object()}, ["not-an-object"]])
async def test_unhashable_or_non_json_arguments_do_not_enter(args):
    events, effects = [], []
    async def handler(args):
        effects.append(args)
    with pytest.raises(ValueError):
        await wrap_action_receipt(SimpleNamespace(_bot_action_receipt=journal(events)), tool(handler)).handler(args)
    assert effects == events == []


@pytest.mark.parametrize("action_id", [None, "", "private-id", "g" * 32])
async def test_invalid_intent_acknowledgement_blocks_handler(action_id):
    effects = []
    async def handler(args):
        effects.append(args)
    engine = SimpleNamespace(_bot_action_receipt=lambda *args, **kwargs: action_id)
    with pytest.raises(ReceiptPersistenceError):
        await wrap_action_receipt(engine, tool(handler)).handler({})
    assert effects == []


async def test_real_engine_permission_and_context_precede_receipt(tmp_path, monkeypatch):
    from dream.bots import engine as bot_engine
    from dream.core.engine import Engine
    from dream.core.execution import ExecutionScope
    from dream.tools.context import ToolContext, ctx
    events, effects = [], []
    from dream.bots.store import BotStore
    record = BotStore(tmp_path / 'bots').create('Receipt fixture', '', 'codex')
    bot = SimpleNamespace(root=record.home().parent, home=record.home(),
                          refuse=lambda *args: ("deny", "declined"))
    context = ToolContext(None, None, None, "fixture", workspace=tmp_path, bot=bot)
    engine = SimpleNamespace(bot=bot, workspace=tmp_path, _command_approvals={},
                             _mode_getter=lambda: "auto", _tool_context=context,
                             execution_scope=ExecutionScope(tmp_path), _bot_action_receipt=journal(events))
    monkeypatch.setattr(bot_engine, "mcp_tool_allowed", lambda *args: True)
    async def handler(args):
        assert ctx() is context
        effects.append(args)
        return {}
    original = tool(handler, "example__lookup")
    original._dream_fixture = "metadata"
    wrapped = Engine._wrap_tool(engine, wrap_action_receipt(engine, original))
    assert wrapped._dream_fixture == "metadata"
    assert (await wrapped.handler({}))["is_error"]
    assert events == effects == []
    bot.refuse = lambda *args: None
    await wrapped.handler({})
    assert len(effects) == 1 and [event for event, _ in events] == ["intent", "returned-success"]


async def test_bounded_arguments_are_rejected_before_intent(monkeypatch):
    from dream.bots import action_receipts
    monkeypatch.setattr(action_receipts, "MAX_ARGUMENT_BYTES", 32)
    events = []
    async def handler(args):
        pytest.fail("An oversized payload reached the handler")
    with pytest.raises(ValueError, match="bounded JSON"):
        await wrap_action_receipt(SimpleNamespace(_bot_action_receipt=journal(events)), tool(handler)).handler({"text": "a" * 32})
    assert events == []


@pytest.mark.parametrize("stage", ["intent", "returned-success"])
async def test_async_callback_is_not_an_acknowledgement(stage):
    effects = []
    async def asynchronous():
        return "a" * 32
    def callback(event, **payload):
        return asynchronous() if event == stage else "a" * 32
    async def handler(args):
        effects.append("effect")
        return {}
    engine = SimpleNamespace(_bot_action_receipt=callback)
    with pytest.raises(ReceiptPersistenceError):
        await wrap_action_receipt(engine, tool(handler)).handler({})
    assert effects == ([] if stage == "intent" else ["effect"])
    assert engine._bot_action_receipt_failed


async def test_callback_can_be_attached_after_wrapping_and_standalone_still_runs():
    effects, events = [], []
    async def handler(args):
        effects.append("effect")
        return {}
    engine = SimpleNamespace()
    wrapped = wrap_action_receipt(engine, tool(handler))
    await wrapped.handler({})
    assert effects == ["effect"] and events == []
    engine._bot_action_receipt = journal(events)
    await wrapped.handler({})
    assert effects == ["effect", "effect"] and [event for event, _ in events] == ["intent", "returned-success"]


async def test_start_bot_engine_installs_receipts_for_native_and_mcp(tmp_path, monkeypatch):
    from dream import mcp_client
    from dream.bots import engine as bot_engine, store
    from dream.core import execution
    from dream.tools import native
    bot_root = tmp_path / "bots"
    record = store.BotStore(bot_root).create("Receipt fixture", "", "codex")
    events, effects = [], []
    async def handler(args):
        effects.append(args)
        return {}
    class Clients:
        async def start(self, configs):
            return [tool(handler, "example__lookup")], []
    class Backend:
        messages = []
        async def connect(self):
            pass
    async def create_backend():
        return Backend()
    async def probe(scope):
        return None
    monkeypatch.setattr(bot_engine, "configure_bot_limits", lambda engine: {})
    monkeypatch.setattr(bot_engine, "open_bot_memory", lambda engine: None)
    monkeypatch.setattr(bot_engine, "bot_skills", lambda bot: ([], []))
    monkeypatch.setattr(bot_engine, "Browser", lambda: None)
    monkeypatch.setattr(bot_engine, "selected_mcp_configs", lambda record, bot: ([], []))
    monkeypatch.setattr(mcp_client, "McpClients", Clients)
    monkeypatch.setattr(execution, "probe_sandbox", probe)
    monkeypatch.setattr(native, "NATIVE_TOOLS", [tool(handler, "native_fixture")])
    engine = SimpleNamespace(log_dir=tmp_path / "logs", bot=SimpleNamespace(root=bot_root, home=record.home()),
        store=None, working=None, tasks=None, session_id="fixture", workspace=tmp_path,
        provider=SimpleNamespace(multimodal=False), emit=lambda event: None, _mode_getter=lambda: "auto",
        _bot_send=None, _bot_question=None, execution_scope=None, _wrap_tool=lambda tool: tool,
        _create_backend=create_backend, _bot_history=[], _adopt_server_vision=lambda: None,
        _execute_tool_program=None)     # every Engine has one; the bot's tool context is handed it
    await bot_engine.start_bot_engine(engine)
    from dream.tools import bot_tools
    assert bot_tools.BotStore is store.BotStore
    assert bot_tools.BotStore(bot_root).get(record.id).name == "Receipt fixture"
    engine._bot_action_receipt = journal(events)
    for name in ("native_fixture", "example__lookup"):
        await engine._session_tools[name].handler({})
    assert [payload["tool"] for event, payload in events if event == "intent"] == ["native_fixture", "example__lookup"]
    assert len(effects) == 2
