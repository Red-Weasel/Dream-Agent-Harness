"""DREAM-729 (the owner, 2026-11-21: [feedback];
[feedback]). A steer cuts through a reply that has gone
silent; a reply that is arriving is not cut; without a steer nothing is cut at all. Model-free."""
import asyncio
from types import SimpleNamespace

import pytest

from lease_isolation import isolated_lease_dir  # noqa: F401  (leases under tmp_path, never the live folder)

from dream.core.backends import openai_compat
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.steering import SteeringInbox
from test_backend_resilience import _Ctx, _Resp, _text_round


class _Silent(_Resp):
    """A reply whose connection stays open and never sends a line."""

    def __init__(self):
        super().__init__([])
        self.closed = False

    async def aiter_lines(self):
        try:
            await asyncio.Event().wait()
        finally:
            self.closed = True
        yield ""            # never reached


class _Client:
    """The first reply goes silent; every later one answers."""

    def __init__(self, answer="the answer to your question"):
        self.attempts, self.payloads, self.silent, self.answer = 0, [], _Silent(), answer

    def stream(self, method, url, json=None):
        self.attempts += 1
        self.payloads.append(json)
        return _Ctx(resp=self.silent if self.attempts == 1 else _Resp(_text_round(self.answer)))


def backend(key="hosted-test", base_url="https://provider.invalid/v1"):
    provider = SimpleNamespace(key=key, label="Codex", base_url=base_url, multimodal=False, api_key=lambda: "n")
    return OpenAICompatBackend(provider=provider, model="m", system_prompt="s", tools=[], permission_cb=None, subagents=None)


def inbox(tmp_path):
    return SteeringInbox(tmp_path / "receipts.json", "session", 1, lambda role, text, on_commit, **kw: on_commit(3))


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(openai_compat, "_STEER_SILENCE_S", 0.3)
    monkeypatch.setattr(openai_compat, "_STEER_POLL_S", 0.05)


async def run(b, events):
    async for event in b.ask("the first question"):
        events.append(event)


async def until(check, seconds=8):
    for _ in range(int(seconds / 0.02)):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("it did not happen in time")


@pytest.mark.asyncio
async def test_a_steer_cuts_through_a_reply_that_has_gone_silent(tmp_path):
    b, events = backend(), []
    b.steering_inbox, b._client = inbox(tmp_path), _Client()
    turn = asyncio.create_task(run(b, events))
    await until(lambda: b._client.attempts == 1)
    await asyncio.sleep(0.5)                                   # the reply has been silent for longer than the rule asks
    assert b._client.attempts == 1 and not turn.done()         # silence alone ends nothing
    await b.steering_inbox.submit("answer me: how much is left?", "a" * 32)
    await asyncio.wait_for(turn, 8)
    assert b._client.attempts == 2 and b._client.silent.closed  # the silent reply was closed and the request sent again
    sent = [m["content"] for m in b._client.payloads[1]["messages"] if m["role"] == "user"]
    assert any(text.startswith("answer me: how much is left?") for text in sent)      # with his message in it
    assert [e.data for e in events if e.kind == "assistant_done"] == ["the answer to your question"]
    said = [e.data for e in events if e.kind == "system"]
    assert any("Codex had sent nothing for" in text and "sent your message now" in text for text in said)
    assert b.steering_inbox.receipts["a" * 32]["status"] == "submitted"
    assert [m["role"] for m in b.messages if m["role"] == "assistant"] == ["assistant"]   # nothing kept of the abandoned reply
    assert sum(e.kind == "result" for e in events) == 1


@pytest.mark.asyncio
async def test_without_a_steer_a_silent_reply_is_waited_for_as_long_as_it_takes(tmp_path):
    b, events = backend(), []
    b.steering_inbox, b._client = inbox(tmp_path), _Client()
    turn = asyncio.create_task(run(b, events))
    await until(lambda: b._client.attempts == 1)
    await asyncio.sleep(1.0)                                   # several times the silence a steer would need
    assert b._client.attempts == 1 and not turn.done()         # no limit on how long a model may take
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert b._client.silent.closed                             # and a Stop still ends the read cleanly


@pytest.mark.asyncio
async def test_a_note_dream_wrote_itself_never_cuts_a_reply(tmp_path):
    b, events = backend(), []
    b.steering_inbox, b._client = inbox(tmp_path), _Client()
    turn = asyncio.create_task(run(b, events))
    await until(lambda: b._client.attempts == 1)
    await b.steering_inbox.submit("[Dream progress guard] a note", "b" * 32, origin="dream:progress_guard")
    assert b.steering_inbox.waiting() is False
    await asyncio.sleep(0.8)
    assert b._client.attempts == 1 and not turn.done()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn


@pytest.mark.asyncio
async def test_a_reply_that_is_arriving_is_not_cut_and_the_steer_goes_in_at_its_end(tmp_path):
    class Slow(_Resp):
        async def aiter_lines(self):
            for line in _text_round("the first answer"):
                await asyncio.sleep(0.15)                       # never silent for as long as the rule asks
                yield line

    class Client(_Client):
        def stream(self, method, url, json=None):
            self.attempts += 1
            self.payloads.append(json)
            return _Ctx(resp=Slow([]) if self.attempts == 1 else _Resp(_text_round("the second answer")))
    b, events = backend(), []
    b.steering_inbox, b._client = inbox(tmp_path), Client()
    turn = asyncio.create_task(run(b, events))
    await until(lambda: b._client.attempts == 1)
    await b.steering_inbox.submit("and one more thing", "c" * 32)
    await asyncio.wait_for(turn, 8)
    assert [e.data for e in events if e.kind == "assistant_done"] == ["the first answer", "the second answer"]
    assert not any("had sent nothing" in str(e.data) for e in events if e.kind == "system")


@pytest.mark.asyncio
async def test_a_local_engine_s_reply_is_left_to_its_own_rules(tmp_path):
    b, events = backend(key="machx", base_url="http://x/v1"), []
    b.steering_inbox, b._client = inbox(tmp_path), _Client()
    turn = asyncio.create_task(run(b, events))
    await until(lambda: b._client.attempts == 1)
    await b.steering_inbox.submit("answer me", "d" * 32)
    await asyncio.sleep(0.8)
    assert b._client.attempts == 1 and not turn.done()         # one request at a time there: not cut (for now)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn


# --- DREAM-730: a hosted provider that takes a request and sends nothing at all ---------------------------------------

class _NeverOpens:
    """A request the server takes and never answers: not even response headers."""

    def __init__(self):
        self.left = False

    async def __aenter__(self):
        try:
            await asyncio.Event().wait()
        finally:
            self.left = True

    async def __aexit__(self, *exc):
        return False


class _TakesAndSaysNothing:
    def __init__(self, dead=1):
        self.attempts, self.payloads, self.dead, self.never = 0, [], dead, []

    def stream(self, method, url, json=None):
        self.attempts += 1
        self.payloads.append(json)
        if self.attempts <= self.dead:
            self.never.append(_NeverOpens())
            return self.never[-1]
        return _Ctx(resp=_Resp(_text_round("here is the answer")))


@pytest.mark.asyncio
async def test_a_provider_that_takes_a_request_and_sends_nothing_is_asked_again_and_said_so(tmp_path, monkeypatch):
    """The owner, 2026-11-21: a Gemini request was acknowledged and then nothing came, for half an hour, while the
    turn showed "working" and his prompts waited behind it."""
    monkeypatch.setattr(openai_compat, "_FIRST_BYTE_S", 0.3)
    monkeypatch.setattr(openai_compat, "_ROUND_RETRY_WAITS_S", (0.01, 0.01))
    b, events = backend(), []
    b.steering_inbox, b._client = inbox(tmp_path), _TakesAndSaysNothing()
    await asyncio.wait_for(run(b, events), 10)
    assert b._client.attempts == 2 and b._client.never[0].left          # the dead request was let go, and asked again
    said = [e.data for e in events if e.kind == "system"]
    assert any("Codex did not answer" in text and "sent nothing for 0.3 s" in text and "trying again" in text for text in said)
    assert [e.data for e in events if e.kind == "assistant_done"] == ["here is the answer"]
    assert [e.data.get("is_error") for e in events if e.kind == "result"] == [False]


@pytest.mark.asyncio
async def test_a_provider_that_stays_dead_ends_the_turn_with_the_reason_so_what_was_typed_goes_on(tmp_path, monkeypatch):
    monkeypatch.setattr(openai_compat, "_FIRST_BYTE_S", 0.2)
    monkeypatch.setattr(openai_compat, "_ROUND_RETRY_WAITS_S", (0.01, 0.01))
    b, events = backend(), []
    b.steering_inbox, b._client = inbox(tmp_path), _TakesAndSaysNothing(dead=99)
    await asyncio.wait_for(run(b, events), 10)
    assert b._client.attempts == 3                                       # the first, and the rule's two more
    result = [e.data for e in events if e.kind == "result"]
    assert len(result) == 1 and result[0]["is_error"] is True
    assert any("sent nothing for 0.2 s" in str(e.data) for e in events if e.kind == "error")


@pytest.mark.asyncio
async def test_a_local_engine_s_first_byte_is_waited_for_without_end(tmp_path, monkeypatch):
    monkeypatch.setattr(openai_compat, "_FIRST_BYTE_S", 0.2)
    b, events = backend(key="machx", base_url="http://x/v1"), []
    b.steering_inbox, b._client = inbox(tmp_path), _TakesAndSaysNothing()
    turn = asyncio.create_task(run(b, events))
    await asyncio.sleep(0.9)
    assert b._client.attempts == 1 and not turn.done()                   # it may be reading a long prompt
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
