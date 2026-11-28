"""The four Studio write routes share the bounded JSON reader."""
import json

import pytest

from dream.gui import lucid_routes, memory_routes, skill_routes
from dream.gui.server import StudioServer
from test_bounded_bodies_574 import _Request, _server


@pytest.fixture(params=[
    (None, "/api/follow", 100_000, "Follow request is too large.", 'Expected {"on": true|false}'),
    (skill_routes, "/api/presets", 32_768, "Preset request is too large.", "Expected a preset object."),
    (memory_routes, "/api/memory/{scope}/{name}", 768_000, "Memory request is too large.", "Expected a memory object."),
    (lucid_routes, "/api/lucid/{scope}/{key}", 768_000, "That request is too large.", "Expected an object."),
])
def route(request, monkeypatch):
    module, path, expected_cap, overflow_message, shape_message = request.param
    server = _server()
    server.token = "fixture"
    server._session_source = {}
    endpoint = (server._follow if module is None
                else next(item.endpoint for item in module.routes(server) if item.path == path))
    original_reader = StudioServer._bounded_body

    async def small_cap(incoming, max_bytes):
        assert max_bytes == expected_cap
        return await original_reader(incoming, max_bytes=8)

    monkeypatch.setattr(StudioServer, "_bounded_body", staticmethod(small_cap))
    return endpoint, overflow_message, shape_message


def _post(chunks):
    incoming = _Request(chunks)
    incoming.headers = {"x-dream-token": "fixture"}
    incoming.method = "POST"
    incoming.path_params = {}
    return incoming


async def test_overflow_stops_at_the_first_excess_chunk(route):
    endpoint, overflow_message, _ = route
    incoming = _post([b"[]      ", b" ", b" "])
    response = await endpoint(incoming)
    assert response.status_code == 413
    assert json.loads(response.body) == {"error": overflow_message}
    assert incoming.pulled == 2


async def test_exactly_at_cap_reaches_route_shape_validation(route):
    endpoint, _, shape_message = route
    response = await endpoint(_post([b"[]", b"      "]))
    assert response.status_code == 400
    assert json.loads(response.body) == {"error": shape_message}
