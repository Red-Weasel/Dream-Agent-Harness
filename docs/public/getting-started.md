# Installation and providers

Install Python 3.12+ and uv, clone the repository, then run:

```bash
uv sync --locked --extra dev
uv run --locked dream
```

The picker lets you choose an available provider and workspace. Authenticate the
selected provider with its own supported CLI/login or API-key mechanism. Dream does
not bundle accounts, credentials, subscriptions, inference servers, or model weights.

| Provider | CLI selection | Prerequisite |
|---|---|---|
| Claude Agent SDK | `--provider anthropic` | Supported Claude authentication and SDK setup |
| Codex | `--provider codex` | Installed, authenticated Codex CLI |
| Grok | `--provider grok` | Installed, authenticated Grok CLI |
| Gemini | `--provider gemini` | Installed, authenticated Gemini CLI and eligible account |
| OpenAI-compatible API | `--provider openai` | Endpoint/model configuration and credentials as needed |
| xAI HTTP | `--provider xai` | `XAI_API_KEY` and selected model access |
| MachX | `dream local` or graphical selection | Separately installed engine and compatible model files |

Use `dream --help` and the graphical provider controls for available options.
Feature support belongs to the actual adapter/model combination.

## In a browser, without the desktop app

Use this on a machine with no desktop (a server, a container, a computer you reach over SSH), from a Mac or
Windows computer, or when a program rather than a person starts Dream.

```bash
uv sync --locked --extra dev
uv run --locked dream --serve --workspace /path/to/your/project
```

What happens:

1. Dream starts with no terminal needed and prints its address on a line of its own:
   `http://127.0.0.1:PORT/#token=LONG-KEY`. Nothing is read from the shell after that.
2. Open the whole address in a browser. You get Dream's whole interface: Chat, Agents, Projects, Settings and
   the rest. The key after `#token=` leaves the address bar once the page has it; the tab keeps it for reloads.
3. Dream runs until it is stopped with Ctrl-C or `kill`. Closing the browser tab does not stop it.

Options that matter here:

- `--provider NAME` and `--model NAME` choose the engine at the start (see the table above); the page can
  change them later. Sign in to a provider with its own tool on the machine that runs Dream.
- `DREAM_GUI_PORT=8765` pins the port (otherwise a free one is picked each time).
- `--mode ask|accept-edits|auto|plan` sets how much Dream asks before it acts. Questions it would ask in a
  terminal are asked in the page; with no page open, nobody can answer and the answer is no.

**From another computer.** Dream listens on its own machine only (`127.0.0.1`); that cannot be changed,
because the session behind the page can run commands. Forward the port over SSH instead:

```bash
DREAM_GUI_PORT=8765 uv run --locked dream --serve --workspace /path/to/your/project   # on the machine running Dream
ssh -N -L 8765:127.0.0.1:8765 you@that-machine                                          # on your computer
```

Then open the printed address on your computer, key and all.

**Keeping it running.** Start it under whatever keeps a program alive on that machine: `tmux`, `nohup`, or a
service. For example:

```bash
nohup env DREAM_GUI_PORT=8765 uv run --locked dream --serve --workspace /path/to/your/project > dream.log 2>&1 &
grep -m1 '^http://127.0.0.1' dream.log      # the address, once Dream has started
```

**If the page says it was opened without its key,** the address was opened without the part after `#`, or
Dream has been started again since (each start has a new key). Open the address the running Dream printed.

**For an agent doing this setup.** Use `--serve`: plain `dream` and `dream --gui` expect a terminal and close
as soon as their input ends, and say so. Check that the process is still running after it prints its address.
Give the person the whole address including the key, and nobody else. Do not try to open the desktop app on a
machine without a Linux desktop session; `uv run --locked dream desktop --check` says whether it can run.

## Linux desktop

The native shell requires GTK 3, VTE 2.91, and WebKitGTK 4.1. On Ubuntu/Debian:

```bash
sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-vte-2.91 gir1.2-webkit2-4.1
uv run --locked dream desktop --check
uv run --locked dream desktop
```

The native process uses a system Python with GI bindings while the harness keeps
its Python environment. Run from a graphical session. Optional applications-menu
installation: `python3 scripts/install-desktop.py`.

Desktop web content (Studio and the Browser tab) runs in WebKit's bubblewrap
sandbox. Dream opens no web view while `WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS`
is set; unset it and start Dream again.

## Optional tools

The hidden Studio inspection browser uses Playwright Chromium:

```bash
uv run --locked playwright install chromium
```

The model's `browse` tool uses Camoufox; install its browser assets through its
supported setup. On Linux, Camoufox runs inside a bubblewrap sandbox with its own
network namespace, so the `bubblewrap` package (`/usr/bin/bwrap`) is required
there: without it, `browse` reports an error and fetches nothing. There is no
unsandboxed fallback, and the sandboxed browser is headless only
(`DREAM_BROWSER_HEADLESS=0` is refused on Linux). Other platforms use Dream's
proxy boundary alone. Search can use a separately configured SearXNG instance. Set
`DREAM_SEARXNG_DIR` for its checkout and `DREAM_SEARXNG_HOST` / `DREAM_SEARXNG_PORT`
for the endpoint; `DREAM_SEARXNG_AUTOSTART=0` disables automatic startup.

MachX paths are configurable with `DREAM_MACHX_DIR`, `DREAM_MODELS_DIR`, and
`DREAM_MODELS_DIRS`. Dream looks for the engine at `~/machx-inference-engine` (a clone of
[machx-inference-engine](https://github.com/Red-Weasel/machx-inference-engine)); otherwise point
`DREAM_MACHX_DIR` to the engine checkout containing `build/src/ie` and `scripts/env.sh`. Configure these for your installation; do not
expect another user's paths or model files to exist. Inspect available GPU/host
memory before starting substantial workloads.

Blender and FFmpeg are separate dependencies for relevant media workflows. Probe
actual render engines and device support before a costly render. A software-rendered
preview is a fallback, not evidence that hardware rendering is unavailable.

Return to the [README](../../README.md) or [runtime guide](runtime.md).
