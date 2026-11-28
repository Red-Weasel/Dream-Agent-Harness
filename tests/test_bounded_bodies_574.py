"""The local HTTP server refuses an oversized body as it arrives (DREAM-574, second Codex audit)."""
import json

import pytest

from dream.gui.server import StudioServer


class _Request:
    def __init__(self, chunks):
        self.chunks, self.pulled = list(chunks), 0

    async def stream(self):
        for chunk in self.chunks:
            self.pulled += 1
            yield chunk


def _server():
    return StudioServer.__new__(StudioServer)


async def test_a_body_within_the_allowance_is_parsed():
    request = _Request([b'{"prompt": ', b'"hello"}'])
    assert await _server()._bounded_json(request, max_bytes=100) == {"prompt": "hello"}


async def test_an_oversized_body_is_refused_before_it_is_all_read():
    request = _Request([b"x" * 1000] * 50)
    with pytest.raises(ValueError, match="exceeds the supported size"):
        await _server()._bounded_json(request, max_bytes=2500)
    assert request.pulled == 3                                             # stopped at the chunk that crossed the line


async def test_a_body_that_is_not_an_object_is_refused():
    with pytest.raises(ValueError, match="must be an object"):
        await _server()._bounded_json(_Request([json.dumps([1, 2]).encode()]), max_bytes=100)


# --- DREAM-580: the same request can be read by two handlers in turn (a real Starlette request) ---

def _starlette_request(body: bytes):
    from starlette.requests import Request
    sent = {"done": False}

    async def receive():
        if sent["done"]:
            return {"type": "http.disconnect"}
        sent["done"] = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/api/prompt", "headers": [], "query_string": b""}, receive)


async def test_a_body_read_by_one_handler_can_be_read_by_the_next():
    """The managed prompt route reads the body and hands the request on; the second read failed (every message
    sent from a managed desktop conversation came back as HTTP 400 'bad json')."""
    server = _server()
    request = _starlette_request(json.dumps({"prompt": "hello", "workspace": "/w"}).encode())
    first = await server._bounded_json(request, max_bytes=1_200_000)
    second = await server._bounded_json(request, max_bytes=4_000_000)
    assert first == second == {"prompt": "hello", "workspace": "/w"}
    assert await request.json() == first                                    # and Starlette's own reader agrees


async def test_a_second_reader_with_a_smaller_allowance_still_refuses():
    server = _server()
    request = _starlette_request(json.dumps({"prompt": "x" * 5000}).encode())
    await server._bounded_json(request, max_bytes=100_000)
    with pytest.raises(ValueError, match="exceeds the supported size"):
        await server._bounded_json(request, max_bytes=1000)


# --- DREAM-589: the size limit and the "must be an object" rule are two things ---

async def test_the_size_limited_reader_returns_json_of_any_type():
    """Seven routes answer for a body that is not an object themselves ("body must be an object"); reading them
    with the object-only reader turned every such answer into "bad json"."""
    server = _server()
    assert await server._bounded_body(_Request([json.dumps(["/login claude"]).encode()]), max_bytes=100) == ["/login claude"]
    with pytest.raises(ValueError, match="exceeds the supported size"):
        await server._bounded_body(_Request([b"x" * 1000] * 50), max_bytes=2500)

