"""Small deterministic malformed inputs must not escape the file-import boundary."""
import base64
import io
import json
import random
import zipfile

import pytest

from dream import config
from dream.gui.design_board import BoardError, DesignBoardStore, validate_document
from dream.gui.design_board_bundle import export_bundle
from dream.gui.design_board_files import BoardFileStore
from test_design_board_bundle import pack, unpack
from test_design_board_files import deck, raster, rewrite_zip
from test_design_board_file_routes import client as _client

client = _client


@pytest.fixture(scope='module')
def originals(tmp_path_factory):
    root = tmp_path_factory.mktemp('file-mutation-originals')
    source = BoardFileStore(root, root / 'assets')
    board = source.import_file(raster(), 'original.png')['document']
    return {'png': raster(), 'svg': b'<svg xmlns="http://www.w3.org/2000/svg" width="30" height="20"><rect width="20" height="10" fill="#7947a8"/></svg>',
            'pptx': deck(), 'dreamboard': export_bundle(board, source)}


def mutate(data, case):
    """Seeded truncation, overwrite, deletion, insertion and trailing bytes."""
    rng = random.Random(362000 + case)
    position = rng.randrange(len(data))
    length = rng.randrange(1, min(12, len(data) - position) + 1)
    replacement = rng.randbytes(length)
    match case % 5:
        case 0:
            return data[:position]
        case 1:
            return data[:position] + replacement + data[position + length:]
        case 2:
            return data[:position] + data[position + length:]
        case 3:
            return data[:position] + replacement + data[position:]
        case _:
            return data + replacement


def attempt(tmp_path, monkeypatch, payload, extension):
    assert len(payload) < 100 * 1024
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    board = DesignBoardStore(workspace)
    board.create('lucid', 0)
    persisted = board.path.read_bytes()
    assets = BoardFileStore(workspace, tmp_path / 'assets')
    before_assets = assets.list_assets()
    try:
        result = assets.import_file(payload, 'candidate.' + extension)
    except BoardError:
        assert assets.list_assets() == before_assets
    except Exception:
        # Preserve the exact tiny synthetic input in pytest's private test folder.
        (tmp_path / ('unexpected.' + extension)).write_bytes(payload)
        assert board.path.read_bytes() == persisted
        assert assets.list_assets() == before_assets
        raise
    else:
        validate_document(result['document'])
        assert result['document']['artboards']
        assert isinstance(result['warnings'], list)
        for asset in result['assets']:
            data, media_type = assets.read_asset(asset['id'])
            assert data and media_type in ('image/png', 'image/svg+xml')
    assert board.path.read_bytes() == persisted
    assert not list(workspace.iterdir())


@pytest.mark.parametrize('extension', ['png', 'svg', 'pptx', 'dreamboard'])
@pytest.mark.parametrize('case', range(40))
def test_bounded_seeded_file_corruptions_are_controlled(originals, tmp_path, monkeypatch, extension, case):
    attempt(tmp_path, monkeypatch, mutate(originals[extension], case), extension)


@pytest.mark.parametrize('case', range(24))
def test_presentation_xml_corruption_inside_valid_zip_is_controlled(originals, tmp_path, monkeypatch, case):
    targets = ('ppt/presentation.xml', 'ppt/slides/slide1.xml', '[Content_Types].xml')
    target = targets[case % len(targets)]
    payload = rewrite_zip(originals['pptx'], replace=lambda name, data: mutate(data, case) if name == target else data)
    attempt(tmp_path, monkeypatch, payload, 'pptx')


@pytest.mark.parametrize('case', range(24))
def test_portable_json_corruption_inside_valid_zip_is_controlled(originals, tmp_path, monkeypatch, case):
    parts = unpack(originals['dreamboard'])
    target = ('manifest.json', 'board.json')[case % 2]
    parts[target] = mutate(parts[target], case)
    attempt(tmp_path, monkeypatch, pack(parts), 'dreamboard')


@pytest.mark.parametrize('extension', ['pptx', 'dreamboard'])
def test_archive_invalid_utf8_filename_is_controlled(originals, tmp_path, monkeypatch, extension):
    # Valid ZIP structure, but the UTF-8 flag disagrees with its member-name bytes.
    data = bytearray(originals[extension])
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        offset = archive.start_dir
    flags = int.from_bytes(data[offset + 8:offset + 10], 'little') | 0x800
    data[offset + 8:offset + 10] = flags.to_bytes(2, 'little')
    data[offset + 46] = 0xff
    attempt(tmp_path, monkeypatch, bytes(data), extension)


@pytest.mark.parametrize('replacement', [None, [], {}, True, 1, '\ud800'])
def test_portable_json_type_and_unicode_boundaries(originals, tmp_path, monkeypatch, replacement):
    parts = unpack(originals['dreamboard'])
    document = json.loads(parts['board.json'])
    document['title'] = replacement
    parts['board.json'] = json.dumps(document).encode()
    attempt(tmp_path, monkeypatch, pack(parts), 'dreamboard')


@pytest.mark.parametrize('extension', ['pptx', 'dreamboard'])
def test_archive_deleted_header_byte_cannot_escape_as_negative_seek(originals, tmp_path, monkeypatch, extension):
    original = originals[extension]
    attempt(tmp_path, monkeypatch, original[:10] + original[11:], extension)


def missing_content_type(data):
    return rewrite_zip(data, replace=lambda name, body: body.replace(b' ContentType=', b' MissingType=', 1)
                       if name == '[Content_Types].xml' else body)


def test_presentation_missing_required_xml_attribute_is_controlled(originals, tmp_path, monkeypatch):
    attempt(tmp_path, monkeypatch, missing_content_type(originals['pptx']), 'pptx')


async def test_malformed_presentation_attribute_returns_client_error(client, originals):
    response = await client.post('/api/design-board/files/preview', json={
        'workspace': str(client.workspace), 'filename': 'missing-attribute.pptx',
        'content_base64': base64.b64encode(missing_content_type(originals['pptx'])).decode(),
    })
    assert response.status_code == 400, response.text
    assert client.factory(client.workspace).list_assets() == {'assets': []}


@pytest.mark.parametrize('decorations', [
    b'<!-- Exported by a vector editor -->',
    b'<?editor metadata="inert"?>',
    b'<?xml-stylesheet href="https://external.invalid/style.css" type="text/css"?>',
    b'<!-- harmless comment --><?editor instruction="ignored"?>',
])
def test_svg_comments_and_processing_instructions_are_stripped(tmp_path, decorations):
    source = b'<svg xmlns="http://www.w3.org/2000/svg" width="30" height="20">' + decorations + b'<rect width="20" height="10"/></svg>'
    assets = BoardFileStore(tmp_path, tmp_path / 'assets')
    result = assets.import_file(source, 'editor-export.svg')
    sanitized, mime = assets.read_asset(result['assets'][0]['id'])
    assert mime == 'image/svg+xml' and b'<rect' in sanitized
    assert b'<!--' not in sanitized and b'<?' not in sanitized and b'external.invalid' not in sanitized
