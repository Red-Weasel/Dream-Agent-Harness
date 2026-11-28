"""A real loopback sink proves lazy reference resolution cannot fetch resources."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from dream.core.tool_validation import validate_external


@pytest.mark.asyncio
async def test_lazy_reference_target_outside_keyword_walk_cannot_fetch():
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{}')
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    try:
        # Unknown keys may contain schema targets selected by local $ref.
        # Preflight follows that target across its switch to Draft7; both
        # preflight and instance evaluation use non-retrieving registries.
        schema = {'$ref': '#/selected', 'selected': {
            '$schema': 'http://json-schema.org/draft-07/schema#',
            '$ref': f'http://127.0.0.1:{server.server_port}/private-reference',
        }}
        error = await validate_external(schema, {})
        assert error and 'reference' in error
        assert 'private-reference' not in error and not requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(1)
    assert not thread.is_alive()
