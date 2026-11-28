"""Synthetic local fixtures; no user documents, model server or network calls."""
import hashlib
import io
import os
import shutil
import zipfile

from PIL import Image, PngImagePlugin
import pytest
from pptx import Presentation
from pptx.enum.shapes import MSO_AUTO_SHAPE_TYPE
from pptx.util import Inches, Pt

from dream.gui.design_board import BoardError
from dream.gui.design_board_files import BoardFileStore, capabilities


@pytest.fixture
def store(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    return BoardFileStore(workspace, tmp_path / 'assets')


def raster(fmt='PNG', size=(80, 50)):
    output = io.BytesIO()
    image = Image.new('RGB', size, '#c65ca1')
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text('author', 'Fixture metadata removed')
    image.save(output, format=fmt, pnginfo=metadata)
    return output.getvalue()


def deck():
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    text = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    text.text = 'Editable title'
    text.text_frame.paragraphs[0].runs[0].font.size = Pt(24)
    shape = slide.shapes.add_shape(MSO_AUTO_SHAPE_TYPE.RECTANGLE, Inches(1), Inches(3), Inches(2), Inches(1))
    shape.text = 'Shape label'
    slide.shapes.add_picture(io.BytesIO(raster()), Inches(5), Inches(1), Inches(2), Inches(1.5))
    presentation.slides.add_slide(presentation.slide_layouts[6])
    output = io.BytesIO()
    presentation.save(output)
    return output.getvalue()


def rewrite_zip(data, replace=None, append=None):
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as archive, zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as result:
        for entry in archive.infolist():
            payload = archive.read(entry)
            result.writestr(entry.filename, replace(entry.filename, payload) if replace else payload)
        for name, payload in append or []:
            result.writestr(name, payload)
    return output.getvalue()


@pytest.mark.parametrize(('extension', 'fmt'), [('png', 'PNG'), ('jpg', 'JPEG'), ('webp', 'WEBP'),
                                                ('gif', 'GIF'), ('bmp', 'BMP'), ('tiff', 'TIFF')])
def test_raster_reencodes_and_strips_metadata(store, extension, fmt):
    original = raster(fmt)
    result = store.import_file(original, 'sample.' + extension)
    assert result['source']['sha256'] == hashlib.sha256(original).hexdigest()
    assert result['counts'] == {'total': 1, 'selected': [1], 'artboards': 1, 'objects': 1, 'assets': 1}
    meta = result['assets'][0]
    encoded, media_type = store.read_asset(meta['id'])
    assert media_type == 'image/png'
    with Image.open(io.BytesIO(encoded)) as image:
        assert image.size == (80, 50)
        assert image.info == {}
    assert store.list_assets()['assets'] == [meta]
    assert os.stat(store.path / (meta['id'] + '.asset')).st_mode & 0o777 == 0o600


def test_duplicate_import_is_idempotent_and_does_not_modify_board(store):
    first = store.import_file(raster(), 'first.png')
    path = next(store.path.glob('*.asset'))
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    second = store.import_file(raster(), 'again.png')
    assert first['assets'] == second['assets']
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert len(list(store.path.glob('*.asset'))) == 1
    assert not list(store.workspace.iterdir())


def test_animated_gif_reports_first_frame(store):
    output = io.BytesIO()
    Image.new('RGB', (20, 20), 'red').save(output, format='GIF', save_all=True,
                                        append_images=[Image.new('RGB', (20, 20), 'blue')], duration=100)
    result = store.import_file(output.getvalue(), 'animation.gif')
    assert 'first frame' in result['warnings'][0]
    with Image.open(io.BytesIO(store.read_asset(result['assets'][0]['id'])[0])) as image:
        assert image.convert('RGB').getpixel((0, 0)) == (255, 0, 0)


@pytest.mark.parametrize('name', ['../x.png', '/x.png', 'x\\y.png', 'x\n.png', '', 'a' * 241])
def test_bad_names_are_rejected_without_creating_assets(store, name):
    with pytest.raises(BoardError):
        store.import_file(raster(), name)
    assert not store.path.exists()


@pytest.mark.parametrize('name', ['old.ppt', 'macro.pptm', 'document.docx', 'sheet.xlsx', 'layer.psd', 'x.json', 'x.exe'])
def test_unsupported_types_are_honest(store, name):
    with pytest.raises(BoardError, match='Import board JSON|Unsupported file type'):
        store.import_file(b'not converted', name)
    assert not store.path.exists()


@pytest.mark.parametrize('payload,name', [(b'broken', 'x.png'), (raster(), 'x.jpg'), (b'', 'x.png')])
def test_malformed_and_mismatched_images(store, payload, name):
    with pytest.raises(BoardError):
        store.import_file(payload, name)
    assert not store.path.exists()


def test_oversize_rejected_before_parser(store, monkeypatch):
    import dream.gui.design_board_files as files
    monkeypatch.setattr(files, 'MAX_UPLOAD_BYTES', 10)
    with pytest.raises(BoardError, match='20 MiB'):
        store.import_file(b'x' * 11, 'image.png')
    assert not store.path.exists()


def test_pixel_limit_before_decode(store, monkeypatch):
    import dream.gui.design_board_files as files
    monkeypatch.setattr(files, 'MAX_PIXELS', 100)
    with pytest.raises(BoardError, match='16 million'):
        store.import_file(raster(), 'image.png')
    assert not store.path.exists()


def test_safe_svg_remains_vector_and_has_size(store):
    source = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 60"><defs><linearGradient id="g"><stop offset="0" stop-color="#fff"/></linearGradient></defs><rect width="120" height="60" fill="url(#g)"/></svg>'
    result = store.import_file(source, 'vector.svg')
    assert result['assets'][0]['width'] == 120
    assert store.read_asset(result['assets'][0]['id'])[1] == 'image/svg+xml'


@pytest.mark.parametrize('element', [
    '<script>alert(1)</script>', '<foreignObject><div>bad</div></foreignObject>',
    '<image href="https://example.invalid/a.png"/>', '<rect onclick="alert(1)"/>',
    '<rect style="fill:red"/>', '<style>rect{fill:red}</style>',
    '<rect fill="url(https://example.invalid/image)"/>', '<use href="#a"/>',
    '<animate attributeName="width"/>', '<rect xmlns:x="urn:x" x:href="file:///etc/passwd"/>',
])
def test_svg_active_content_is_rejected(store, element):
    with pytest.raises(BoardError, match='SVG'):
        store.import_file(f'<svg xmlns="http://www.w3.org/2000/svg">{element}</svg>'.encode(), 'unsafe.svg')
    assert not store.path.exists()


def test_xml_entities_rejected(store):
    with pytest.raises(BoardError):
        store.import_file(b'<!DOCTYPE svg [<!ENTITY a SYSTEM "file:///etc/passwd">]><svg>&a;</svg>', 'unsafe.svg')
    assert not store.path.exists()


def test_pptx_imports_editable_objects_in_order_and_positions(store):
    result = store.import_file(deck(), 'slides.pptx', [1, 2])
    assert result['editable'] is True
    assert result['counts']['total'] == 2
    assert result['counts']['artboards'] == 2
    board = result['document']['artboards'][0]
    assert board['layout'] == 'free'
    assert [node['type'] for node in board['children']] == ['text', 'shape', 'image']
    assert board['children'][0]['text'] == 'Editable title'
    assert board['children'][0]['frame']['x'] > 0
    assert board['children'][0]['style']['fontSize'] > 10
    assert any('no supported objects' in warning for warning in result['warnings'])
    assert len(result['assets']) == 1


def test_potx_content_type_normalization(store):
    data = rewrite_zip(deck(), lambda name, payload: payload.replace(b'presentationml.presentation.main+xml',
                                                                     b'presentationml.template.main+xml')
                       if name == '[Content_Types].xml' else payload)
    result = store.import_file(data, 'template.potx')
    assert result['format'] == 'potx'
    assert result['counts']['objects'] == 3


@pytest.mark.parametrize('selection', [[], [0], [3], [1, 1], [True], '1', [1] * 9])
def test_slide_selection_must_be_valid_and_unique(store, selection):
    with pytest.raises(BoardError, match='Select'):
        store.import_file(deck(), 'slides.pptx', selection)
    assert not store.path.exists()


@pytest.mark.parametrize('name', ['../outside', '/outside', 'ppt/../outside', 'ppt\\outside',
                                 'ppt/vbaProject.bin', 'ppt/activeX/foo.bin', 'ppt/embeddings/file.bin'])
def test_unsafe_archive_parts(store, name):
    with pytest.raises(BoardError):
        store.import_file(rewrite_zip(deck(), append=[(name, b'bad')]), 'unsafe.pptx')
    assert not store.path.exists()


def test_external_relationship_rejected(store):
    data = rewrite_zip(deck(), lambda name, payload: payload.replace(b'</Relationships>',
                       b'<Relationship Id="bad" Type="http://type" Target="https://example.invalid/" TargetMode="External"/></Relationships>')
                       if name == '_rels/.rels' else payload)
    with pytest.raises(BoardError, match='external relationships'):
        store.import_file(data, 'unsafe.pptx')
    assert not store.path.exists()


def test_duplicate_archive_parts_rejected(store):
    with pytest.warns(UserWarning, match='Duplicate name'):
        data = rewrite_zip(deck(), append=[('ppt/presentation.xml', b'bad')])
    with pytest.raises(BoardError, match='duplicate'):
        store.import_file(data, 'unsafe.pptx')


def test_zip_bomb_ratio_rejected(store):
    data = rewrite_zip(deck(), append=[('junk.bin', b'0' * 1000000)])
    with pytest.raises(BoardError, match='oversized'):
        store.import_file(data, 'unsafe.pptx')


def test_workspace_isolation_and_asset_ids(store, tmp_path):
    result = store.import_file(raster(), 'image.png')
    other = tmp_path / 'other'
    other.mkdir()
    second = BoardFileStore(other, store.root)
    assert second.list_assets()['assets'] == []
    with pytest.raises(BoardError, match='not found'):
        second.read_asset(result['assets'][0]['id'])
    for identifier in ('../x', '/etc/passwd', 'A' * 64, 'x' * 64):
        with pytest.raises(BoardError):
            store.read_asset(identifier)


def test_symlink_and_hardlink_assets_refused(store, tmp_path):
    result = store.import_file(raster(), 'image.png')
    asset_id = result['assets'][0]['id']
    path = store.path / (asset_id + '.asset')
    original = path.read_bytes()
    path.unlink()
    outside = tmp_path / 'outside'
    outside.write_bytes(original)
    path.symlink_to(outside)
    with pytest.raises(OSError):
        store.read_asset(asset_id)
    path.unlink()
    os.link(outside, path)
    with pytest.raises(BoardError, match='private regular'):
        store.read_asset(asset_id)


def test_symlink_directory_refused(store, tmp_path):
    store.root.mkdir(mode=0o700)
    outside = tmp_path / 'outside'
    outside.mkdir()
    store.path.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        store.import_file(raster(), 'image.png')
    assert list(outside.iterdir()) == []


def test_corrupt_asset_not_reused(store):
    result = store.import_file(raster(), 'image.png')
    path = store.path / (result['assets'][0]['id'] + '.asset')
    original = path.read_bytes()
    path.write_bytes(original[:-1] + b'x')
    with pytest.raises(BoardError, match='integrity'):
        store.import_file(raster(), 'again.png')
    assert path.read_bytes() != original


def test_limits_do_not_remove_existing_assets(store, monkeypatch):
    import dream.gui.design_board_files as files
    store.import_file(raster(), 'image.png')
    before = list(store.path.glob('*.asset'))[0].read_bytes()
    monkeypatch.setattr(files, 'MAX_ASSETS', 1)
    with pytest.raises(BoardError, match='256 image asset'):
        store.import_file(raster(size=(81, 50)), 'different.png')
    assert list(store.path.glob('*.asset'))[0].read_bytes() == before


@pytest.mark.skipif(not shutil.which('pdftoppm') or not shutil.which('pdfinfo'), reason='Poppler unavailable')
def test_real_pdf_selected_pages_are_images(store):
    output = io.BytesIO()
    Image.new('RGB', (50, 30), 'red').save(output, format='PDF', save_all=True,
                                        append_images=[Image.new('RGB', (60, 40), 'blue')])
    result = store.import_file(output.getvalue(), 'pages.pdf', [2, 1])
    assert result['editable'] is False
    assert result['counts']['total'] == 2
    assert result['counts']['selected'] == [2, 1]
    assert result['counts']['artboards'] == 2
    assert 'Page 2' in result['document']['artboards'][0]['title']
    assert 'not editable' in result['warnings'][0]
    assert len(result['assets']) == 2


def test_pdf_unavailable_capability(store, monkeypatch):
    import dream.gui.design_board_files as files
    monkeypatch.setattr(files.shutil, 'which', lambda command: None)
    assert capabilities()['formats'][2]['available'] is False
    with pytest.raises(BoardError, match='requires the local Poppler'):
        store.import_file(b'%PDF-invalid', 'x.pdf')


def test_svg_intrinsic_size_cannot_override_bounded_viewbox(store):
    result = store.import_file(b'<svg viewBox="0 0 10 10" width="999999999" height="999999999"><rect width="5" height="5"/></svg>', 'bounded.svg')
    encoded, _ = store.read_asset(result['assets'][0]['id'])
    assert b'width="10"' in encoded
    assert b'999999999' not in encoded


def test_nonprivate_asset_root_refused(store):
    store.root.mkdir(mode=0o777)
    store.root.chmod(0o777)
    with pytest.raises(BoardError, match='private directory'):
        store.import_file(raster(), 'image.png')
    assert not list(store.root.iterdir())


def test_atomic_write_failure_preserves_previous_assets_and_retry(store, monkeypatch):
    import dream.gui.design_board_files as files
    first = store.import_file(raster(), 'first.png')
    before = {path.name: path.read_bytes() for path in store.path.glob('*.asset')}
    replace = files.os.replace

    def failure(*args, **kwargs):
        raise OSError('synthetic disk failure')
    monkeypatch.setattr(files.os, 'replace', failure)
    with pytest.raises(OSError, match='synthetic disk failure'):
        store.import_file(raster(size=(81, 50)), 'second.png')
    assert {path.name: path.read_bytes() for path in store.path.glob('*.asset')} == before
    assert not list(store.path.glob('.asset-*'))
    monkeypatch.setattr(files.os, 'replace', replace)
    second = store.import_file(raster(size=(81, 50)), 'second.png')
    assert first['assets'][0]['id'] != second['assets'][0]['id']
    assert len(store.list_assets()['assets']) == 2


def test_presentation_xml_doctype_is_rejected(store):
    source = rewrite_zip(deck(), lambda name, payload: b'<!DOCTYPE root SYSTEM "file:///etc/passwd"><root/>'
                         if name == 'ppt/presentation.xml' else payload)
    with pytest.raises(BoardError, match='document types'):
        store.import_file(source, 'unsafe.pptx')
    assert not store.path.exists()


def test_partial_invalid_slides_do_not_persist_earlier_images(store):
    presentation = Presentation(io.BytesIO(deck()))
    second = presentation.slides[1]
    shape = second.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    shape.text = 'a' * 10001
    output = io.BytesIO()
    presentation.save(output)
    with pytest.raises(BoardError, match='text limit'):
        store.import_file(output.getvalue(), 'partial.pptx', [1, 2])
    assert not store.path.exists()


def test_total_asset_budget_fails_before_persistence(store, monkeypatch):
    import dream.gui.design_board_files as files
    monkeypatch.setattr(files, 'MAX_IMPORT_PIXELS', 3000)
    with pytest.raises(BoardError, match='import budget'):
        store.import_file(raster(), 'large.png')
    assert not store.path.exists()


def test_repeated_slide_images_share_one_sanitized_asset(store):
    presentation = Presentation(io.BytesIO(deck()))
    presentation.slides[0].shapes.add_picture(io.BytesIO(raster()), Inches(1), Inches(1), Inches(2))
    output = io.BytesIO()
    presentation.save(output)
    result = store.import_file(output.getvalue(), 'duplicates.pptx')
    images = [node for node in result['document']['artboards'][0]['children'] if node['type'] == 'image']
    assert len(images) == 2
    assert images[0]['image']['asset_id'] == images[1]['image']['asset_id']
    assert result['counts']['assets'] == 1


def test_pdf_converter_timeout_does_not_persist(store, monkeypatch):
    import dream.gui.design_board_files as files
    import subprocess
    monkeypatch.setattr(files.shutil, 'which', lambda name: '/usr/bin/' + name)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('fixture', 15)
    monkeypatch.setattr(files.subprocess, 'run', timeout)
    with pytest.raises(BoardError, match='15 second limit'):
        store.import_file(b'%PDF-fixture', 'timeout.pdf')
    assert not store.path.exists()


@pytest.mark.parametrize('version', ['1.0', '1.1', '2.0'])
def test_standard_root_svg_versions_import(store, version):
    source = f'<svg xmlns="http://www.w3.org/2000/svg" version="{version}" viewBox="0 0 20 20"><rect width="20" height="20"/></svg>'.encode()
    result = store.import_file(source, 'versioned.svg')
    assert result['assets'][0]['media_type'] == 'image/svg+xml'
    assert result['counts']['objects'] == 1


@pytest.mark.parametrize('version', ['3.0', '1.1 script', '', ' 1.1'])
def test_unsupported_svg_versions_are_rejected(store, version):
    source = f'<svg version="{version}" viewBox="0 0 20 20"/>'.encode()
    with pytest.raises(BoardError, match='version'):
        store.import_file(source, 'versioned.svg')
    assert not store.path.exists()


def test_svg_version_is_root_only(store):
    with pytest.raises(BoardError, match='version'):
        store.import_file(b'<svg viewBox="0 0 20 20"><rect version="1.1"/></svg>', 'nested.svg')


@pytest.mark.parametrize('parts', [('<text><tspan/>', 'a' * 10001, '</text>'),
                                    ('<text>', 'a' * 6000, '</text><text>' + 'b' * 4001 + '</text>')])
def test_svg_aggregate_text_limit_covers_tails_and_multiple_elements(store, parts):
    source = ('<svg viewBox="0 0 20 20">' + ''.join(parts) + '</svg>').encode()
    with pytest.raises(BoardError, match='10,000'):
        store.import_file(source, 'text.svg')
    assert not store.path.exists()


def test_svg_nested_text_at_limit_preserves_content(store):
    source = ('<svg viewBox="0 0 20 20"><text>' + 'a' * 4000 + '<tspan>' + 'b' * 3000 + '</tspan>'
              + 'c' * 3000 + '</text></svg>').encode()
    result = store.import_file(source, 'nested.svg')
    encoded, _ = store.read_asset(result['assets'][0]['id'])
    assert b'c' * 3000 in encoded


@pytest.mark.parametrize('kind', ['path', 'points', 'mixed'])
def test_svg_geometry_limit_is_aggregate_across_elements(store, kind):
    path = '<path d="M0 0 ' + 'L1 1 ' * 15000 + '"/>'
    points = '<polyline points="' + '1,1 ' * 19000 + '"/>'
    geometry = path * 3 if kind == 'path' else points * 3 if kind == 'points' else path * 2 + points
    with pytest.raises(BoardError, match='200,000.*PNG'):
        store.import_file(('<svg viewBox="0 0 20 20">' + geometry + '</svg>').encode(), 'complex.svg')
    assert not store.path.exists()


def test_presentation_many_runs_preserve_text_first_style_and_mixed_notice(store):
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    shape = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(1))
    shape.text = 'First'
    first = shape.text_frame.paragraphs[0].runs[0]
    first.font.name = 'Arial'
    first.font.size = Pt(22)
    first.font.bold = True
    output = io.BytesIO()
    presentation.save(output)
    data = rewrite_zip(output.getvalue(), lambda name, payload:
                       payload.replace(b'</a:p>', b'<a:r><a:rPr sz="1200"/><a:t> second</a:t></a:r>'
                                       + b'<a:r><a:t/></a:r>' * 1000 + b'</a:p>')
                       if name == 'ppt/slides/slide1.xml' else payload)
    result = store.import_file(data, 'formatted.pptx')
    node = result['document']['artboards'][0]['children'][0]
    assert node['text'] == 'First second'
    assert node['style']['fontFamily'] == 'Arial'
    assert node['style']['fontWeight'] == 'bold'
    assert any('mixed text formatting' in warning for warning in result['warnings'])


def test_presentation_empty_first_run_keeps_its_style_and_reports_mixed_runs(store):
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    shape = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(1))
    paragraph = shape.text_frame.paragraphs[0]
    first = paragraph.add_run()
    first.text = ''
    first.font.name = 'Courier New'
    first.font.bold = True
    second = paragraph.add_run()
    second.text = 'Visible second run'
    second.font.name = 'Arial'
    output = io.BytesIO()
    presentation.save(output)
    result = store.import_file(output.getvalue(), 'empty-first.pptx')
    node = result['document']['artboards'][0]['children'][0]
    assert node['text'] == 'Visible second run'
    assert node['style']['fontFamily'] == 'Courier New'
    assert node['style']['fontWeight'] == 'bold'
    assert any('mixed text formatting' in warning for warning in result['warnings'])
