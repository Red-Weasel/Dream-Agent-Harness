"""Upload contract regressions from Rust audit B-35 through B-38."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from starlette.requests import Request

from dream.gui.uploads import (
    MAX_FILE_BYTES, UploadError, receive_file, save_file, validate_attachments,
)


def test_colliding_uploads_report_actual_names_and_preserve_contents(tmp_path):
    with ThreadPoolExecutor(max_workers=2) as pool:
        records = list(pool.map(lambda data: save_file(tmp_path, 'report.pdf', data),
                                [b'first', b'second']))
    assert len({record['path'] for record in records}) == 2
    assert len({record['name'] for record in records}) == 2
    for record, content in zip(records, [b'first', b'second']):
        assert record['name'] == Path(record['path']).name
        assert (tmp_path / record['path']).read_bytes() == content


def test_collision_preserves_extension_of_unshortened_name(tmp_path):
    name = 'a.' + 'b' * 20
    original = save_file(tmp_path, name, b'original')
    collision = save_file(tmp_path, name, b'collision')
    assert Path(collision['path']).suffix == Path(original['path']).suffix


def test_long_names_still_use_bounded_suffix_on_collision(tmp_path):
    name = 'a' * 150 + '.' + 'b' * 20
    records = [save_file(tmp_path, name, value) for value in (b'one', b'two')]
    for record in records:
        assert len(Path(record['path']).name) <= 125
        assert len(Path(record['path']).suffix) == 16


@pytest.mark.parametrize('name', [
    '界' * 82 + '.txt',  # Initially fits; the collision marker would exceed NAME_MAX.
    '界' * 83 + 'aa.txt',  # Exactly 255 UTF-8 bytes before the collision marker.
    '界' * 100 + '.txt',  # Initial name also needs byte-aware truncation.
    'a.' + '界' * 100,  # The extension alone can exceed the byte allowance.
    '界' * 70 + '.' + '語' * 20,
])
def test_unicode_names_fit_initial_and_collision_paths(tmp_path, name):
    original = save_file(tmp_path, name, b'original')
    collision = save_file(tmp_path, name, b'collision')
    assert original['name'] != collision['name']
    for record, content in [(original, b'original'), (collision, b'collision')]:
        assert record['name'] == Path(record['path']).name
        assert len(record['name'].encode('utf-8')) <= 255
        assert record['name'].startswith(name[0])
        assert (tmp_path / record['path']).read_bytes() == content
        assert (tmp_path / record['path']).stat().st_mode & 0o777 == 0o600
        if len(Path(name).suffix.encode('utf-8')) < 100:
            assert Path(record['name']).suffix == Path(name).suffix


def registered_files(tmp_path, count):
    records = [dict(save_file(tmp_path, f'{i}.txt', b'fixture'), workspace=str(tmp_path))
               for i in range(count)]
    return {record['id']: record for record in records}


def test_attachment_limit_counts_unique_identifiers_in_first_seen_order(tmp_path):
    registered = registered_files(tmp_path, 8)
    identifiers = list(registered)
    selected = validate_attachments(tmp_path, identifiers + identifiers[::-1], registered)
    assert [record['id'] for record in selected] == identifiers


def test_nine_distinct_attachments_still_refused(tmp_path):
    registered = registered_files(tmp_path, 9)
    with pytest.raises(UploadError, match='at most 8'):
        validate_attachments(tmp_path, list(registered), registered)


@pytest.mark.parametrize('bad', [1, None, {}, []])
@pytest.mark.parametrize('copies', [1, 9])
def test_invalid_identifier_reported_before_lookup_or_count(tmp_path, bad, copies):
    with pytest.raises(UploadError, match='Invalid attachment identifier'):
        validate_attachments(tmp_path, ['unknown'] * copies + [bad], {})


@pytest.mark.parametrize('identifiers', ['identifier', {}, None])
def test_attachment_collection_must_be_a_list(tmp_path, identifiers):
    with pytest.raises(UploadError):
        validate_attachments(tmp_path, identifiers, {})


def test_deduplication_does_not_bypass_workspace_binding(tmp_path):
    registered = registered_files(tmp_path, 1)
    with pytest.raises(UploadError, match='no longer available'):
        validate_attachments(tmp_path / 'other', list(registered) * 9, registered)


def upload_request(data, multipart):
    headers = []
    if multipart:
        headers = [(b'content-type', b'multipart/form-data; boundary=fixture')]
        data = (b'--fixture\r\nContent-Disposition: form-data; name="file"; filename="file.txt"'
                b'\r\n\r\n' + data + b'\r\n--fixture--\r\n')
    async def receive():
        return {'type': 'http.request', 'body': data, 'more_body': False}
    return Request({'type': 'http', 'headers': headers, 'query_string': b'name=file.txt'}, receive)


@pytest.mark.parametrize('multipart', [False, True])
async def test_exact_25_mib_boundary_accepted_and_extra_byte_refused(multipart):
    assert MAX_FILE_BYTES == 26_214_400
    name, data = await receive_file(upload_request(b'x' * MAX_FILE_BYTES, multipart))
    assert name == 'file.txt' and len(data) == MAX_FILE_BYTES
    with pytest.raises(UploadError, match='25 MiB') as error:
        await receive_file(upload_request(b'x' * (MAX_FILE_BYTES + 1), multipart))
    assert error.value.status == 413


async def test_collision_names_and_duplicate_selection_reach_chat(tmp_path):
    import httpx
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer

    prompts = []
    server = StudioServer(EventBus(), on_prompt=prompts.append,
                          session={'workspace': str(tmp_path), 'model': 'fixture'})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                base_url='http://127.0.0.1') as client:
        denied = await client.post('/api/upload?name=report.pdf', content=b'no')
        assert denied.status_code == 401
        assert not (tmp_path / 'uploads').exists()
        client.headers['X-Dream-Token'] = server.token
        files = []
        for content in (b'one', b'two'):
            response = await client.post('/api/upload?name=report.pdf', content=content)
            assert response.status_code == 200
            files.append(response.json())
        assert files[0]['name'] != files[1]['name']
        ids = [record['id'] for record in files] * 5
        response = await client.post('/api/prompt', json={'prompt': 'Compare', 'attachments': ids})
        assert response.status_code == 200
        assert len(prompts) == 1
        retained = server.bus.conversation.snapshot()['events'][-1]['data']
        for record in files:
            assert record['path'] in prompts[0]
            assert record['name'] in retained
