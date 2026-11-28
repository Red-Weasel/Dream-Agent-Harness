"""Persisted app controls change real bot admission, including cached tools."""
import json
from types import SimpleNamespace

from claude_agent_sdk import SdkMcpTool

from dream.bots import apps, engines
from dream.bots.engine import mcp_tool_allowed, selected_mcp_configs
from dream.core.engine import Engine
from dream.core.execution import ExecutionScope
from dream.tools.context import ToolContext
from test_bots_apps import isolated, mcp, plugin
from test_bots_engine_isolation import bot_mode
from test_bots_host import action, eventually, setup


def configured(setup):
    from dream import config
    mcp(config.MCP_CONFIG_PATH)
    setup.host._apps = engines.apps
    bot = setup.store.create("Scout", "", "claude")
    bot.apps = ["example"]
    setup.store.save_settings(bot)
    return bot


async def test_settings_change_refreshes_between_turns_without_cancelling_work(setup):
    bot = configured(setup)
    await setup.host.send(bot.id, "first")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    first = setup.fleet[0]
    revision = apps.listing()['servers'][0]['revision']
    result = await action(setup, None, "server-toggle", id="example", expected_revision=revision, value=False)
    assert not result["server"]["on"]
    assert not first.closed and not first.cancelled
    assert not selected_mcp_configs(setup.store.get(bot.id))[0]
    await setup.host.send(bot.id, "second")
    first.finish()
    await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[1].prompts)
    assert first.closed and setup.fleet[1].prompts == ["second"]
    await action(setup, None, "server-toggle", id="example", expected_revision=revision, value=True)
    assert selected_mcp_configs(setup.store.get(bot.id))[0][0]["name"] == "example"


async def test_already_advertised_tool_cannot_run_after_global_disable(setup):
    bot = configured(setup)
    mode = bot_mode(bot)
    calls = []
    async def handler(args):
        calls.append(args)
        return {"content": [{"type": "text", "text": "worked"}]}
    tool = SdkMcpTool(name="example__lookup", description="test", input_schema={"type": "object"}, handler=handler)
    context = ToolContext(None, None, None, "test", workspace=bot.work(), bot=mode)
    engine = SimpleNamespace(bot=mode, workspace=bot.work(), _command_approvals={}, _mode_getter=lambda: "auto",
                             _tool_context=context, execution_scope=ExecutionScope(bot.work()))
    wrapped = Engine._wrap_tool(engine, tool)
    assert not (await wrapped.handler({})).get("is_error")
    await action(setup, None, "server-toggle", id="example", expected_revision=apps.listing()['servers'][0]['revision'], value=False)
    assert (await wrapped.handler({}))["is_error"]
    assert len(calls) == 1
    assert not mcp_tool_allowed(mode, tool.name)


def test_selected_plugin_apps_obey_parent_and_per_bot_switches(setup):
    bot = configured(setup)
    plugin()
    bot.apps = ["example", "plugin-server"]
    setup.store.save_settings(bot)
    assert [s["name"] for s in selected_mcp_configs(bot)[0]] == ["example"]
    apps.set_plugin("owner", True)
    assert {s["name"] for s in selected_mcp_configs(bot)[0]} == {"example", "plugin-server"}
    apps.set_plugin("owner", False)
    assert [s["name"] for s in selected_mcp_configs(bot)[0]] == ["example"]
    apps.set_plugin("owner", True)
    bot.apps = ["example"]
    assert [s["name"] for s in selected_mcp_configs(bot)[0]] == ["example"]
