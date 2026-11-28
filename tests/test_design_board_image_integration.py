"""Registered board image reads honor session policy, revision and workspace scope."""
import base64
import io
from types import SimpleNamespace

from PIL import Image
import pytest

from dream import config
from dream.gui.design_board import DesignBoardStore
from dream.gui.design_board_files import BoardFileStore
from dream.tools import context
from dream.tools.design_tools import read_design_board


@pytest.fixture
def image_board(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    store = DesignBoardStore(workspace)
    data = io.BytesIO()
    Image.new('RGBA', (40, 20), (20, 40, 120, 160)).save(data, format='PNG')
    imported = BoardFileStore(workspace).import_file(data.getvalue(), 'sample.png')
    board = store.append_document(imported['document'], 0)['board']
    node = board['artboards'][0]['children'][0]
    return store, node


async def test_registered_image_view_returns_real_cropped_pixels_without_mutation(image_board):
    store, node = image_board
    before = store.path.read_bytes()
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None, multimodal=True)):
        result = await read_design_board.handler({'view': 'image', 'node_id': node['id'], 'expected_revision': 1})
    assert not result.get('is_error'), result
    assert [item['type'] for item in result['content']] == ['text', 'image']
    pixels = Image.open(io.BytesIO(base64.b64decode(result['content'][1]['data'])))
    assert pixels.size == (40, 20) and pixels.getpixel((5, 5)) == (20, 40, 120, 160)
    assert store.path.read_bytes() == before


async def test_disabled_image_policy_refuses_before_asset_bytes_and_never_uses_helper(image_board, monkeypatch):
    store, node = image_board
    def forbidden(*args, **kwargs):
        pytest.fail('Disabled image view must not read pixels or invoke another provider')
    monkeypatch.setattr(BoardFileStore, 'read_asset', forbidden)
    from dream.core import vision_helper
    monkeypatch.setattr(vision_helper, 'describe', forbidden)
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None, multimodal=False,
                                            vision_helper='configured-provider')):
        result = await read_design_board.handler({'view': 'image', 'node_id': node['id']})
    assert result.get('is_error') and 'disabled' in result['content'][0]['text']


@pytest.mark.parametrize('args', [
    {'view': 'image'}, {'view': 'image', 'node_id': 'missing'},
    {'view': 'image', 'node_id': 'missing', 'annotation_id': 'note'},
    {'view': 'image', 'node_id': 'missing', 'breakpoint': 'phone'},
    {'view': 'image', 'node_id': 'missing', 'expected_revision': 0},
])
async def test_bad_or_stale_image_requests_do_not_read_assets(image_board, args, monkeypatch):
    store, _ = image_board
    monkeypatch.setattr(BoardFileStore, 'read_asset', lambda *a: pytest.fail('No pixel read for invalid request'))
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None, multimodal=True)):
        assert (await read_design_board.handler(args)).get('is_error')


async def test_bound_other_workspace_cannot_view_original_image(image_board, tmp_path):
    _, node = image_board
    other = tmp_path / 'other'
    other.mkdir()
    with context.bind_context(SimpleNamespace(workspace=other, emit=None, multimodal=True)):
        result = await read_design_board.handler({'view': 'image', 'node_id': node['id']})
    assert not any(item['type'] == 'image' for item in result['content'])


async def test_positive_stale_revision_on_valid_image_refuses_before_pixels(image_board, monkeypatch):
    store, node = image_board
    before = store.path.read_bytes()
    monkeypatch.setattr(BoardFileStore, 'read_asset', lambda *a: pytest.fail('Stale image must not read pixels'))
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None, multimodal=True)):
        result = await read_design_board.handler({'view': 'image', 'node_id': node['id'], 'expected_revision': 2})
    assert result.get('is_error') and 'changed after selection' in result['content'][0]['text']
    assert store.path.read_bytes() == before
