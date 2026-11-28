"""Portable board round trips using synthetic designs and image bytes only."""
import copy
import hashlib
import io
import json
import stat
import zipfile

from PIL import Image, PngImagePlugin
import pytest

from dream.gui.design_board import BoardError, template_document
from dream.gui.design_board_bundle import export_bundle, import_bundle
from dream.gui.design_board_files import BoardFileStore


@pytest.fixture
def pair(tmp_path):
    stores = []
    for name in ('source', 'destination'):
        workspace = tmp_path / name
        workspace.mkdir()
        stores.append(BoardFileStore(workspace, tmp_path / 'private-assets'))
    return stores


def png(color='purple'):
    stream = io.BytesIO()
    Image.new('RGB', (20, 15), color).save(stream, format='PNG')
    return stream.getvalue()


def source_board(store):
    return store.import_file(png(), 'artwork.png')['document']


def unpack(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {entry.filename: archive.read(entry) for entry in archive.infolist()}


def pack(parts, *, extra=None, compression=zipfile.ZIP_STORED):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
        if extra:
            archive.writestr(*extra)
    return output.getvalue()


def edit_json(parts, name, edit):
    payload = json.loads(parts[name])
    edit(payload)
    parts[name] = json.dumps(payload).encode()
    return parts


def test_image_bundle_roundtrip_across_workspaces_preserves_pixels_and_document(pair):
    source, destination = pair
    board = source_board(source)
    exported = export_bundle(board, source)
    result = destination.import_file(exported, 'saved.dreamboard')
    assert result['document'] == board
    assert result['format'] == 'dreamboard'
    assert result['editable'] is True
    image_id = board['artboards'][0]['children'][0]['image']['asset_id']
    assert source.read_asset(image_id) == destination.read_asset(image_id)
    assert result['counts']['assets'] == 1
    assert result['source']['sha256'] == hashlib.sha256(exported).hexdigest()
    assert not list(destination.workspace.iterdir())
    assert export_bundle(board, source) == exported


def test_svg_bundle_roundtrip(pair):
    source, destination = pair
    board = source.import_file(b'<svg viewBox="0 0 20 10"><rect width="20" height="10" fill="#aabbcc"/></svg>', 'vector.svg')['document']
    result = import_bundle(export_bundle(board, source), destination)
    assert result['assets'][0]['media_type'] == 'image/svg+xml'
    assert result['document'] == board


def test_only_referenced_images_are_exported_and_no_library_scan(pair, monkeypatch):
    source, _ = pair
    board = source_board(source)
    unused = source.import_file(png('red'), 'unrelated.png')['assets'][0]['id']
    monkeypatch.setattr(source, 'list_assets', lambda: pytest.fail('Do not enumerate unrelated assets'))
    members = unpack(export_bundle(board, source))
    assert len(members) == 3
    assert unused not in ''.join(members)
    assert 'manifest.json' in members and 'board.json' in members


def test_nested_duplicate_image_references_bundle_once(pair):
    source, destination = pair
    board = source_board(source)
    image = copy.deepcopy(board['artboards'][0]['children'][0])
    image['id'] = 'image_second'
    board['artboards'][0]['children'].append({'id': 'group_nested', 'name': 'Group', 'type': 'group',
                                            'locked': False, 'style': {}, 'children': [image]})
    result = import_bundle(export_bundle(board, source), destination)
    assert result['counts']['objects'] == 3
    assert result['counts']['assets'] == 1


def test_text_only_and_empty_board_supported(pair):
    source, destination = pair
    for template in ('blank', 'lucid'):
        board = template_document(template)
        result = import_bundle(export_bundle(board, source), destination)
        assert result['document'] == board
        assert result['assets'] == []
    assert not source.path.exists()
    assert not destination.path.exists()


def test_duplicate_import_reuses_asset_without_rewrite(pair):
    source, destination = pair
    exported = export_bundle(source_board(source), source)
    first = import_bundle(exported, destination)
    path = destination.path / (first['assets'][0]['id'] + '.asset')
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    assert import_bundle(exported, destination)['assets'] == first['assets']
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_readonly_artifact_references_rejected(pair):
    source, _ = pair
    board = template_document('blank')
    board['artboards'].append({'id': 'reference_board', 'title': 'Reference', 'x': 0, 'y': 0,
                              'width': 400, 'height': 300, 'background': '#ffffff', 'children': [],
                              'reference': {'key': 'artifact', 'title': 'Reference', 'kind': 'html',
                                            'path': 'private/source.html', 'session': 'private-session'}})
    with pytest.raises(BoardError, match='read-only artifact references'):
        export_bundle(board, source)


@pytest.mark.parametrize('name', ['../outside', '/etc/passwd', 'assets/../bad.png',
                                 'assets\\bad.png', 'history.json', 'workspace.json', 'vbaProject.bin'])
def test_extra_and_traversal_entries_rejected_without_writes(pair, name):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    parts[name] = b'private'
    with pytest.raises(BoardError, match='unexpected or unsafe'):
        import_bundle(pack(parts), destination)
    assert not destination.path.exists()


def test_duplicate_entries_rejected(pair):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    with pytest.warns(UserWarning, match='Duplicate name'):
        data = pack(parts, extra=('board.json', parts['board.json']))
    with pytest.raises(BoardError, match='duplicate'):
        import_bundle(data, destination)


@pytest.mark.parametrize('change', [lambda m: m.update(schema_version=2), lambda m: m.update(schema_version=True),
                                   lambda m: m.update(kind='other'), lambda m: m.update(board='../board.json'),
                                   lambda m: m.update(extra='private'), lambda m: m.update(warnings=['arbitrary']),
                                   lambda m: m['assets'].append(m['assets'][0])])
def test_manifest_contract_is_strict(pair, change):
    source, destination = pair
    parts = edit_json(unpack(export_bundle(source_board(source), source)), 'manifest.json', change)
    with pytest.raises(BoardError):
        import_bundle(pack(parts), destination)
    assert not destination.path.exists()


def test_missing_asset_rejected_before_persistence(pair):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    del parts[next(name for name in parts if name.startswith('assets/'))]
    with pytest.raises(BoardError, match='missing'):
        import_bundle(pack(parts), destination)
    assert not destination.path.exists()


def test_extra_unreferenced_asset_rejected(pair):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    second = source.import_file(png('red'), 'red.png')['assets'][0]
    parts[f'assets/{second["id"]}.png'] = source.read_asset(second['id'])[0]
    edit_json(parts, 'manifest.json', lambda m: m['assets'].append(second))
    with pytest.raises(BoardError, match='exactly match'):
        import_bundle(pack(parts), destination)
    assert not destination.path.exists()


@pytest.mark.parametrize('field,value', [('width', 99), ('height', True), ('size', 1)])
def test_forged_asset_metadata_rejected(pair, field, value):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    edit_json(parts, 'manifest.json', lambda m: m['assets'][0].update({field: value}))
    with pytest.raises(BoardError, match='metadata'):
        import_bundle(pack(parts), destination)
    assert not destination.path.exists()


def test_corrupt_asset_hash_rejected(pair):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    name = next(name for name in parts if name.startswith('assets/'))
    parts[name] = parts[name][:-1] + b'x'
    with pytest.raises(BoardError, match='SHA-256'):
        import_bundle(pack(parts), destination)
    assert not destination.path.exists()


def test_noncanonical_png_metadata_rejected_even_with_matching_hash(pair):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    old = json.loads(parts['manifest.json'])['assets'][0]
    stream = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    info.add_text('author', 'Private metadata')
    Image.new('RGBA', (20, 15), 'purple').save(stream, format='PNG', pnginfo=info)
    raw = stream.getvalue()
    new_id = hashlib.sha256(raw).hexdigest()
    del parts[f'assets/{old["id"]}.png']
    parts[f'assets/{new_id}.png'] = raw
    edit_json(parts, 'manifest.json', lambda m: m['assets'][0].update(id=new_id, size=len(raw)))
    edit_json(parts, 'board.json', lambda b: b['artboards'][0]['children'][0]['image'].update(asset_id=new_id))
    with pytest.raises(BoardError, match='canonical'):
        import_bundle(pack(parts), destination)
    assert not destination.path.exists()


def test_symlink_entry_refused(pair):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as archive:
        for name, payload in parts.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, payload)
    with pytest.raises(BoardError, match='unsafe'):
        import_bundle(output.getvalue(), destination)


def test_duplicate_json_fields_rejected(pair):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    parts['manifest.json'] = parts['manifest.json'][:-1] + b',"schema_version":1}'
    with pytest.raises(BoardError, match='duplicate fields'):
        import_bundle(pack(parts), destination)


def test_bundle_byte_limit_before_read_and_export(pair, monkeypatch):
    import dream.gui.design_board_bundle as bundle
    source, destination = pair
    board = source_board(source)
    exported = export_bundle(board, source)
    monkeypatch.setattr(bundle, 'MAX_UPLOAD_BYTES', 100)
    with pytest.raises(BoardError, match='20 MiB'):
        import_bundle(exported, destination)
    with pytest.raises(BoardError, match='20 MiB'):
        export_bundle(board, source)


def test_selection_is_not_silently_ignored_for_portable_board(pair):
    source, destination = pair
    exported = export_bundle(source_board(source), source)
    with pytest.raises(BoardError, match='selection does not apply'):
        destination.import_file(exported, 'board.dreamboard', [1])


def test_export_strips_source_recovery_and_detaches_components_without_mutating_original(pair):
    source, destination = pair
    board = source_board(source)
    node = board['artboards'][0]['children'][0]
    node['source_binding'] = {'path': 'private-source/component.py', 'component': 'SecretComponent',
                              'prefix': 'private prefix', 'suffix': 'private suffix'}
    node['component'] = {'id': 'workspace_component', 'state': 'default', 'version': 1,
                         'node_ids': {'source_image': node['id']}}
    before = copy.deepcopy(board)
    raw = export_bundle(board, source)
    assert b'private-source' not in raw
    assert b'private prefix' not in raw
    assert b'SecretComponent' not in raw
    assert b'workspace_component' not in raw
    assert board == before
    result = import_bundle(raw, destination)
    imported = result['document']['artboards'][0]['children'][0]
    assert 'source_binding' not in imported and 'component' not in imported
    assert imported['image'] == node['image']
    assert len(result['warnings']) == 2


@pytest.mark.parametrize('field,value', [
    ('source_binding', {'path': 'source.py', 'component': 'Card', 'prefix': 'secret', 'suffix': ''}),
    ('component', {'id': 'component', 'state': 'default', 'version': 1, 'node_ids': {'source': 'placeholder'}}),
])
def test_import_rejects_workspace_links_and_recovery_payloads(pair, field, value):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    edit_json(parts, 'board.json', lambda b: b['artboards'][0]['children'][0].update({field: value}))
    with pytest.raises(BoardError, match='Portable boards cannot contain|Component'):
        import_bundle(pack(parts), destination)
    assert not destination.path.exists()


def test_source_provenance_cannot_smuggle_private_path(pair):
    source, _ = pair
    board = source_board(source)
    board['artboards'][0]['import_source']['name'] = '/private/path/original.png'
    with pytest.raises(BoardError, match='paths'):
        export_bundle(board, source)


def test_malformed_manifest_warning_types_rejected(pair):
    source, destination = pair
    parts = unpack(export_bundle(source_board(source), source))
    edit_json(parts, 'manifest.json', lambda m: m.update(warnings=[{}]))
    with pytest.raises(BoardError, match='manifest'):
        import_bundle(pack(parts), destination)
