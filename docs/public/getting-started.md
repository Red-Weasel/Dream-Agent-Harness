# Installation and providers

For short steps by system (Linux, Windows, Mac) and a request to hand to an AI agent, see
[Set up Dream](setup.md).

Install Python 3.12+ and uv, clone the repository, then run:

```bash
uv sync --locked --extra dev
uv run --locked dream
```

That is the terminal version, and it needs a terminal you type in. With no desktop and no terminal (a server,
a start by an agent or a service), use [`dream --serve`](#in-a-browser-without-the-desktop-app) instead.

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

1. Dream starts with no terminal needed and prints its address once, on a line of its own:
   `http://127.0.0.1:PORT/#token=LONG-KEY`. Nothing is read from the shell after that. (The start also prints
   a banner made for a terminal; the address line is the one to take.)
2. Open the whole address in a browser. Keep it to yourself: whoever has the key can use this Dream, and
   Dream can run commands on that machine. You get Dream's whole interface: Chat, Agents, Projects, Settings and
   the rest. The key after `#token=` leaves the address bar once the page has it; the tab keeps it for reloads.
3. Dream runs until it is stopped with Ctrl-C or `kill`. Closing the browser tab does not stop it.

Options that matter here:

- `--workspace FOLDER` is your project. Any folder works, an empty one too. Dream puts a small instructions
  file there (`DREAM.md`, with `AGENTS.md` and `CLAUDE.md` pointing to it). Dream's own data (conversations,
  memories, settings) stays in `data/`, `memory/` and `var/` inside the folder you cloned.
- `--provider NAME` and `--model NAME` choose the engine at the start (see the table above); the page can
  change them later. With no `--provider`, Dream starts on Claude and runs the `claude` program on that
  machine. Sign in to a provider with its own tool on the machine that runs Dream.
- `DREAM_GUI_PORT=8765` pins the port (otherwise a free one is picked each time). If that port is taken,
  Dream says so and stops with an error: pick another number.
- `--no-consolidate` skips the optional memory summary when Dream stops. Without a terminal it is skipped
  anyway, because nobody can answer the question.
- `--mode ask|accept-edits|auto|plan` sets how much Dream asks before it acts. Questions it would ask in a
  terminal are asked in the page; with no page open, nobody can answer and the answer is no.

Run these commands from inside the folder you cloned. At start Dream also runs a few helper programs of its
own (the provider's program, such as `claude`; a reader of system and GPU figures; a helper for Blender where
Blender is installed). They stop when Dream stops.

**From another computer.** Dream listens on its own machine only (`127.0.0.1`); that cannot be changed,
because the session behind the page can run commands. Forward the port over SSH instead. The machine running
Dream has to accept SSH connections for this (an SSH server; on Ubuntu, `sudo apt install openssh-server`):

```bash
DREAM_GUI_PORT=8765 uv run --locked dream --serve --workspace /path/to/your/project   # on the machine running Dream
ssh -N -L 8765:127.0.0.1:8765 you@that-machine                                          # on your computer
```

Then open the printed address on your computer, key and all. The `ssh` command has to stay running for as
long as you use the page. Each start of Dream has a new key: after a restart, use the newly printed address.

**Keeping it running, stopping it, starting it again.** Start it under whatever keeps a program alive on
that machine: `tmux`, `nohup`, or a service. Wherever Dream's output goes (a log file, a service's journal)
holds the address and its key, so keep that readable by you only. For example, from inside the cloned folder:

```bash
touch dream.log && chmod 600 dream.log     # the log will hold the address and its key: yours only
nohup env DREAM_GUI_PORT=8765 uv run --locked dream --serve --workspace /path/to/your/project >> dream.log 2>&1 < /dev/null &
echo $! > dream.pid
grep '^http://127.0.0.1' dream.log | tail -1     # the address, a few seconds after the start
kill "$(cat dream.pid)"                          # stop Dream and its helpers; the nohup line starts it again
```

**A line about a tool that was not loaded.** A new install prints
`not loaded · custom tool: … preview_tui … review and explicitly trust the current source SHA-256`. That is an
optional developer tool. Dream imports a custom tool only after you have reviewed its source, and works
without it.

**If the page says it was opened without its key,** the address was opened without the part after `#`, or
Dream has been started again since (each start has a new key). Open the address the running Dream printed.

**For an agent doing this setup.** Use `--serve`: plain `dream` and `dream --gui` expect a terminal and close
as soon as their input ends (`dream --gui` says so as it closes). Check that the process is still running after it prints its address.
Give the person the whole address including the key, and nobody else. Do not open the desktop app unless
the person sits at that machine's Linux desktop: `uv run --locked dream desktop --check` only says whether the
window's libraries are installed, not whether anybody can see a window there.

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
