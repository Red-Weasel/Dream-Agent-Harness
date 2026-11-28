"""DREAM-775 (the engine session, 2026-11-26: a 60,000-token runaway reply cut at the output ceiling was sent back in
every later request of the owner's conversation, 136,693-token prompts, and the next turn looped again). A cut-off
reply stays in the history as its start and a note, without its reasoning; the owner still sees all of it."""
import pytest

from test_schema_deferral import _FakeClient, _backend, _sse, _text_round

pytestmark = pytest.mark.asyncio
LOOP = "and then I will check the file again " * 3000          # about 111,000 characters of repetition


def _runaway(finish="length"):
    return [_sse({"choices": [{"delta": {"reasoning_content": "thinking in circles " * 2000, "content": LOOP},
                               "finish_reason": None}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": finish}]}), "data: [DONE]"]


@pytest.mark.parametrize("finish, why", [("length", "ran to the output limit"),
                                         ("repetition", "kept repeating itself and was stopped")])
async def test_a_cut_off_reply_goes_back_as_its_start_and_a_note(finish, why):
    b = _backend(n_ctx=400_000)
    b._client = _FakeClient([_runaway(finish), _text_round("short answer")])
    events = [e async for e in b.ask("go")]
    assert any(e.kind == "assistant_done" and e.data == LOOP.strip() for e in events)          # the owner sees all of it
    sent = b._client.payloads[1]["messages"]
    cut = next(m for m in sent if m.get("role") == "assistant")
    assert cut["content"].startswith(LOOP[:2_000]) and len(cut["content"]) < 2_300
    assert f"this reply {why} without finishing; nothing in it ran" in cut["content"]
    assert "reasoning_content" not in cut
    assert sum(len(str(m.get("content") or "")) for m in sent) < 20_000


async def test_an_ordinary_reply_is_kept_whole():
    b = _backend()
    b._client = _FakeClient([_text_round("a complete answer"), _text_round("again")])
    [e async for e in b.ask("one")]
    [e async for e in b.ask("two")]
    assert any(m.get("role") == "assistant" and m.get("content") == "a complete answer"
               for m in b._client.payloads[1]["messages"])
