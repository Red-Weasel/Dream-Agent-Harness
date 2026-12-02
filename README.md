# Dream

**Your models. Your workspace. One place to build.**

[![Watch the Dream tour: The Next Gen of AI Harnesses (9 minutes, on YouTube)](docs/public/images/dream-tour-video.jpg)](https://youtu.be/8xtkqM8GTDQ)

**▶ [Watch the 9-minute tour on YouTube](https://youtu.be/8xtkqM8GTDQ)** · [dreamlabsresearch.com](https://dreamlabsresearch.com)

> ☕ **Dream is free. Please support it.** Extremely grateful for any support. If Dream is useful
> to you, donations are welcome, one-time or monthly. All donations support the project.
>
> [![Buy me a coffee on Ko-fi](https://img.shields.io/badge/Buy%20me%20a%20coffee-Ko--fi-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/redweasel) &nbsp; **[ko-fi.com/redweasel](https://ko-fi.com/redweasel)**

Dream is a desktop workspace for working with AI models: the ones you already pay for and the ones running on
your own machine. Claude, Codex, Grok, Gemini and local models sit side by side in one window, with a chat that
shows its work, teams of agents that check each other, persistent bots with their own computers, a board of
terminals, and a place to test and train models. Nothing is locked to one provider, and a conversation can move
from one model to another without starting over.

![Dream's welcome screen: choose an agent, choose a workspace, open Chat](docs/public/images/dream-welcome.png)

## Why Dream

- **Every model you have, in one place.** Sign in to Claude, Codex and Grok from the sidebar, use Gemini through Google's own Antigravity program, point Dream
  at any OpenAI-compatible endpoint, or load a model on your own GPUs. Switch between them per conversation.
- **Work you can watch.** Every thought and tool call is a line you can open. Send a message while the model is
  working and it is read at its next step, not after the turn ends.
- **Agents that check each other.** Hand a goal to an orchestrator: a planner writes the phases, builders do the
  work, and a separate verifier has to pass each phase before it counts as done.
- **Your conversations belong to you.** Recover a conversation on a different model, or bring one in from Claude
  Code or Codex and carry it on in Dream.
- **Local first when you want it.** With the companion [MachX engine](https://github.com/Red-Weasel/machx-inference-engine),
  Dream loads, serves, evaluates and fine-tunes models on Intel Arc GPUs.

## What's inside

<sub>The pictures of Chat, Lucid Dream, Agents, Factory, Evaluations and Train show a sample project with made-up
content.</sub>

### Chat — a conversation that shows its work

![Chat with a model at work: tool calls as single lines, the answer beneath](docs/public/images/dream-chat.png)

![Sandman at work in a long session: helpers on another model run mid-turn, several conversations stay live in the list on the left, and a report is open on the right](docs/public/images/dream-chat-sandman.png)

The main conversation with the agent you choose, beside a preview of what it builds.

- **Any provider:** Claude through the Agent SDK or your Claude sign-in, the Codex, Grok and Gemini command-line
  tools, any OpenAI-compatible endpoint, or a local model.
- **Talk while it works:** send mid-turn and the model reads it when its current step ends. Where a turn cannot
  take a message, **Queue** and **Steer** take its place.
- **Four ways to work:** **Ask**, **Accept edits**, **Auto** and **Plan**, switched with Shift+Tab.
- **One line per action:** each thinking block and tool call is a line you can expand; a failed tool opens with
  its error showing.
- **Slash commands** for the things you do often: `/compact`, `/resume`, `/build`, `/goal`, `/loop`, `/sandman`,
  `/login` and your skills.
- **Conversations grouped by repository.** Collapse a repository and it still tells you when something inside
  is working or needs you.
- **Never lose a thread:** **Recover** restarts a conversation without resending anything, **Continue with
  another agent…** moves it to a different model, and **Bring in from Claude or Codex…** copies in a conversation
  you held in those tools, leaving the original untouched.

### Lucid Dream — an orchestrator and its workers

![Lucid Dream: the orchestrator's conversation and plan on the left, a worker's live feed and the list of every agent on the right](docs/public/images/dream-lucid.png)

One session seen as a lead agent and the workers it starts.

- The orchestrator's conversation, goal and plan on one side; on the other, the live feed of the worker you
  select and a list of every agent with its model, state and context use.
- **Pause, resume or stop** one worker, or **Pause all**. Message a single worker and it arrives with that
  worker's next request.
- **Max agents** sets how many run at once; the rest wait their turn.
- **Missions** keep a goal, its acceptance criteria, decisions and a task board with dependencies.
- The **Evaluations** and **Train** tabs live here too.

### Agents — build your own, then let them build

![The Agents page: seven ready-made agents and the editor for one of them](docs/public/images/dream-agents.png)

Saved, specialized agents you make once and start by name.

- Each agent has its own **instructions, model, access level, skills and tools** (internet, shell, file editing,
  its own computer, images and media, connected apps). An agent never gets more access than the conversation it
  is started from.
- **Seven ready-made agents** to use or edit: Planner, Verifier, Software engineer, Adversarial reviewer,
  Researcher, Designer and General purpose.
- Start one from the page, from the workspace tools, or by asking for it by name in chat.
- **`/build` — gated builds.** Give the goal once. A planner breaks it into phases with acceptance checks, each
  task goes to a builder, and a fresh verifier that cannot edit files must return a pass before a phase closes.
  A failing phase is fixed and checked again, and after repeated fails another of your models takes the next
  check. The plan strip shows every gate as it happens.

### Bots — a team that remembers

![A group chat of bots on different models introducing themselves](docs/public/images/dream-bots-group.png)

Persistent bots you talk to one-to-one or in groups. Each is its own character on its own model.

- **Any engine per bot:** a local model, Claude, Codex, Grok or GitHub Copilot, each with its own model
  and effort.
- **A real identity:** name, title and picture, plus **instructions** and **memory** kept as Markdown with
  versions and undo.
- **Skills and apps per bot:** choose which skills a bot loads and which connected apps (MCP) it may use.
- **Group chats** with shared instructions, member roles and shared project files, so a researcher, an engineer
  and a reviewer on three different models can work the same brief.
- **Routines:** run a bot's task every day, on weekdays, weekly, monthly or every few hours, with **Run now**.
- **Its own computer:** give a bot a private Docker desktop with a browser, terminal and files. Watch it work or
  take control.
- **Its own permission setting,** desktop notifications when it finishes or needs you, and a usage view.

![A bot with its own sandbox computer: engine, permission, skills, apps, files and routines on the right](docs/public/images/dream-bots-computer.png)

### Factory — a board of terminals

![The Factory board: terminal sessions for different coding tools side by side](docs/public/images/dream-factory.png)

For terminal work: a zoomable board of terminal sessions in one window.

- Run **Claude Code, Codex, Grok Build and Antigravity** as their own command-line programs, or a **Dream
  workflow** terminal on any provider, a local model included.
- **Link terminals** Out → In to hand work from one to the next, and post to one terminal or all of them from
  the **message board**.
- Add steps between them: an agent task, a route by condition, a wait for a person, a delay, a retry limit.
- **Arrange** six panes to a screen, maximize one, or collapse panes to their headers.

### Evaluations — measure before you trust

![The Evaluations tab with a coding quiz in progress](docs/public/images/dream-evaluations.png)

Checked runs with live cases, checks and traces.

- **Harness checks** and **file tasks** graded by the host, not by the model being tested.
- A **Coding quiz** that runs several problems at once on a local model, each a live card, with or without
  Sandman for comparison.
- The **DeepSWE benchmark:** real repository tasks, each in its own container.
- Preview a run before starting it; pause or stop at any point.

### Train — fine-tune a local model

![The Train tab: a fine-tuning run with its loss chart and live feed](docs/public/images/dream-train.png)

Turn a `.jsonl` file into a new local model in three steps: pick the model, choose the data, say how much.

- A live view of step, loss, speed and time left, with a loss chart and **Stop**.
- The original model is never changed; the finished one appears in the model list.
- A run keeps going if you close the window.

### Sandman — a second opinion from your other models

When one model is not enough, the main model can ask the others you are signed in to.

- **Advice** when it is stuck, and a **check** of finished work that answers pass or not yet. The helper reads
  the whole conversation and answers in words; it has no tools of its own.
- Checks prefer a model from a **different maker** than the one that did the work.
- Two switches: **Sandman** turns it on, **Auto Sandman** lets it ask without stopping for your approval.
- Every call is one line in the chat, and usage per account is shown in Settings.

### And the rest of the workspace

- **Artifacts** — pages, reports, images, media and documents the session produced, with a live preview beside
  the chat. PDF and Office files preview as pages.
- **Projects** — saved workspaces with their instructions and documents.
- **Skills** — read, edit and write reusable skills; a new session has every enabled skill.
- **Memories** — durable Markdown memory you can read and edit, with keyword recall, and semantic search you switch on in Settings (it installs itself, about 1.5 GB, and runs on your own computer).
- **Sleepwalk** — written instructions that run on a schedule, read-only, with optional Gmail, Google Calendar
  and Telegram connectors.
- **Understand** — a map of your codebase beside the chat.
- **Terminal and Browser** — a native terminal for the session and a sandboxed browser for local pages.
- **Computer tools** — let an agent open, observe and act in a controlled browser tab or an X11 window.
- **ARTEX page (optional)** — if you run your own copy of ARTEX, a separate self-hosted security testing
  platform, Dream can start and stop it and point it at the model you have loaded. ARTEX is not part of Dream
  and is not included.

## Bring your own models

| Provider | How Dream connects |
|---|---|
| Claude | Claude Agent SDK, or sign in from the sidebar |
| Codex, Grok, Gemini | Their own command-line tools, signed in through the provider's login |
| GitHub Copilot | For bots |
| Any OpenAI-compatible endpoint | An HTTP address and key |
| Local models | The [MachX inference engine](https://github.com/Red-Weasel/machx-inference-engine) on Intel Arc GPUs |

Provider software, accounts, subscriptions and API charges are separate from Dream. Models and credentials are
not included.

![Dream running MiMo-V2.6-Flash locally through the MachX engine while building a whiteboard explainer animation](docs/public/images/dream-mimo-v26-whiteboard.png)
<sub>Dream running MiMo-V2.6-Flash locally through MachX at 20.7 tok/s while building a whiteboard explainer animation.</sub>

![Dream mapping a 952-file project with the Understand-Anything skill](docs/public/images/dream-understand-map.png)
<sub>Dream mapping a 952-file project with the Understand-Anything skill, run locally through MachX.</sub>

## Get started

**Short steps for your system, and a ready request to hand to your own AI agent:
[set up Dream on Linux, Windows or a Mac](docs/public/setup.md).**

Dream needs **Python 3.12+** and **uv**. The desktop app targets **Linux** with GTK 3, VTE and WebKitGTK 4.1;
the terminal version does not need that desktop stack.

```bash
git clone https://github.com/Red-Weasel/Dream-Agent-Harness.git
cd Dream-Agent-Harness
uv sync --locked --extra dev

uv run --locked dream desktop     # the desktop workspace
uv run --locked dream             # the terminal version
```

Choose your project folder when you start a conversation. See
[installation and provider setup](docs/public/getting-started.md).

### In a browser, on another machine, or set up by an agent

The desktop app needs a Linux desktop. Without one (a server you reach over SSH, or a Mac or Windows computer
in front of you with Dream running on a Linux machine), Dream's whole interface runs in a browser:

```bash
uv run --locked dream --serve --workspace /path/to/your/project
```

`--serve` needs no terminal. It prints one address on a line of its own, like
`http://127.0.0.1:PORT/#token=LONG-KEY`, and runs until you stop it. Open that whole address: the page is the
same interface the desktop app shows. Keep the address to yourself: the key in it is what lets a browser in. Dream listens on its own machine only. To use it from another computer,
pin the port and forward it over SSH, then open the printed address on your computer:

```bash
DREAM_GUI_PORT=8765 uv run --locked dream --serve --workspace /path/to/your/project   # on the machine running Dream
ssh -N -L 8765:127.0.0.1:8765 you@that-machine                                          # on your computer
```

**If you are an agent setting Dream up for someone:** start it with `--serve` (plain `dream` and `dream --gui`
expect a terminal and close when their input ends), keep that process running, and give the person the whole
printed address, including everything after `#`: the key in it is what lets a browser in, so pass it to them
only. [The guide](docs/public/getting-started.md#in-a-browser-without-the-desktop-app) has the full steps,
and [the setup page](docs/public/setup.md#hand-it-to-your-agent) has a request you can paste to an agent.

### Local models with the MachX engine

[MachX](https://github.com/Red-Weasel/machx-inference-engine) is the companion inference engine for Intel Arc GPUs.
Dream looks for it at `~/machx-inference-engine`, so cloning both repositories into your home folder needs no
configuration:

```bash
cd ~
git clone https://github.com/Red-Weasel/machx-inference-engine.git
cd machx-inference-engine
source scripts/env.sh
cmake -S . -B build -G Ninja && cmake --build build -j
```

Dream starts and stops the engine itself. For an engine checkout elsewhere, set
`DREAM_MACHX_DIR=/path/to/machx-inference-engine`. Model files are not included. Training, the coding quiz and
the DeepSWE benchmark use the engine; DeepSWE and the bots' computers also need Docker.

## You stay in control

- **Ask** and **Accept edits** ask before every shell command. **Plan** runs nothing and changes nothing.
- **Auto runs every shell command without asking.** Dream has no shell sandbox: commands run on your computer,
  in the project folder, with your account's normal access. Use Auto only where that is acceptable.
- A saved agent never gets more access than the conversation it is started from. Each bot has its own
  permission setting.
- The Claude, Codex, Grok and Gemini command-line tools keep their own approval rules.

More in the [runtime and recovery guide](docs/public/runtime.md) and
[computer controls](docs/public/computer-controls.md).

## Your data stays yours

This repository holds the harness, its bundled assets, curated skills, tests and synthetic fixtures. It ships no
memory database, conversations, personal instructions, logs, credentials or model weights; a new installation
creates its own.

Dream sends prompts, context, files and tool results to the provider you choose. "Stored locally" does not mean
"never sent to a model." See the [data and privacy guide](docs/public/privacy.md).

## Honest limits

- The desktop app is Linux only today. Desktop control by an agent needs X11; Wayland control is not available.
- Features depend on the provider: not every model takes a message mid-turn, reports its workers or supports
  vision.
- Sandman and starting agents by name work in conversations Dream runs itself, not inside a native
  command-line session.
- Training and the coding quiz need the MachX engine and a local model. Which models can be trained is the
  engine's answer.
- A bot's private computer needs Docker and a one-time image build.
- Gemini runs through Google's own Antigravity program (`agy`): install it and sign in there. Dream does not
  sign in to Google itself and sends Google nothing itself. A bot cannot use Gemini.
- Model quality, speed and cost are the provider's, not Dream's.

The November 28, 2026 run of the whole test suite in this repository, on CPU with no model, recorded more than
**24,000 tests passed** and **9 failed**: five need a local Blender installation and four are layout checks that
were already failing before this update. These are fixture and local browser checks; live provider and GPU model
qualification were not performed, and they do not establish model compatibility or benchmark results.
[Development and validation](docs/public/development.md).

## Support

☕ **Buy me a coffee.** Extremely grateful for any support. If Dream is useful to you, donations
are welcome, one-time or monthly. All donations support the project.

[![Buy me a coffee on Ko-fi](https://img.shields.io/badge/Buy%20me%20a%20coffee-Ko--fi-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/redweasel)

## License

Apache-2.0 — see [LICENSE](LICENSE).
