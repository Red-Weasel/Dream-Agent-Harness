"""Shipped automation metadata works across the offline catalog and real MCP boundary."""
import json
from types import SimpleNamespace

import jsonschema
from mcp import types
import pytest

from dream.core.backends.openai_compat import _tool_schema
from dream.core.sdk_mcp_server import create_sdk_mcp_server
from dream.core.session_schedule import SessionScheduler
from dream.local_eval_catalog import _shipped_tools, build_tool_catalog
from dream.tools.automation_tools import cron_delete
from dream.tools.context import bind_context


async def _call(server, arguments):
    # MCP SDK 2 (DREAM-791): the server's registered tools/call handler, given the request's typed params.
    handler = server["instance"].get_request_handler("tools/call").handler
    return await handler(None, types.CallToolRequestParams(name="cron_delete", arguments=arguments))


async def test_shipped_catalog_is_bounded_json_and_denies_automation_execution():
    sources = _shipped_tools()
    clones, report = build_tool_catalog([])
    assert 0 < len(clones) == len(sources) == report["count"] <= 256
    assert report["metadata_bytes"] <= 512 * 1024
    assert report["allowed"] == []
    for source, clone in zip(sources, clones):
        assert json.loads(json.dumps(clone.input_schema, allow_nan=False)) == source.input_schema
    delete = next(tool for tool in clones if tool.name == "cron_delete")
    with bind_context(SimpleNamespace(bot=None, session_automation=lambda: pytest.fail("Catalog executed automation"))):
        result = await delete.handler({"id": "1234abcd"})
    assert result["is_error"] and "refuses non-fixture execution" in result["content"][0]["text"]


async def test_required_job_id_survives_provider_and_sdk_tool_metadata():
    server = create_sdk_mcp_server("automation-schema-fixture", tools=[cron_delete])
    entry = server["instance"].get_request_handler("tools/list")
    listed = (await entry.handler(None, entry.params_type())).tools
    assert len(listed) == 1 and listed[0].name == "cron_delete"
    provider_schema = _tool_schema(cron_delete)["function"]["parameters"]
    for schema in (cron_delete.input_schema, provider_schema, listed[0].input_schema):
        jsonschema.Draft202012Validator.check_schema(schema)
        assert schema["type"] == "object" and "id" in schema["required"]
        assert schema["properties"]["id"]["type"] == "string"
        validator = jsonschema.Draft202012Validator(schema)
        assert validator.is_valid({"id": "1234abcd"})
        for invalid in ({}, {"id": 1234}, {"id": None}, {"id": True}):
            assert not validator.is_valid(invalid)


async def test_sdk_delete_cancels_only_named_fixture_job_and_refuses_bad_input(tmp_path):
    scheduler = SessionScheduler("schema-fixture", tmp_path / "workspace", tmp_path / "user", clock=lambda: 1800000000)
    first = scheduler.create_loop("5m first fixture job")
    other = scheduler.create_loop("5m unrelated fixture job")
    changed = []
    runtime = SimpleNamespace(scheduler=scheduler, changed=lambda: changed.append(scheduler.revision))
    context = SimpleNamespace(bot=None, session_automation=lambda: runtime)
    server = create_sdk_mcp_server("automation-call-fixture", tools=[cron_delete])
    with bind_context(context):
        for invalid in ({}, {"id": 1234}, {"id": "missing-job"}):
            assert (await _call(server, invalid)).is_error
        assert changed == []
        result = await _call(server, {"id": first["id"]})
    assert not result.is_error
    assert json.loads(result.content[0].text)["id"] == first["id"]
    assert len(changed) == 1
    jobs = {job["id"]: job for job in scheduler.listing()}
    assert jobs[first["id"]]["state"] == "cancelled" and jobs[first["id"]]["next_at"] is None
    assert jobs[other["id"]]["state"] == "pending" and jobs[other["id"]]["next_at"] == other["next_at"]


@pytest.mark.parametrize("bot", [None, object()])
async def test_sdk_delete_cannot_gain_a_session_scheduler_from_missing_or_bot_context(bot):
    server = create_sdk_mcp_server("automation-boundary-fixture", tools=[cron_delete])
    runtime = None if bot is None else lambda: pytest.fail("Bot reached the lead scheduler")
    with bind_context(SimpleNamespace(bot=bot, session_automation=runtime)):
        result = await _call(server, {"id": "1234abcd"})
    assert result.is_error and "live Dream lead session" in result.content[0].text
