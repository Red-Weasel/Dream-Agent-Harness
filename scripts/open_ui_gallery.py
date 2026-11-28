#!/usr/bin/env python3
"""Open Dream's saved screenshot gallery, restarting its loopback server if needed."""
from __future__ import annotations

import argparse
import errno
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen
import webbrowser


GALLERY = Path(__file__).resolve().parents[1] / 'artifacts/dream-ui-review-20261018'
ADDRESS = ('127.0.0.1', 8766)
URL = 'http://127.0.0.1:8766/'


class GalleryHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--no-open', action='store_true', help='Serve without opening a browser.')
    args = parser.parse_args()
    index = GALLERY / 'index.html'
    if not index.is_file():
        parser.exit(1, f'Screenshot gallery is missing: {index}\n')
    try:
        server = ThreadingHTTPServer(ADDRESS, partial(GalleryHandler, directory=str(GALLERY)))
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            parser.exit(1, f'Cannot start gallery: {error}\n')
        # Reuse only this gallery. Never replace or stop an unrelated listener.
        try:
            with urlopen(URL + 'index.html', timeout=2) as response:
                matches = response.read() == index.read_bytes()
        except OSError:
            matches = False
        if not matches:
            parser.exit(1, f'Port {ADDRESS[1]} is being used by another application.\n')
        server = None
    print(f'Dream screenshots: {URL}', flush=True)
    if not args.no_open:
        webbrowser.open(URL)
    if server is not None:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
