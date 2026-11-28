# Native interfaces and supported profiles

Dream qualifies exact installed versions before launch. Discovery returns the
runtime tool names and argument schemas. These links document the reviewed
upstream interfaces; they do not establish successful execution on this machine.

| App/version | Source | Headless MCP arguments |
| --- | --- | --- |
| PhotoCraft 0.14.0 | [CLI source](https://github.com/storytold/photocraft/blob/v0.14.0/apps/photocraft-cli/src/lib.rs) | `mcp` + read/write roots |
| VectorCraft 0.16.0 | [MCP](https://github.com/storytold/vectorcraft/blob/v0.16.0/docs/mcp.md) | `mcp --headless` + read/write roots |
| FilmCraft 0.12.0 | [Agents](https://github.com/storytold/filmcraft/blob/v0.12.0/docs/agents.md) | `mcp` |
| LightCraft 0.13.0 | [MCP](https://github.com/storytold/lightcraft/blob/v0.13.0/docs/mcp.md) | `mcp` |
| PDFCraft 0.13.0 | [README](https://github.com/storytold/pdfcraft/blob/v0.13.0/README.md) | `mcp --root WORKSPACE --compact` |
| EffectCraft 0.16.0 | [Agents](https://github.com/storytold/effectcraft/blob/v0.16.0/docs/agents.md) | `mcp` + read/write roots |
| DesignCraft 0.12.0 | [MCP](https://github.com/storytold/designcraft/blob/v0.12.0/docs/mcp.md) | `mcp` + read/write roots |
| WordCraft 0.10.0 | [MCP](https://github.com/storytold/wordcraft/blob/v0.10.0/docs/mcp.md) | `mcp` + read/write roots |
| SoundCraft 0.12.1 | [MCP](https://github.com/storytold/soundcraft/blob/v0.12.1/docs/mcp.md) | `mcp` + read/write roots |
| DeckCraft 0.10.0 | [MCP](https://github.com/storytold/deckcraft/blob/v0.10.0/docs/mcp.md) | `mcp` + read/write roots |
| CADCraft 0.12.0 | [README](https://github.com/storytold/cadcraft/blob/v0.12.0/README.md) | `mcp` |
| GridCraft 0.11.1 | [MCP](https://github.com/storytold/gridcraft/blob/v0.11.1/docs/mcp.md) | `mcp` |

Do not invoke these native commands directly through a host shell. Dream's
`craft_tools`/`craft_call` use the contained launcher. Vector's explicit headless
flag prevents a default GUI bridge attempt. LightCraft never receives the owner's
library path. EffectCraft uses CPU defaults, without `--gpu`. SoundCraft does not
connect an audio device. FilmCraft rejects some automation-root flags accepted by
other apps; the common OS boundary is mandatory for every app.

“Read/write roots” means `--automation-read-root WORKSPACE
--automation-write-root WORKSPACE`, supplied by the launcher, not model arguments.
PhotoCraft grants no filesystem authority without these flags. The other entries
use their observed native defaults inside the mandatory OS boundary. Prefer
workspace-relative paths when using native tools.

## Standard MCP clients

An operator may explicitly configure an individual stdio server using an
installed Dream Python environment:

```json
{
  "mcpServers": {
    "vectorcraft": {
      "command": "/path/to/dream-venv/bin/python",
      "args": ["-I", "-m", "dream.craft_mcp", "--app", "vectorcraft", "--workspace", "/selected/project"]
    }
  }
}
```

This is an illustrative configuration template, not an installed global setting.
The selected Python must import the installed Dream package in isolated mode.
The client owns protocol limits, cancellation and process lifecycle. Dream's own
client additionally bounds catalog, schemas, request/response sizes and calls.
The launcher refuses missing containment or unqualified installed versions and
does not attach to a running desktop app. The native session is stateful until
its client disconnects; save a copy before disconnecting.

The standalone launcher checks for hard links/special files at startup, then
passes native MCP through. Per-call tree revalidation is provided by Dream's
`craft_call` wrapper, not this standalone configuration. Keep a standalone
session's dedicated workspace fixed; do not insert files or aliases concurrently
from host programs. Both interfaces have the documented host-writer race limit.

Use the app's returned tool/command schemas for all editing examples. This skill
intentionally does not hard-code unexecuted native operation examples.
