"""DREAM-716, DREAM-719: the Dream agent class as Pier itself loads it. Pier is not one of Dream's packages, so this
runs with Pier's own Python where Pier is installed and is skipped where it is not. A stand-in environment records
what the agent would do in a container; no container is started."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

CHECKOUT = Path(__file__).resolve().parents[1]
PIER_PYTHON = Path.home() / ".local/share/uv/tools/datacurve-pier/bin/python"
SCRIPT = r"""
import asyncio, json, sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from dream_pier_agent import ARCHIVE, DreamAgent
from pier.agents.base import BaseAgent
from pier.environments.agent_setup import dockerfile_install_commands
from pier.models.agent.context import AgentContext

work = Path(tempfile.mkdtemp())
bundle = work / "dream-bundle.tar.gz"
bundle.write_bytes(b"not a real archive")
(work / "dream-bundle.json").write_text(json.dumps({"archive_sha256": "ab" * 32, "dream_source_sha256": "cd" * 32}))
(work / "settings.json").write_text("{}")
agent = DreamAgent(logs_dir=work / "logs", model_name="machx/served-model", bundle=str(bundle), settings=str(work / "settings.json"), thinking=True, effort="medium")
spec = agent.install_spec()


class Result:
    return_code, stdout, stderr = 0, "", ""


class Environment:
    default_user = None
    agent_install_spec = spec          # as with Docker: the steps were built into the image, so setup() skips them

    def __init__(self):
        self.did = []

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        self.did.append(["exec", str(user), command, dict(env or {})])
        return Result()

    async def upload_file(self, source_path, target_path):
        self.did.append(["upload", Path(source_path).name, str(target_path)])

    def agent_process_env(self, env):
        return env


async def go():
    environment = Environment()
    await agent.setup(environment)
    setup = list(environment.did)
    environment.did.clear()
    await agent.run("Fix the bug.\n\nIMPORTANT: commit when done.", environment, AgentContext())
    (work / "logs" / "dream").mkdir(parents=True)
    (work / "logs" / "dream" / "result.json").write_text(json.dumps({"ended": "finished", "input_tokens": 9000, "cached_tokens": 7000, "output_tokens": 300, "peak_prompt_tokens": 4000, "requests": 5, "tool_calls": 9}))
    context = AgentContext()
    agent.populate_context_post_run(context)
    print(json.dumps({"is_agent": isinstance(agent, BaseAgent), "name": agent.name(), "version": agent.version(), "archive": ARCHIVE,
                      "allow": list(agent.network_allowlist().domains), "fingerprint": spec.fingerprint(),
                      "image_build": dockerfile_install_commands(spec, user=None), "setup": setup, "run": environment.did,
                      "context": [context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens, context.peak_context_tokens, context.n_agent_steps]}))

asyncio.run(go())
"""


@pytest.fixture(scope="module")
def seen():
    if not PIER_PYTHON.is_file():
        pytest.skip("Pier is not installed on this computer")
    done = subprocess.run([str(PIER_PYTHON), "-c", SCRIPT, str(CHECKOUT / "scripts" / "deepswe")], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_pier_takes_the_class_and_only_the_engine_is_let_out(seen):
    assert seen["is_agent"] and seen["name"] == "dream" and seen["version"] == "source-" + "cd" * 6
    assert seen["allow"] == ["172.17.0.1"]
    assert seen["context"] == [9000, 7000, 300, 4000, 5]


def test_nothing_built_into_the_image_needs_the_bundle(seen):
    """DREAM-719: with Docker the install steps run in an image build, before any container and before any upload."""
    built = " ".join(seen["image_build"])
    assert "mkdir -p /installed-agent" in built
    assert "dream-bundle" not in built and "tar " not in built
    assert seen["fingerprint"] == "dream-bundle-" + "ab" * 32           # a new bundle is a new image


def test_the_bundle_is_uploaded_then_unpacked_as_root_once_the_container_is_up(seen):
    steps = seen["setup"]
    uploaded = next(i for i, step in enumerate(steps) if step[:2] == ["upload", "dream-bundle.tar.gz"])
    unpacked = next(i for i, step in enumerate(steps) if step[0] == "exec" and "tar --no-same-owner -xzf" in step[2])
    assert steps[uploaded][2] == seen["archive"] and uploaded < unpacked
    assert steps[unpacked][1] == "root" and "chown -R 0:0" in steps[unpacked][2] and "/dream --help" in steps[unpacked][2]
    assert ["upload", "settings.json", "/installed-agent/dream-settings.json"] in steps


def test_the_session_gets_the_task_as_given_the_engine_s_address_and_the_benchmark_s_sampling(seen):
    (kind, _user, command, env), = seen["run"]
    assert kind == "exec" and env == {"DREAM_MACHX_URL": "http://172.17.0.1/v1", "DREAM_MACHX_HOST": "172.17.0.1", "DREAM_MACHX_PORT": "80"}
    assert "--workspace /app --record /logs/agent/dream" in command and "--control /logs/agent/dream-control" in command
    assert "--prompt 'Fix the bug.\n\nIMPORTANT: commit when done.'" in command
    assert "--model served-model" in command and "--settings /installed-agent/dream-settings.json" in command
    for flag in ("--temperature 1.0", "--top-p 0.95", "--thinking on", "--effort medium", "--top-k 20", "--min-p 0.0", "--repeat-penalty 1.0",
                 "--presence-penalty 0.0", "--frequency-penalty 0.0"):
        assert flag in command, flag
    assert "commit" not in command.replace("IMPORTANT: commit when done.", "")     # the adapter itself never commits
