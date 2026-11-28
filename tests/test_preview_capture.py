"""Native preview capture stays scoped to a current trusted document."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dream.desktop.preview_capture import PreviewCapture, capture_request, crop_png


def request():
    return {'id': 'capture-request-1', 'identity': {'session_id': 's1', 'workspace': '/fixture',
            'key': 'file:page.html', 'version': 2, 'digest': '1234abcd'},
            'rect': {'x': 10, 'y': 20, 'width': 300, 'height': 200},
            'viewport': {'width': 1000, 'height': 800}}


def test_request_rejects_wrong_session_workspace_and_unbounded_geometry():
    value = request()
    assert capture_request(json.dumps(value), 's1', '/fixture') == value
    assert capture_request(json.dumps(value), 'old', '/fixture') is None
    assert capture_request(json.dumps(value), 's1', '/other') is None
    for field, bad in [('x', -1), ('y', -5), ('width', 2000), ('height', 0), ('x', True), ('width', float('nan'))]:
        changed = request()
        changed['rect'][field] = bad
        assert capture_request(json.dumps(changed), 's1', '/fixture') is None
    for raw in ['null', '[]', '{', 'a' * 12001]:
        assert capture_request(raw, 's1', '/fixture') is None


def test_request_rejects_missing_identity_and_invalid_version():
    for field in ('session_id', 'workspace', 'key', 'version', 'digest'):
        changed = request()
        del changed['identity'][field]
        assert capture_request(json.dumps(changed), 's1', '/fixture') is None
    for bad in (0, True, '2', 1_000_001):
        changed = request()
        changed['identity']['version'] = bad
        assert capture_request(json.dumps(changed), 's1', '/fixture') is None


def window():
    return SimpleNamespace(address_info=('http://127.0.0.1:1234', 'secret'), session_id='s1',
        workspace_path='/fixture', studio=Mock(), workspace=Mock(), _trusted_studio_document=Mock(return_value=True))


def test_inactive_untrusted_and_inflight_captures_do_not_poll():
    owner = window()
    owner.workspace.get_visible_child_name.return_value = 'studio'
    capture = PreviewCapture(owner)
    capture.poll()
    assert owner.studio.run_javascript.call_count == 1
    capture.poll()
    assert owner.studio.run_javascript.call_count == 1
    capture.busy = False
    owner._trusted_studio_document.return_value = False
    capture.poll()
    assert owner.studio.run_javascript.call_count == 1
    owner._trusted_studio_document.return_value = True
    owner.workspace.get_visible_child_name.return_value = 'bots'
    capture.poll()
    assert owner.studio.run_javascript.call_count == 1


def test_result_is_not_delivered_after_navigation_or_session_switch():
    owner = window()
    owner.workspace.get_visible_child_name.return_value = 'studio'
    capture = PreviewCapture(owner)
    binding = capture.binding()
    owner.session_id = 's2'
    capture._deliver(binding, request(), image='data:image/png;base64,private')
    owner.studio.run_javascript.assert_not_called()
    owner.session_id = 's1'
    owner._trusted_studio_document.return_value = False
    capture._deliver(binding, request(), image='data:image/png;base64,private')
    owner.studio.run_javascript.assert_not_called()


def test_pixel_crop_uses_surface_scale_and_excludes_surrounding_chat():
    cairo = pytest.importorskip('cairo')
    value = request()
    # Double-resolution screenshot. Chat is red; the preview region is blue.
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 2000, 1600)
    context = cairo.Context(surface)
    context.set_source_rgb(1, 0, 0)
    context.paint()
    context.set_source_rgb(0, 0, 1)
    context.rectangle(20, 40, 600, 400)
    context.fill()
    import io
    cropped = cairo.ImageSurface.create_from_png(io.BytesIO(crop_png(surface, value)))
    assert (cropped.get_width(), cropped.get_height()) == (600, 400)
    pixels = bytes(cropped.get_data())
    assert pixels[:4] == b'\xff\x00\x00\xff'
    assert pixels[-4:] == b'\xff\x00\x00\xff'
