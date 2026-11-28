"""Two real Engines in one process must not inherit ordinary Dream state."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from dream import config
from dream.bots.mode import BotMode
from dream.bots.store import BotStore
from dream.core.backends.transports.base import Transport
from dream.core.engine import Engine
from dream.tools.context import bind_context


def bot_mode(record, *, save=False):
    return BotMode(record.home(), record.home().parent, record.name, save, (config.MEMORY_DIR,))


class Reply:
    status_code = 200
    headers = {}

    def __init__(self, content):
        self.content = content

    async def aiter_lines(self):
        yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": self.content}}]})
        yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 20, "completion_tokens": 5}})
        yield "data: [DONE]"

    async def aclose(self):
        pass


class RecordingTransport(Transport):
    api = "test-isolated"

    def __init__(self, name):
        import httpx
        self.name, self.requests = name, []
        self.timeout = httpx.Timeout(30)

    @asynccontextmanager
    async def stream(self, payload):
        self.requests.append(json.loads(json.dumps(payload)))
        await asyncio.sleep(0)
        yield Reply("reply from " + self.name)


def test_bot_memory_open_never_imports_global_state(tmp_path, monkeypatch):
    store = BotStore(tmp_path / "bots")
    first, second = [store.create(name, "Private " + name, "codex") for name in ("One", "Two")]
    original_db = config.DB_PATH
    a = Engine(provider="codex", model="fixture", bot=bot_mode(first), workspace=first.work())
    b = Engine(provider="codex", model="fixture", bot=bot_mode(second), workspace=second.work())
    try:
        a._open_memory()
        b._open_memory()
        a.working.note("first bot only")
        assert a.store.db_path != b.store.db_path
        assert a.working.log_path.is_relative_to(first.home())
        assert b.working.log_path.is_relative_to(second.home())
        assert b.working.notes() == []
        assert config.DB_PATH == original_db and not original_db.exists()
    finally:
        if a.store:
            a.store.close()
        if b.store:
            b.store.close()


async def test_real_engines_concurrent_identity_tools_history_and_shutdown(tmp_path, monkeypatch):
    from dream import plugins, presets
    from dream.memory import longterm
    from dream.tools import registry
    from dream.tools.bot_tools import bot_memory_save
    from dream.tools.installed_skill_tools import installed

    def forbidden(*args, **kwargs):
        raise AssertionError("A bot entered an ordinary Dream global loader")

    monkeypatch.setattr(plugins, "load", forbidden)
    monkeypatch.setattr(presets, "start_session", forbidden)
    monkeypatch.setattr(longterm, "import_markdown", forbidden)
    monkeypatch.setattr(registry, "build", forbidden)
    config.IDENTITY_FILE.write_text("GLOBAL IDENTITY SENTINEL")
    config.INSTRUCTIONS_FILE.write_text("GLOBAL INSTRUCTION SENTINEL")
    store = BotStore(tmp_path / "bots")
    records = [store.create(name, "PRIVATE " + name, "codex") for name in ("One", "Two")]
    engines = []
    transports = []
    for record in records:
        folder = record.home() / "skills" / record.name.lower()
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"---\nname: {record.name.lower()}\ndescription: Private workflow\n---\nPrivate steps")
        transport = RecordingTransport(record.name)
        engine = Engine(provider="codex", model="fixture", bot=bot_mode(record, save=True),
                        workspace=record.work(), mode_getter=lambda: "accept-edits",
                        bot_history=[{"role": "user", "content": "earlier owner message"},
                                     {"role": "assistant", "content": "earlier answer"}])
        monkeypatch.setattr(engine, "_bot_transport", lambda transport=transport: transport)
        engines.append(engine)
        transports.append(transport)
    a, b = engines
    try:
        await asyncio.gather(a.start(), b.start())
        assert a.browser is not b.browser
        assert a.profile.auto_filer is False and b.profile.auto_filer is False
        assert "memory_read" not in a.tool_names and "session_send" not in a.tool_names
        assert "message_bot" in a.tool_names
        assert not any(name.startswith('craft_') for name in a.tool_names)
        assert not any(name.startswith('craft_') for name in b.tool_names)
        for engine, record in zip(engines, records):
            with bind_context(engine._tool_context):
                assert [skill.name for skill in installed()] == [record.name.lower()]
                result = await bot_memory_save.handler({"text": record.name + " note"})
                assert not result.get("is_error")
            prompt = str(engine.backend.messages[0]["content"])
            assert "PRIVATE " + record.name in prompt
            assert "GLOBAL" not in prompt
            assert "memory/" not in prompt
            assert not await engine._authorize_tool("write_file", {"path": str(record.home() / "BOT.md"), "content": "bad"})

        async def ask(engine, text):
            return [event async for event in engine.ask(text)]

        events = await asyncio.gather(ask(a, "question one"), ask(b, "question two"))
        assert all(any(event.kind == "assistant_done" for event in stream) for stream in events)
        assert store.read(records[0], "memory") == "- One note\n"
        assert store.read(records[1], "memory") == "- Two note\n"
        for index, transport in enumerate(transports):
            assert transport.requests
            text = json.dumps(transport.requests)
            assert "earlier owner message" in text
            assert "question " + ("one" if index == 0 else "two") in text
            assert "question " + ("two" if index == 0 else "one") not in text
            assert "GLOBAL" not in text
        await a.stop(consolidate=False)
        assert not transports[0].opened and transports[1].opened
        await ask(b, "second turn")
        assert len(transports[1].requests) == 2
    finally:
        await asyncio.gather(*(engine.stop(consolidate=False) for engine in engines))


async def test_recursive_search_does_not_follow_bot_denied_files(tmp_path):
    from dream.tools.files import grep
    from dream.tools.context import ToolContext
    store = BotStore(tmp_path / "bots")
    a, b = [store.create(name, "", "codex") for name in ("One", "Two")]
    (a.work() / "ordinary.txt").write_text("SENTINEL public")
    (a.work() / ".env").write_text("SENTINEL secret")
    (b.home() / "BOT.md").write_text("SENTINEL other bot")
    (a.work() / "sibling.txt").symlink_to(b.home() / "BOT.md")
    context = ToolContext(None, None, None, "test", workspace=a.work(), bot=bot_mode(a))
    with bind_context(context):
        result = await grep.handler({"pattern": "SENTINEL"})
    text = json.dumps(result)
    assert "SENTINEL public" in text
    assert "SENTINEL secret" not in text and "SENTINEL other bot" not in text


async def test_host_drives_two_real_engines_without_child_processes(tmp_path, monkeypatch):
    import os
    from dream.bots.host import BotHost
    from dream.bots.engines import Engines
    from dream.bots.server import BotsServer

    records = BotStore(tmp_path / "bots")
    a, b = [records.create(name, "Private " + name, "codex") for name in ("One", "Two")]
    transports = []
    instances = []
    def factory(**kwargs):
        instance = Engine(**kwargs)
        transport = RecordingTransport(kwargs["bot"].name)
        monkeypatch.setattr(instance, "_bot_transport", lambda: transport)
        instances.append(instance)
        transports.append(transport)
        return instance

    def forbidden(*args, **kwargs):
        raise AssertionError("Bot turn attempted a child process")

    # Engine's shell prerequisite check normally spawns a local probe; the turn
    # test has no shell tools and supplies explicit unavailable probe evidence.
    from dream.core.execution import SandboxCapability
    async def no_probe(scope):
        return SandboxCapability(False, "test has no shell executor", scope)
    monkeypatch.setattr("dream.core.execution.probe_sandbox", no_probe)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(os, "fork", forbidden)
    readiness = Engines(sign_in=lambda _: {"signed": True, "account": "fixture", "reason": ""},
                        serving=lambda: False, loaded=lambda: False, served=lambda: None)
    server = BotsServer(state_provider=lambda: {})
    host = BotHost(records, server, engine_factory=factory, engines=readiness,
                   apps=lambda: {"servers": [], "plugins": [], "skills": 0})
    try:
        await asyncio.gather(host.send(a.id, "first question"), host.send(b.id, "second question"))
        async with asyncio.timeout(5):
            while not all(any(r.get("who") == "bot" for r in row["messages"]) for row in host.snapshot()["bots"]):
                await asyncio.sleep(0.01)
        assert len(instances) == 2 and len(transports) == 2
        assert all(transport.requests for transport in transports)
        assert len({engine.store.db_path for engine in instances}) == 2
        assert all(engine.model != "default" for engine in instances)
    finally:
        await host.stop()


async def test_recursive_copy_refuses_bot_secrets_and_external_links(tmp_path):
    from dream.tools.files import copy_files
    from dream.tools.context import ToolContext
    store = BotStore(tmp_path / "bots")
    a, b = [store.create(name, "", "codex") for name in ("One", "Two")]
    source = a.work() / "source"
    source.mkdir()
    (source / "ordinary.txt").write_text("public")
    secret = source / ".env"
    secret.write_text("private")
    context = ToolContext(None, None, None, "test", workspace=a.work(), bot=bot_mode(a))
    with bind_context(context):
        result = await copy_files.handler({"files": [{"src": "source", "dest": "copied"}]})
        assert result.get("is_error") and not (a.work() / "copied").exists()
        secret.unlink()
        (source / "sibling").symlink_to(b.work(), target_is_directory=True)
        result = await copy_files.handler({"files": [{"src": "source", "dest": "copied"}]})
        assert result.get("is_error") and not (a.work() / "copied").exists()
        (source / "sibling").unlink()
        result = await copy_files.handler({"files": [{"src": "source", "dest": "copied"}]})
        assert not result.get("is_error")
        assert (a.work() / "copied" / "ordinary.txt").read_text() == "public"


async def test_recursive_copy_refuses_nested_directory_symlink_chain(tmp_path):
    from dream.tools.files import copy_files
    from dream.tools.context import ToolContext
    store = BotStore(tmp_path / "bots")
    a, b = [store.create(name, "", "codex") for name in ("One", "Two")]
    source, target = a.work() / "source", a.work() / "target"
    source.mkdir()
    target.mkdir()
    (b.work() / "private.txt").write_text("sibling secret")
    (target / "leak.txt").symlink_to(b.work() / "private.txt")
    (source / "alias").symlink_to(target, target_is_directory=True)
    context = ToolContext(None, None, None, "test", workspace=a.work(), bot=bot_mode(a))
    with bind_context(context):
        result = await copy_files.handler({"files": [{"src": "source", "dest": "copied"}]})
    assert result.get("is_error")
    assert not (a.work() / "copied").exists()


@pytest.mark.parametrize("identity", [False, True])
async def test_recursive_copy_refuses_existing_destination_symlink(tmp_path, identity):
    from dream.tools.files import copy_files
    from dream.tools.context import ToolContext
    store = BotStore(tmp_path / "bots")
    a, b = [store.create(name, "", "codex") for name in ("One", "Two")]
    source, dest = a.work() / "source", a.work() / "copied"
    source.mkdir()
    dest.mkdir()
    (source / "ordinary.txt").write_text("replacement")
    private = a.home() / "BOT.md" if identity else b.work() / "private.txt"
    private.write_text("sibling secret")
    (dest / "ordinary.txt").symlink_to(private)
    context = ToolContext(None, None, None, "test", workspace=a.work(), bot=bot_mode(a))
    with bind_context(context):
        result = await copy_files.handler({"files": [{"src": "source", "dest": "copied"}]})
    assert result.get("is_error")
    assert private.read_text() == "sibling secret"


async def test_cached_handler_cannot_execute_after_the_saved_computer_choice_changes(tmp_path):
    # Kept from the removed protected-engine tests (DREAM-731). Nothing can choose a second kind of computer any
    # more, but a saved choice that changes (or is damaged) under a running engine still stops its cached tools.
    from claude_agent_sdk import tool
    store = BotStore(tmp_path / 'bots')
    bot = store.create('Browser', '', 'codex')
    engine = Engine(provider='codex', model='fixture', bot=bot_mode(bot), workspace=bot.work())
    calls = []
    @tool('run_bash', 'fixture shell', {'type': 'object', 'properties': {}})
    async def shell(args):
        calls.append(args)
        return {'content': [{'type': 'text', 'text': 'bad'}]}
    cached = engine._wrap_tool(shell)
    folder = store.root() / '.computer-modes'
    folder.mkdir(mode=0o700, exist_ok=True)
    for saved in ('{"mode": "normal", "revision": 1}', '{damaged'):
        (folder / (bot.id + '.json')).write_text(saved)
        result = await cached.handler({})
        assert result.get('is_error') or result.get('isError')
    assert not calls
