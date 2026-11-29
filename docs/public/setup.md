# Set up Dream: Linux, Mac, Windows, or hand it to your agent

Dream is built and tested on Linux (Ubuntu). The desktop app is Linux only. On a Mac or on Windows you run Dream
inside Linux and use it from your own browser, where it shows the same interface. The Mac and Windows steps
below are the intended way but have not been tested by the project on those systems yet; the Linux steps have.

## Pick your way

| You have | Do this | You get |
|---|---|---|
| Linux, and you sit at its desktop | [Linux with a desktop](#linux-with-a-desktop) | The desktop app |
| Linux without a desktop, or a server | [Linux in a browser](#linux-in-a-browser-a-server-or-no-desktop) | Dream in your browser |
| Windows | [Windows](#windows) | Dream in your Windows browser |
| A Mac | [Mac](#mac) | Dream in your Mac's browser |
| An AI coding agent that can do it for you | [Hand it to your agent](#hand-it-to-your-agent) | Whichever of the above fits |
| An Intel Arc card and the MachX engine | [Local models](#local-models-the-machx-engine), after one of the Linux ways | Your own models in Dream |

## What every way needs

- `git`, Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/)
  (`curl -LsSf https://astral.sh/uv/install.sh | sh`).
- At least one model provider you are signed in to **on the machine that runs Dream**: for example the Claude,
  Codex, Grok or Gemini command-line tool, or an API key. Dream ships no accounts and no keys.
  [Which providers and how](getting-started.md).

Every `uv run` command below is run from inside the folder you cloned. Dream keeps its own data
(conversations, memories, settings) in `data/`, `memory/` and `var/` inside that folder. Your project lives in
a separate folder you choose, the workspace. Any folder works, an empty one too; Dream puts a small
instructions file in it (`DREAM.md`, with `AGENTS.md` and `CLAUDE.md` pointing to it).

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
Open the whole address in a browser on that machine.

**From another computer.** The machine running Dream has to accept SSH connections (an SSH server; on Ubuntu,
`sudo apt install openssh-server`). On your own computer, run this and leave it running, then open the same
address there:

```bash
ssh -N -L 8765:127.0.0.1:8765 you@the-machine-running-dream
```

**Keeping it running, stopping it, starting it again.** From inside the cloned folder:

```bash
touch dream.log && chmod 600 dream.log     # the log will hold the address and its key: yours only
nohup env DREAM_GUI_PORT=8765 uv run --locked dream --serve --workspace ~/dream-workspace >> dream.log 2>&1 < /dev/null &
echo $! > dream.pid
grep '^http://127.0.0.1' dream.log | tail -1     # the address, a few seconds after the start
kill "$(cat dream.pid)"                          # stop Dream; the nohup line starts it again
```

Good to know:

- The key after `#token=` is what lets a browser in. Keep the address to yourself. Each start of Dream has a
  new key, so after a restart use the newly printed address.
- If port 8765 is taken, Dream says so and stops. Use another number in both commands, or leave
  `DREAM_GUI_PORT` out and Dream picks a free port.
- With no `--provider`, Dream starts on Claude and runs the `claude` program on that machine. Name another
  with `--provider codex`, `grok`, `gemini`, … or change it in the page.
- A new install prints one line like `not loaded · custom tool: … preview_tui … review and explicitly trust`.
  That is an optional developer tool; Dream imports a custom tool only after you have reviewed its source, and
  works without it.
- `--serve` is the way without a terminal. Plain `dream` and `dream --gui` are for a terminal and close when
  their input ends. [More on this way](getting-started.md#in-a-browser-without-the-desktop-app).

## Local models (the MachX engine)

Local models need Linux and an Intel Arc card. Install the engine once
([steps in the README](../../README.md#local-models-with-the-machx-engine)). Dream looks for it at
`~/machx-inference-engine` (or where `DREAM_MACHX_DIR` points) and for model files (`.gguf`) in `~/models`
(or `DREAM_MODELS_DIR`) and in the engine's own `models/` folder. Model files are not included. Dream starts
and stops the engine itself.

- **In the desktop app:** press **Load model** on the Home screen, or **Choose an agent**.
- **In a browser:** press **Load model** on the Home screen. It lists the local models Dream found; choose one
  and press **Load**. Dream checks the cards first (it refuses when they are busy, hot or in use by another
  program, and says why), loads the model with its saved or recommended settings, and shows what the engine
  says while it loads. **Use it in Chat** then opens the model choice with the local model selected; press
  **Use as main** there. **Unload model** (pressed twice) frees the cards. This works with `--serve`, with no
  terminal. If the engine is not where Dream looks, the panel says so and names `DREAM_MACHX_DIR`.
- In a terminal instead: `uv run --locked dream local --gui` asks which model, how much context and which
  cards, loads it, and prints the address to open.
- In a browser the Home screen's other two buttons work too: **Change model** opens the model choice, and
  **Open workspace** opens Projects, where a project can use a folder Dream makes or an existing one you name.
- Look at the cards first (memory in use, other jobs) before loading a large model.

## Windows

1. Install Ubuntu under WSL: open PowerShell as administrator, run `wsl --install -d Ubuntu`, restart if asked,
   and open "Ubuntu" from the Start menu.
2. In the Ubuntu window, follow [Linux in a browser](#linux-in-a-browser-a-server-or-no-desktop).
3. Open the printed address in your Windows browser. WSL normally shares `localhost` with Windows, so no SSH
   tunnel is needed.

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
Set up Dream for me from https://github.com/Red-Weasel/Dream-Agent-Harness

1. Clone it into my home folder. Before anything else, read README.md, docs/public/setup.md and
   docs/public/getting-started.md in the clone, and follow them. Run every "uv run" command from inside the
   clone.
2. Tell me what this machine is: the operating system, and whether git, Python 3.12 or newer and uv are
   installed. On Windows, work inside WSL Ubuntu. On a Mac, tell me Dream needs a Linux machine or a Linux
   virtual machine, and stop unless I have one for you to use.
3. Ask me one question: do I sit at this machine's own screen, or will I use Dream from another computer?
   You cannot tell that from the machine.
4. Install by running this command inside the clone:
       uv sync --locked --extra dev
   Ask me before anything that needs sudo, and show me the exact command first.
5. If I sit at this machine's Linux desktop: run
       uv run --locked dream desktop --check
   If it reports ready, tell me to start "uv run --locked dream desktop" myself, and offer
   "python3 scripts/install-desktop.py". If it does not, show me the install command the guide gives.
6. Otherwise start Dream for a browser, exactly as the guide's "Keeping it running" block does: ask me which
   folder is my project (or make ~/dream-workspace), make dream.log readable by me only, start
   "uv run --locked dream --serve --workspace THAT-FOLDER" with DREAM_GUI_PORT=8765 in the background with its
   output in dream.log, and save its process id in dream.pid. Use --serve; plain "dream" and "dream --gui"
   need a terminal. If Dream answers that the port is in use, try 8766, then 8767. Check that the process is
   still running 30 seconds after it printed its address.
7. If I will use another computer, check that this machine accepts SSH connections. If it does not, tell me:
   installing an SSH server needs sudo.
8. Tell me which of the programs claude, codex, grok and gemini are installed. Where one has a status command
   of its own, say whether it reports being signed in; otherwise say you could not tell. Do not sign in to
   anything for me, do not open credential files, and never copy a key or token of mine anywhere.
9. Do not send any message to a model through Dream yourself.
10. Finish with exactly what I do next: the whole address to open, including everything after the # (it holds
    a private key: give it to me only); the ssh command to run on my computer first, if I use another one; how
    to stop Dream (the kill line with dream.pid) and how to start it again (the same start command, from
    inside the clone; each start prints a new address).
```

Back to the [README](../../README.md) or [installation and providers](getting-started.md).
