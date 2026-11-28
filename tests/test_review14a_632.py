"""DREAM-632: Codex review 14a. The filing copy made inside the lead's conversation has message objects of its
own; a kept filing may not carry the conversation over its trigger; a fixed re-ask is not made earlier than a
provider said (that one is pinned in test_retry_after_wait_600.py)."""
from copy import copy
from types import SimpleNamespace

from dream.core.backends import openai_compat
from test_cache_friendly_head import FakeEngine, backend, tool

FILER = SimpleNamespace(name="filer", description="Files memories.", prompt="FILER PROMPT",
                        tool_names=("memory_search", "memory_append"))


def _props():
    return {"default_generation_settings": {"n_ctx": 200_000}, "total_slots": 1, "prompt_cache_slots": 1}


async def _lead():
    engine = FakeEngine(lead=[], side=[], props=_props())
    b = backend(engine, tools=[tool("memory_search", "none"), tool("memory_append", "saved")],
                subagents={"filer": FILER})
    b.n_ctx = await b._probe_n_ctx()
    b.messages += [{"role": "user", "content": [{"type": "text", "text": "look"},
                                                 {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
                   {"role": "assistant", "content": "seen"}]
    return b


async def _inside(b):
    worker = copy(b)
    worker.runtime_meter = None
    filing = {"wrote": False, "give_way": False, "model": b.model, "last": b.messages[-1]}
    inside = await b._file_inside(filing, worker, {"prompt_tokens": 0, "completion_tokens": 0})
    assert inside is not None, "this engine keeps one conversation cached: the filing is done inside it"
    return inside


async def test_the_filing_copy_has_message_objects_of_its_own():
    b = await _lead()
    before = [dict(m) for m in b.messages]
    inside = await _inside(b)
    assert inside.messages == b.messages and all(mine is not theirs for mine, theirs in zip(inside.messages, b.messages))
    # what the image-rejection handler does to a history, done to the copy's: the lead's keeps its image
    for message in inside.messages:
        if isinstance(message.get("content"), list):
            message["content"] = [{"type": "text", "text": "[Image omitted: this loaded model refused image input.]"}]
    inside.messages[-1]["content"] = "[elided]"
    assert b.messages == before
    assert any(part.get("type") == "image_url" for part in b.messages[1]["content"])


async def test_the_copy_keeps_the_token_records_of_the_messages_it_copied():
    b = await _lead()
    first, last = b.messages[1], b.messages[-1]
    b._msg_tokens = {id(first): ((1, 1), 11.0, 1.0, first), id(last): ((1, 0), 2.0, 1.0, last)}
    b._estimated = {id(last): 2.0}
    inside = await _inside(b)
    mine_first, mine_last = inside.messages[1], inside.messages[-1]
    assert inside._msg_tokens == {id(mine_first): ((1, 1), 11.0, 1.0, mine_first), id(mine_last): ((1, 0), 2.0, 1.0, mine_last)}
    assert inside._estimated == {id(mine_last): 2.0}
    assert set(b._msg_tokens) == {id(first), id(last)}                 # the lead's records are untouched


async def test_a_long_filing_is_kept_only_while_the_conversation_stays_under_its_trigger(monkeypatch):
    b = await _lead()
    inside = await _inside(b)
    tail = [{"role": "user", "name": "dream_filing_instruction", "content": "file this"},
            {"role": "assistant", "content": "filed " + "x" * 9000}]
    inside.messages.extend(tail)
    monkeypatch.setattr(type(b), "_fill_bound", lambda self: 10_000)
    b._keep_filing(inside)
    assert b.messages[-2:] == tail                                      # plenty of room: it stays, the cache is extended
    del b.messages[-2:]
    inside = await _inside(b)
    inside.messages.extend(tail)
    window = b._window()
    monkeypatch.setattr(type(b), "_fill_bound", lambda self: int(window * b._trigger_at(window)) - 100)
    b._keep_filing(inside)
    assert len(b.messages) == 3 and b.messages[-1]["content"] == "seen"  # it would cross the trigger: not kept


def test_a_fixed_re_ask_is_never_earlier_than_the_provider_said():
    busy = SimpleNamespace(retry_after=600.0, limit=False)
    assert openai_compat._reask_too_early(busy, 3.0) and openai_compat._reask_too_early(busy, 10.0)
    assert not openai_compat._reask_too_early(SimpleNamespace(retry_after=2.0, limit=False), 3.0)
    assert not openai_compat._reask_too_early(SimpleNamespace(retry_after=None), 3.0)
    assert not openai_compat._reask_too_early(RuntimeError("no stated wait"), 3.0)
