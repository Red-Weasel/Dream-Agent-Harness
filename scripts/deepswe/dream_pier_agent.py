"""Dream as an agent for Pier, the runner of the DeepSWE benchmark (DREAM-716).

    PYTHONPATH=scripts/deepswe pier run -p <tasks>/<task> --agent-import-path dream_pier_agent:DreamAgent \\
        --env docker -n 1 -o <jobs> --job-name <name> -y

What it does in a task's container, and nothing else:
  - puts the self-contained Dream bundle in /installed-agent (scripts/deepswe/build_bundle.py builds it; no network
    is used and the project's own Python is not touched);
  - runs ONE no-window Dream session on /app with the task's instruction as its only message, unchanged
    (`python -m dream.task_run`), in Auto mode, with an empty Dream root;
  - lets that session reach the local engine, and only it, through Pier's proxy (the engine's address is the one
    name on the allowlist);
  - afterwards reports what the session used from the result it left.
It does not commit, does not add to the instruction and does not answer the model: the instruction itself tells the
agent to commit, and work that is not committed is not graded, as for every other agent.

Settings, as `--ak name=value`: bundle (the archive), engine_url (default http://172.17.0.1/v1: the forwarder on
Docker's bridge), temperature (1.0), top_p (0.95), top_k (20), min_p (0), repeat_penalty (1 = off), presence_penalty
(0), frequency_penalty (0), thinking (on): the benchmark's published sampling; effort (none: the engine's own,
which is its highest; or low, medium, high, xhigh, sent with every request); max_tokens (none: what the settings say),
minutes (none), workspace (/app), settings (the Dream behaviour settings to run with; default: this checkout's own
data/runtime-settings.json, as the quiz uses; empty for Dream's built-in defaults). `-m machx/<model>` names the model; without it the one the engine serves is used."""
from __future__ import annotations

import json
import shlex
from pathlib import Path
from urllib.parse import urlparse

from pier.agents.installed.base import BaseInstalledAgent, with_prompt_template
from pier.agents.network import allowlist_from_urls
from pier.environments.base import BaseEnvironment
from pier.models.agent.context import AgentContext
from pier.models.agent.install import AgentInstallSpec, InstallStep
from pier.models.agent.network import NetworkAllowlist
from pier.models.trial.paths import EnvironmentPaths

HOME = "/installed-agent/dream-bundle"
ARCHIVE = "/installed-agent/dream-bundle.tar.gz"
SETTINGS = "/installed-agent/dream-settings.json"
DEFAULT_SETTINGS = Path(__file__).resolve().parents[2] / "data" / "runtime-settings.json"
DEFAULT_BUNDLE = Path(__file__).resolve().parents[2] / "var" / "deepswe" / "dream-bundle.tar.gz"


class DreamAgent(BaseInstalledAgent):
    SUPPORTS_ATIF: bool = False

    def __init__(self, *args, bundle=None, engine_url="http://172.17.0.1/v1", temperature=1.0, top_p=0.95,
                 thinking="on", max_tokens=None, minutes=None, workspace="/app", settings=None, top_k=20, min_p=0.0,
                 repeat_penalty=1.0, presence_penalty=0.0, frequency_penalty=0.0, effort=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._effort = None if effort in (None, "") else str(effort)       # DREAM-723: none = the engine's own (xhigh)
        # The benchmark's published sampling, stated in full so neither Dream's nor the engine's defaults decide it.
        self._sampling = [(flag, None if value in (None, "") else kind(value)) for flag, value, kind in (
            ("--top-k", top_k, int), ("--min-p", min_p, float), ("--repeat-penalty", repeat_penalty, float),
            ("--presence-penalty", presence_penalty, float), ("--frequency-penalty", frequency_penalty, float))]
        chosen = DEFAULT_SETTINGS if settings is None else Path(str(settings)).expanduser().resolve() if settings else None
        self._settings = chosen if chosen is not None and chosen.is_file() else None
        self._bundle = Path(bundle).expanduser().resolve() if bundle else DEFAULT_BUNDLE
        if not self._bundle.is_file():
            raise ValueError(f"The Dream bundle is not at {self._bundle}. Build it with scripts/deepswe/build_bundle.py.")
        parsed = urlparse(str(engine_url))
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("engine_url must be the engine's http address, for example http://172.17.0.1/v1")
        self._engine_url = str(engine_url).rstrip("/")
        self._engine_host = parsed.hostname
        self._engine_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._temperature = None if temperature in (None, "") else float(temperature)
        self._top_p = None if top_p in (None, "") else float(top_p)
        self._thinking = None if thinking in (None, "") else ("on" if str(thinking).lower() in ("on", "true", "1", "yes") else "off")
        self._max_tokens = None if max_tokens in (None, "") else int(max_tokens)
        self._minutes = None if minutes in (None, "") else float(minutes)
        self._workspace = str(workspace)
        manifest = self._bundle.with_suffix("").with_suffix(".json")
        try:
            self._built = json.loads(manifest.read_text())
        except (OSError, ValueError):
            self._built = {}

    @staticmethod
    def name() -> str:
        return "dream"

    def version(self) -> str | None:
        digest = self._built.get("dream_source_sha256")
        return self._version or (f"source-{digest[:12]}" if isinstance(digest, str) else None)

    def install_spec(self) -> AgentInstallSpec:
        # DREAM-719: with Docker, Pier writes these steps into an image build that runs BEFORE any container exists
        # (and then skips them in the container), so a step can use nothing that is uploaded later. The bundle is
        # put in place by setup(), once the container is up. The key still changes with the bundle.
        digest = str(self._built.get("archive_sha256") or "")
        return AgentInstallSpec(agent_name=self.name(), version=self.version(),
                                steps=[InstallStep(run="mkdir -p /installed-agent", user="root")],
                                cache_key=f"dream-bundle-{digest}" if digest else None)

    async def setup(self, environment: BaseEnvironment) -> None:
        await super().setup(environment)
        await environment.upload_file(self._bundle, ARCHIVE)
        # uploaded and unpacked as root: Dream starts its command supervisor only from a Python that is root's
        await self.exec_as_root(environment, command=(
            f"tar --no-same-owner -xzf {ARCHIVE} -C /installed-agent && rm -f {ARCHIVE} && "
            f"chown -R 0:0 {HOME} && chmod -R a+rX,go-w {HOME} && {HOME}/dream --help >/dev/null"))
        if self._settings is not None:
            await environment.upload_file(self._settings, SETTINGS)
            await self.exec_as_root(environment, command=f"chmod a+r {SETTINGS}")

    def network_allowlist(self) -> NetworkAllowlist:
        return allowlist_from_urls([self._engine_url])

    @with_prompt_template
    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        record = (EnvironmentPaths.agent_dir / "dream").as_posix()
        flags = ["--workspace", self._workspace, "--record", record, "--root", "/tmp/dream-root", "--prompt", instruction,
                 "--control", (EnvironmentPaths.agent_dir / "dream-control").as_posix()]
        if self._settings is not None:
            flags += ["--settings", SETTINGS]
        model = self.model_name.split("/", 1)[-1] if self.model_name else None
        for flag, value in (("--model", model), ("--temperature", self._temperature), ("--top-p", self._top_p),
                            ("--thinking", self._thinking), ("--max-tokens", self._max_tokens), ("--minutes", self._minutes),
                            ("--effort", self._effort), *self._sampling):
            if value is not None:
                flags += [flag, str(value)]
        env = self.build_process_env({"DREAM_MACHX_URL": self._engine_url, "DREAM_MACHX_HOST": self._engine_host,
                                      "DREAM_MACHX_PORT": str(self._engine_port)})
        command = (f"mkdir -p {record} && {HOME}/dream {' '.join(shlex.quote(part) for part in flags)} "
                   f"2>&1 </dev/null | tee {(EnvironmentPaths.agent_dir / 'dream.txt').as_posix()}")
        await self.exec_as_agent(environment, command=command, env=env, cwd=self._workspace)

    def populate_context_post_run(self, context: AgentContext) -> None:
        try:
            result = json.loads((self.logs_dir / "dream" / "result.json").read_text())
        except (OSError, ValueError):
            return
        count = lambda key: result[key] if type(result.get(key)) is int else None      # noqa: E731
        context.n_input_tokens = count("input_tokens")
        context.n_cache_tokens = count("cached_tokens")
        context.n_output_tokens = count("output_tokens")
        context.peak_context_tokens = count("peak_prompt_tokens")
        context.n_agent_steps = count("requests")
        context.metadata = {**(context.metadata or {}), "dream": {key: result.get(key) for key in (
            "ended", "error", "model", "reported_model", "seconds", "tool_calls", "failed_tool_calls", "wrong_calls",
            "nonzero_exits", "recovered_calls")}}
