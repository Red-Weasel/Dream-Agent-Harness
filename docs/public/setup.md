# Set up Dream: Linux, Mac, Windows, or hand it to your agent

Dream is built and tested on Linux (Ubuntu). The desktop app is Linux only. On a Mac or on Windows you run Dream
inside Linux and use it from your own browser, where it shows the same interface. The Mac and Windows steps
below are the intended way but have not been tested by the project on those systems yet; the Linux steps have.

## Pick your way

| You have | Do this | You get |
|---|---|---|
| Linux with a desktop | [Linux with a desktop](#linux-with-a-desktop) | The desktop app |
| Linux without a desktop, or a server | [Linux in a browser](#linux-in-a-browser-a-server-or-no-desktop) | Dream in your browser |
| Windows | [Windows](#windows) | Dream in your Windows browser |
| A Mac | [Mac](#mac) | Dream in your Mac's browser |
| An AI coding agent that can do it for you | [Hand it to your agent](#hand-it-to-your-agent) | Whichever of the above fits |

## What every way needs

- `git`, Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/)
  (`curl -LsSf https://astral.sh/uv/install.sh | sh`).
- At least one model provider you are signed in to **on the machine that runs Dream**: for example the Claude,
  Codex, Grok or Gemini command-line tool, or an API key. Dream ships no accounts and no keys.
  [Which providers and how](getting-started.md).

Dream keeps its own data (conversations, memories, settings) in `data/`, `memory/` and `var/` inside the folder
you cloned. Your project lives in a separate folder you choose, the workspace. Any folder works, an empty one
too; Dream puts a small instructions file (`DREAM.md`, with `AGENTS.md` and `CLAUDE.md` pointing to it) in it.

## Linux with a desktop

```bash
sudo apt install git python3-gi gir1.2-gtk-3.0 gir1.2-vte-2.91 gir1.2-webkit2-4.1
git clone https://github.com/Red-Weasel/Dream-Agent-Harness.git
cd Dream-Agent-Harness
uv sync --locked --extra dev
uv run --locked dream desktop --check     # says whether the window's libraries are installed
uv run --locked dream desktop             # opens Dream; its first screens walk you through the setup
python3 scripts/install-desktop.py        # optional: puts Dream in your applications menu
```

## Linux in a browser (a server, or no desktop)

```bash
git clone https://github.com/Red-Weasel/Dream-Agent-Harness.git
cd Dream-Agent-Harness
uv sync --locked --extra dev
mkdir -p ~/dream-workspace
DREAM_GUI_PORT=8765 uv run --locked dream --serve --workspace ~/dream-workspace
```

Dream prints one address on a line of its own, `http://127.0.0.1:8765/#token=LONG-KEY`, and keeps running.
Open the whole address in a browser on that machine. From another computer, keep this running in a terminal
there first, then open the same address:

```bash
ssh -N -L 8765:127.0.0.1:8765 you@the-machine-running-dream
```

Good to know:

- The key after `#token=` is what lets a browser in. Keep the address to yourself. Each start of Dream has a
  new key, so after a restart use the newly printed address.
- If port 8765 is taken Dream says so and stops; choose another number in both commands, or leave
  `DREAM_GUI_PORT` out and Dream picks a free port.
- With no `--provider`, Dream starts on Claude (it starts the `claude` program on that machine). Name another
  with `--provider codex`, `grok`, `gemini`, … or change it in the page.
- To keep it running after you log out, start it under `tmux`, `nohup` or a service.
  [More on this way](getting-started.md#in-a-browser-without-the-desktop-app).

## Windows

1. Install Ubuntu under WSL: open PowerShell as administrator, run `wsl --install -d Ubuntu`, restart if asked,
   and open "Ubuntu" from the Start menu.
2. In the Ubuntu window, follow [Linux in a browser](#linux-in-a-browser-a-server-or-no-desktop).
3. Open the printed address in your Windows browser. WSL normally shares `localhost` with Windows, so no tunnel
   is needed.

Keep your project folder inside Ubuntu (under `~`), not under `/mnt/c`. Local models through MachX need an
Intel Arc card and Linux drivers; on Windows, use your cloud providers.

## Mac

Dream is not supported on macOS itself yet. Use a Linux machine and your Mac's browser:

- **A Linux machine somewhere else** (a home server, a workstation, a cloud machine): follow
  [Linux in a browser](#linux-in-a-browser-a-server-or-no-desktop) on it, run the `ssh -N -L …` line in the
  Mac's Terminal, and open the printed address in Safari or Chrome.
- **Ubuntu in a virtual machine on the Mac** (UTM, Parallels, VMware Fusion, Multipass): inside it, follow
  either Linux section. With a desktop in the virtual machine you can use the desktop app in its window; without
  one, serve Dream and tunnel to the virtual machine the same way.

Local models through MachX need an Intel Arc card; on a Mac, use your cloud providers.

## Hand it to your agent

If you use an AI coding agent (Claude Code, Codex, Gemini CLI or another), start it on the machine that will
run Dream and paste this:

```text
Set up Dream for me from https://github.com/Red-Weasel/Dream-Agent-Harness.

1. Clone it into my home folder. Read README.md, docs/public/setup.md and docs/public/getting-started.md in
   the clone before doing anything else, and follow them. Do not guess at commands they do not give.
2. Check this machine and tell me what you found: the operating system, whether it is Linux, whether a desktop
   session is running that I sit at, and whether git, Python 3.12+ and uv are installed. On Windows, work
   inside WSL Ubuntu. On a Mac, tell me Dream needs a Linux machine or virtual machine and stop unless I have
   one for you to use.
3. Install with: uv sync --locked --extra dev . Ask me before anything that needs sudo, and show me the exact
   command first.
4. If I sit at this machine's Linux desktop: run "uv run --locked dream desktop --check". If it reports ready,
   tell me to start "uv run --locked dream desktop" myself, and offer "python3 scripts/install-desktop.py".
   Otherwise start Dream for a browser: ask me which folder is my project (or make ~/dream-workspace), pick a
   free port, and run "uv run --locked dream --serve --workspace THAT-FOLDER" with DREAM_GUI_PORT set to that
   port, in the background, with its output in a log file. Use --serve, not plain "dream" or "dream --gui":
   those need a terminal. Check that the process is still running 30 seconds after it prints its address.
5. Tell me which model providers are installed and signed in on this machine (claude, codex, grok, gemini).
   Do not sign in to anything for me, and never put a key or token of mine in a file, a command or a message.
6. Do not send any message to a model through Dream yourself.
7. Finish with exactly what I do next: the whole address to open, including everything after the # (it holds
   a private key: give it to me only), the ssh tunnel command if I will use another computer, and how to stop
   and start Dream again.
```

Back to the [README](../../README.md) or [installation and providers](getting-started.md).
