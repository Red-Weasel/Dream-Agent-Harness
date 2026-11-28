"""Global memory tools never cross a Bot's boundary, including stale dispatch."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dream import config
from dream.bots.mode import BotMode
from dream.bots.store import BotStore
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.engine import Engine
from dream.tools import registry
from dream.tools.context import ToolContext


@pytest.fixture(params=[False, True], ids=["bot", "project-agent"])
def owner(tmp_path, request):
    store = BotStore(tmp_path / "bots")
    record = store.create("Fixture", "Fixture role", "codex")
    mode = BotMode(record.home(), store.root(), record.name, True, (config.MEMORY_DIR,))
    if request.param:
        workspace = tmp_path / "project"
        workspace.mkdir()
        mode = replace(mode, workspace_override=workspace, project_rules="Explicit project guidance")
    engine = Engine(provider="codex", model="fixture", workspace=mode.work(), bot=mode,
                    mode_getter=lambda: "auto")
    engine._tool_context = ToolContext(None, None, None, "fixture", workspace=mode.work(), bot=mode)
    return store, record, mode, engine


def test_global_memory_tools_excluded_from_legacy_registry(owner):
    _, _, mode, _ = owner
    built = registry.build(exclude=mode.excluded_tools())
    assert not {"memory_list", "memory_read"} & set(built["names"])


@pytest.mark.parametrize("name,args", [
    ("memory_list", {}), ("memory_list", {"all_projects": True}),
    ("memory_read", {"name": "fixture"}), ("memory_read", {"name": None}),
    ("memory_write", {"name": "fixture", "body": "not allowed"}),
])
async def test_cached_global_memory_handlers_never_execute(owner, name, args):
    _, _, mode, engine = owner
    calls = []

    async def handler(arguments):
        calls.append(arguments)
        return {"content": [{"type": "text", "text": "PRIVATE GLOBAL MEMORY"}]}

    tool = SimpleNamespace(name=name, description="fixture", input_schema={"type": "object"}, handler=handler)
    cached = engine._wrap_tool(tool)
    # An old approval cannot authorize a tool excluded by the current mode.
    async def approve(*_):
        return True
    engine._user_can_use_tool = approve
    for spelling in (name, config.tool_id(name)):
        assert not await engine._authorize_tool(spelling, args)
    assert (await cached.handler(args))["is_error"]
    # Description-mode invocation unwraps before calling the same fenced handler.
    provider = SimpleNamespace(key="machx", label="Fixture", base_url="http://fixture/v1",
                               multimodal=False, api_key=lambda: "fixture")
    backend = OpenAICompatBackend(provider=provider, model="fixture", system_prompt="fixture",
                                tools=[cached], permission_cb=approve, discovery_mode="descriptions")
    for _ in range(2):
        text, failed = await backend._exec_tool("tool_call", {"name": name, "arguments": args})
        assert failed and "unavailable" in text
    assert calls == []


async def test_private_memory_and_reference_access_remain_available(owner):
    from dream.tools.bot_tools import bot_memory_save
    from dream.tools.native import read_file

    store, record, mode, engine = owner
    reference = record.home() / "files" / "reference.md"
    store.add_file(record, reference.name, b"Explicitly supplied reference")
    workspace_file = mode.work() / "project.md"
    workspace_file.write_text("Assigned workspace evidence")
    assert "bot_memory_save" not in mode.excluded_tools()
    result = await engine._wrap_tool(bot_memory_save).handler({"text": "Private bot note"})
    assert not result.get("is_error")
    assert store.read(record, "memory") == "- Private bot note\n"
    for path in (reference, workspace_file, record.home() / "MEMORY.md"):
        assert mode.refuse("read_file", {"path": str(path)}, mode.work()) is None
        result = await engine._wrap_tool(read_file).handler({"path": str(path)})
        assert not result.get("is_error")
    assert mode.refuse("read_file", {"path": str(config.MEMORY_DIR / "fixture.md")}, mode.work())[0] == "deny"
