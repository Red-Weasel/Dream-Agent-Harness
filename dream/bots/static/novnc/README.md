# Trusted noVNC viewer modules

These files are an unmodified subset of the official noVNC **v1.7.0** source:

- Repository: https://github.com/novnc/noVNC
- Commit: `63107bd06d9e1f6136ff21aeda8cd62cbf0d433e`
- Archive: https://codeload.github.com/novnc/noVNC/tar.gz/63107bd06d9e1f6136ff21aeda8cd62cbf0d433e
- Archive SHA-256: `06dac239be3973ed79a00e357a68aab996e6ed2fd496ee2cc6e6a34020344ac9`

Dream serves these host-owned files from a fixed static directory. A bot's
container supplies only the RFB screen stream; its HTTP server must never supply
JavaScript or HTML executed in the owner's application origin.

The browser entry point is `core/rfb.js`. All `core/` and `vendor/` source modules
are included, including the ES-module pako implementation. No demo HTML, app UI,
font, test fixture or image assets are included. There are no symlinks and no
runtime CDN dependencies. `manifest.json` records each upstream file's relative
path, byte length and SHA-256. Every copied file matched the extracted source
before and after copying.

## Licenses

See upstream `LICENSE.txt` and `AUTHORS` for attribution and scope. The full MPL
2.0 and BSD license texts are under `docs/`. Pako's complete license is retained
at `vendor/pako/LICENSE`; its component copyright/license notices remain in the
unmodified source files. The upstream pako adaptation is described in
`vendor/pako/README.md`. Dream's repository license does not replace these terms.

## Reproduce extraction

Download the exact archive above into a temporary directory and verify its
SHA-256 before opening it. From its `noVNC-<commit>/` root, copy only:

```text
core/
vendor/
LICENSE.txt
AUTHORS
docs/LICENSE.MPL-2.0
docs/LICENSE.BSD-2-Clause
docs/LICENSE.BSD-3-Clause
```

Reject links or archive paths that escape the extraction directory. Preserve all
source bytes and notices. Verify the result against `manifest.json`, then run the
host viewer's browser and native-webview acceptance checks before updating the
pinned version. Do not refresh these modules from a running bot container.

From the repository root, verify all vendored source hashes:

```bash
python3 - <<'PY'
import hashlib, json
from pathlib import Path
root = Path('dream/bots/static/novnc')
manifest = json.loads((root / 'manifest.json').read_text())
for name, record in manifest['files'].items():
    path = root / name
    assert not path.is_symlink()
    data = path.read_bytes()
    assert len(data) == record['bytes']
    assert hashlib.sha256(data).hexdigest() == record['sha256'], name
print('All vendored source hashes match')
PY
```
