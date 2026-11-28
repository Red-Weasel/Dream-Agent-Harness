"""Board pixels survive shared execution and provider serialization, without live models."""
import base64
import io
import json
from dataclasses import replace

import httpx
from PIL import Image
import pytest

from dream import config
from dream.core import vision_helper
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.backends.transports.anthropic import AnthropicMessagesTransport
from dream.core.backends.transports.antigravity import AntigravityTransport
from dream.core.backends.transports.chat import ChatCompletionsTransport
from dream.core.backends.transports.codex import CodexResponsesTransport
from dream.core.backends.transports.gemini import GeminiTransport
from dream.core.backends.transports.responses import OpenAIResponsesTransport
from dream.core.providers import get_provider
from dream.gui.design_board import DesignBoardStore
from dream.gui.design_board_files import BoardFileStore
from dream.tools.context import ToolContext, bind_context
from dream.tools.design_tools import read_design_board
from test_compaction import _FakeClient, _text_round, _tool_round


@pytest.fixture
def cropped_board(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    store = DesignBoardStore(workspace)
    image = Image.new('RGBA', (80, 40), 'red')
    image.paste((0, 0, 255, 123), (40, 0, 80, 40))
    output = io.BytesIO()
    image.save(output, format='PNG')
    imported = BoardFileStore(workspace).import_file(output.getvalue(), 'stripes.png')
    board = store.append_document(imported['document'], 0)['board']
    node = board['artboards'][0]['children'][0]
    node['image']['crop'] = {'x': .5, 'y': 0, 'width': .5, 'height': 1}
    saved = store.save(board, board['revision'])['board']
    return store, node['id'], saved['revision']


async def board_turn(fixture, *, multimodal=True):
    store, node_id, revision = fixture
    before = store.path.read_bytes()
    backend = OpenAICompatBackend(
        provider=replace(get_provider('machx'), multimodal=True),
        model='fixture', system_prompt='Fixture', tools=[read_design_board], permission_cb=None)
    args = {'view': 'image', 'node_id': node_id, 'expected_revision': revision}
    backend._client = _FakeClient([
        _tool_round('read_design_board', json.dumps(args)), _text_round()])
    with bind_context(ToolContext(None, None, None, 'fixture', workspace=store.workspace,
                                  multimodal=multimodal, vision_helper='configured-provider')):
        events = [event async for event in backend.ask('Inspect this saved board image crop')]
    assert len(backend._client.payloads) == 2
    assert store.path.read_bytes() == before
    return backend._client.payloads[1], events


def chat_pixels(body):
    return [part['image_url']['url'].split(',', 1)[1] for message in body['messages']
            if isinstance(message.get('content'), list) for part in message['content']
            if part.get('type') == 'image_url']


def wire_pixels(route, request):
    if route == 'chat':
        return chat_pixels(ChatCompletionsTransport._wire(request))
    if route == 'anthropic':
        body = AnthropicMessagesTransport(timeout=httpx.Timeout(10)).build(request)
        return [part['source']['data'] for message in body['messages']
                for part in message['content'] if part.get('type') == 'image']
    if route == 'gemini_subscription':
        body = AntigravityTransport(credentials=None, session_id='fixture').build(request)
        return [part['inlineData']['data'] for message in body['request']['contents']
                for part in message['parts'] if 'inlineData' in part]
    if route == 'gemini_api':
        body = GeminiTransport(api_key='fixture-only', base_url='https://unused.invalid/v1',
                               timeout=httpx.Timeout(10)).build(request)
        return [part['inlineData']['data'] for message in body['contents']
                for part in message['parts'] if 'inlineData' in part]
    if route == 'codex':
        transport = CodexResponsesTransport(credentials=None, session_id='fixture', model_card={'images': True})
    else:
        transport = OpenAIResponsesTransport(credentials=None, base_url='https://unused.invalid/v1',
                                            session_id='fixture', timeout=httpx.Timeout(10),
                                            model_card={'images': True})
    body = transport.build(request)
    return [part['image_url'].split(',', 1)[1] for message in body['input']
            for part in message.get('content', []) if part.get('type') == 'input_image']


@pytest.mark.parametrize('route', ['chat', 'anthropic', 'gemini_subscription', 'gemini_api', 'codex', 'responses'])
async def test_saved_crop_pixels_survive_actual_tool_execution_and_provider_wire(cropped_board, route):
    payload, events = await board_turn(cropped_board)
    assert not any(event.data.get('is_error') for event in events if event.kind == 'tool_result')
    actual = chat_pixels(payload)
    assert len(actual) == 1
    with Image.open(io.BytesIO(base64.b64decode(actual[0], validate=True))) as pixels:
        assert pixels.size == (40, 40)
        assert pixels.tobytes() == bytes((0, 0, 255, 123)) * (40 * 40)
    tool_result = next(message for message in payload['messages'] if message['role'] == 'tool')
    # Generic tool text retains an [image] placeholder after the JSON metadata;
    # pixels themselves travel in the separate visual evidence message.
    metadata = json.loads(tool_result['content'].splitlines()[1])
    assert metadata['revision'] == cropped_board[2]
    assert metadata['node_id'] == cropped_board[1]
    assert metadata['crop_pixels'] == [40, 0, 80, 40]
    assert metadata['view'] == 'original_asset_crop_pixels'
    # Provider-specific reply signatures are unrelated to this observation. Feed the
    # actual shared-loop evidence to each serializer, as in test_see_image_delivery.
    evidence = next(message for message in payload['messages']
                    if message.get('name') == 'dream_visual_evidence')
    request = {'model': 'fixture', 'messages': [evidence], 'max_tokens': 1024}
    assert wire_pixels(route, request) == actual


async def test_vision_off_real_tool_round_reads_no_pixels_calls_no_helper(cropped_board, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Vision-off board inspection must not read pixels or call a helper')
    monkeypatch.setattr(BoardFileStore, 'read_asset', forbidden)
    monkeypatch.setattr(vision_helper, 'describe', forbidden)
    payload, events = await board_turn(cropped_board, multimodal=False)
    assert chat_pixels(payload) == []
    assert not any(message.get('name') == 'dream_visual_evidence' for message in payload['messages'])
    results = [event for event in events if event.kind == 'tool_result']
    assert len(results) == 1 and results[0].data.get('is_error')
    message = next(message for message in payload['messages'] if message['role'] == 'tool')
    assert 'Image input is disabled' in message['content']
