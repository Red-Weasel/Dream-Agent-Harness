"""DREAM-471: contiguous read-only tool calls run their handlers concurrently, results still record in call
order, and a non-read-only call breaks the batch (stays sequential)."""
import asyncio
from types import SimpleNamespace

import pytest

from dream.core.backends.openai_compat import OpenAICompatBackend
from test_description_discovery_http import _backend, _sse, _text_round, _run, _results


def _ro_tool(name, order, barrier=None):
    async def handler(args):
        order.append(("start", name))
        if barrier is not None:
            await barrier.wait()   # passes only if the other handler is also in-flight -> proves concurrency
        order.append(("end", name))
        return {"content": [{"type": "text", "text": f"{name} ok"}]}
    return SimpleNamespace(name=name, description=f"{name} does a read. " + "prose " * 20,
                           input_schema={"type": "object", "properties": {}}, handler=handler)


def _multi_call_round(names):
    tcs = [{"index": idx, "id": f"c{idx}", "function": {"name": n, "arguments": "{}"}}
           for idx, n in enumerate(names)]
    return [_sse({"choices": [{"delta": {"tool_calls": tcs}, "finish_reason": None}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}), "data: [DONE]"]


def test_readonly_batches_groups_only_contiguous_reads():
    rb = OpenAICompatBackend._readonly_batches
    assert rb([{"name": "read_file", "args": "{}"}, {"name": "grep", "args": "{}"}]) == {0: [0, 1]}
    assert rb([{"name": "read_file", "args": "{}"}]) == {}                        # need 2+
    assert rb([{"name": "read_file", "args": "{}"}, {"name": "grep", "args": "{}"},
               {"name": "list_dir", "args": "{}"}]) == {0: [0, 1, 2]}
    # a write breaks the contiguous read run
    assert rb([{"name": "read_file", "args": "{}"}, {"name": "write_file", "args": "{}"},
               {"name": "grep", "args": "{}"}]) == {}
    # task calls are batched separately, not here
    assert rb([{"name": "read_file", "args": "{}"}, {"name": "task", "args": "{}"}]) == {}
    # bad arguments break the run
    assert rb([{"name": "read_file", "args": "{not json"}, {"name": "grep", "args": "{}"}]) == {}
    # DREAM-471 fix (shared-resource correctness): READONLY-but-shared tools are NOT batched even in pairs
    assert rb([{"name": "eval_js", "args": "{}"}, {"name": "eval_js", "args": "{}"}]) == {}      # Studio frame
    assert rb([{"name": "read_file", "args": "{}"}, {"name": "eval_js", "args": "{}"}]) == {}    # frame breaks the run
    assert rb([{"name": "done", "args": "{}"}, {"name": "grep", "args": "{}"}]) == {}            # turn-final
    assert rb([{"name": "save_screenshot", "args": "{}"}, {"name": "grep", "args": "{}"}]) == {} # shared capture
    assert rb([{"name": "blender__get_scene_info", "args": "{}"},
               {"name": "blender__get_object_info", "args": "{}"}]) == {}                             # shared scene
    assert rb([{"name": "memory_read", "args": "{}"}, {"name": "memory_read", "args": "{}"}]) == {}  # shared store
    # independent reads DO batch, including read-only run_bash
    _ro = "{\"command\": \"grep -r foo .\"}"
    assert rb([{"name": "run_bash", "args": _ro}, {"name": "run_bash", "args": _ro}]) == {0: [0, 1]}
    assert rb([{"name": "read_file", "args": "{}"}, {"name": "web_search", "args": "{}"}]) == {0: [0, 1]}


@pytest.mark.asyncio
async def test_two_reads_run_concurrently_and_record_in_order():
    order = []
    barrier = asyncio.Barrier(2)   # a sequential loop would block the first handler forever -> timeout (fail)
    b = _backend([_ro_tool("read_file", order, barrier), _ro_tool("grep", order, barrier)], mode="descriptions")
    events = await asyncio.wait_for(
        _run(b, [_multi_call_round(["read_file", "grep"]), _text_round()]), timeout=6)
    results = _results(events)
    assert [r["name"] for r in results] == ["read_file", "grep"]   # recorded in CALL order, not completion order
    assert [o for o in order if o[0] == "start"][:2] == [("start", "read_file"), ("start", "grep")]
    assert order.index(("start", "grep")) < order.index(("end", "read_file"))   # overlapped => concurrent
