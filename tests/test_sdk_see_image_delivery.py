"""Native CLI parent bridge preserves accepted see pixels, without widening other tools."""
import base64
from contextlib import asynccontextmanager
import io
import random

import httpx
from PIL import Image
import pytest
from starlette.applications import Starlette

from dream.mcp.bridge import BridgeError, ParentBridgeClient, SessionToolBridge
from dream.core.engine import Engine
from dream.core.task_checkpoints import wrap_tool as checkpoint_tool
from dream.extensions import guard_tool
from dream.tools.context import ToolContext, bind_context
from dream.tools.vision import view_image


@asynccontextmanager
async def bridge_for(tools, callback):
    parent = SessionToolBridge('image-fixture', lambda: tools, callback)
    parent.publish('http://127.0.0.1:8123')
    client = ParentBridgeClient(parent.discovery_path, transport=httpx.ASGITransport(
        app=Starlette(routes=parent.routes()), client=('127.0.0.1', 1234)))
    try:
        yield client
    finally:
        await client.close()
        await parent.close()


@pytest.fixture(scope='module')
def large_png():
    # Incompressible, deterministic, real RGB pixels; no owner files or model.
    image = Image.frombytes('RGB', (1500, 1500), random.Random(42).randbytes(6_750_000))
    output = io.BytesIO()
    image.save(output, format='PNG')
    data = output.getvalue()
    assert 6_400_000 < len(data) < 8_000_000
    return data


@pytest.mark.parametrize('count', [1, 6])
async def test_actual_see_pixels_survive_parent_bridge(tmp_path, large_png, count):
    path = tmp_path / 'fixture.png'
    path.write_bytes(large_png)
    calls = []
    async def call(name, arguments):
        calls.append(name)
        with bind_context(ToolContext(None, None, None, 'image-fixture', workspace=tmp_path, multimodal=True)):
            return await view_image.handler(arguments)
    # Production registry/Engine wrapper chain, without creating an owner
    # Engine or invoking its model/permission/session lifecycle. The fixture's
    # parent callback above owns dispatch, as it does in the real bridge.
    wrapped = Engine.__new__(Engine)._wrap_tool(checkpoint_tool(guard_tool(view_image)))
    async with bridge_for([wrapped], call) as client:
        result = await client.call_tool('view_image', {'paths': [path.name] * count})
    images = [part for part in result.content if part.type == 'image']
    assert not result.is_error and len(images) == count and calls == ['view_image']
    assert all(base64.b64decode(part.data, validate=True) == large_png for part in images)


@pytest.mark.parametrize('name', ['other_tool', 'view_image'])
async def test_large_image_from_arbitrary_named_tool_keeps_original_limit(large_png, name):
    schema = {'name': name, 'description': 'untrusted name', 'inputSchema': {'type': 'object'}}
    async def call(name, arguments):
        return {'content': [{'type': 'image', 'mimeType': 'image/png',
                             'data': base64.b64encode(large_png).decode()}]}
    async with bridge_for([schema], call) as client:
        with pytest.raises(BridgeError, match='HTTP 502'):
            await client.call_tool(name, {})


async def test_see_does_not_grant_large_text_result_allowance():
    async def call(name, arguments):
        return {'content': [{'type': 'text', 'text': 'x' * (8 * 1024 * 1024)}]}
    async with bridge_for([view_image], call) as client:
        with pytest.raises(BridgeError, match='HTTP 502'):
            await client.call_tool('view_image', {})


async def test_six_maximum_size_image_blocks_fit_without_decoding_or_changing_pixels():
    # Serialization boundary only: decoding/format checks belong to real see.
    data = base64.b64encode(bytes(8_000_000)).decode()
    async def call(name, arguments):
        return {'content': [{'type': 'image', 'mimeType': 'image/png', 'data': data}] * 6}
    async with bridge_for([view_image], call) as client:
        result = await client.call_tool('view_image', {})
    assert len(result.content) == 6
    assert all(part.data == data for part in result.content)


@pytest.mark.parametrize('fault', ['seven_images', 'oversized_image', 'oversized_metadata'])
async def test_expanded_see_response_still_enforces_image_contract(fault):
    data = base64.b64encode(bytes(1_000_000 if fault == 'seven_images' else 8_000_001)).decode()
    block = {'type': 'image', 'mimeType': 'image/png', 'data': data}
    value = {'content': [block] * (7 if fault == 'seven_images' else 1)}
    if fault == 'oversized_metadata':
        block['data'] = base64.b64encode(bytes(6_400_000)).decode()
        value['structuredContent'] = {'text': 'x' * (8 * 1024 * 1024)}
    async def call(name, arguments):
        return value
    async with bridge_for([view_image], call) as client:
        with pytest.raises(BridgeError, match='HTTP 502'):
            await client.call_tool('view_image', {})


async def test_client_rejects_large_non_image_response_even_for_see():
    async def call(name, arguments):
        return {'content': []}
    async with bridge_for([view_image], call) as client:
        await client._http.aclose()
        client._http = httpx.AsyncClient(base_url='http://fixture.invalid', transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={'content': [{'type': 'text', 'text': 'x' * (8 * 1024 * 1024)}]})))
        with pytest.raises(BridgeError, match='image result limits'):
            await client.call_tool('view_image', {})
