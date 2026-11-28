"""Model-free native discovery boundaries, using disposable executable CLIs."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys

import pytest

from dream.core import native_model_catalog as catalog


AGY = """gemini-3.8-flash-high\tGemini 3.8 Flash High
gemini-3.8-flash-medium\tGemini 3.8 Flash Medium
gemini-3.8-flash-low\tGemini 3.8 Flash Low
claude-sonnet-4-6\tClaude Sonnet 4.6
gpt-oss-120b\tGPT OSS 120B
"""
GROK = """You are logged in with grok.com.

Default model: grok-4.6

Available models:
  * grok-4.6 (default)
  - grok-4.5
"""


def fake_cli(tmp_path, name, script):
    binary = tmp_path / name
    binary.write_text(f"#!{sys.executable}\nimport sys, os\nassert sys.argv[1:] == ['models']\n" + script)
    binary.chmod(0o700)
    return {"PATH": str(tmp_path), "HOME": str(tmp_path)}


def cache_data(**updates):
    data = {"identity": "private-account-identity", "etag": "private-etag", "models": [
        {"slug": "gpt-fixture", "display_name": "Fixture", "visibility": "list",
         "supported_reasoning_levels": [{"effort": "low"}, {"effort": "ultra"}]},
        {"slug": "gpt-hidden", "visibility": "hide"},
    ]}
    data.update(updates)
    return json.dumps(data).encode()


def test_agy_model_ids_are_authoritative_without_independent_efforts():
    rows = catalog.parse_antigravity_models(AGY)
    # DREAM-639 (owner): under Gemini the list is Gemini's own models; the CLI also lists other makers' models
    # that the same Google plan can reach, and those are left out.
    listed = [line.split("\t")[0] for line in AGY.splitlines()]
    assert [row["id"] for row in rows] == [model for model in listed if model.startswith("gemini-")]
    assert any(not model.startswith("gemini-") for model in listed)       # the fixture has some to leave out
    assert all(row["efforts"] == [] and row["capability_status"] == "unknown" for row in rows)
    assert all(row["availability_checked"] and row["catalog_freshness"] == "current" for row in rows)
    assert not any(row["id"] == "gemini-3.1-pro-high" for row in rows)


def test_agy_observed_progress_header_and_parenthesized_labels():
    output = "Fetching available models...\ngemini-3.8-flash-high\tGemini 3.8 Flash (High)\n"
    rows = catalog.parse_antigravity_models(output)
    assert rows[0]["id"] == "gemini-3.8-flash-high"
    assert rows[0]["label"] == "Gemini 3.8 Flash (High)"
    assert rows[0]["efforts"] == []


def test_grok_discards_auth_banner_and_no_invented_effort():
    rows = catalog.parse_grok_models(GROK.replace("grok.com.", "private@example.test."))
    assert [row["id"] for row in rows] == ["grok-4.6", "grok-4.5"]
    assert all(row["efforts"] == [] for row in rows)
    assert "private@" not in json.dumps(rows)


@pytest.mark.parametrize("parser,output", [
    (catalog.parse_antigravity_models, ""),
    (catalog.parse_antigravity_models, AGY + "truncated"),
    (catalog.parse_antigravity_models, "model\tlabel\textra"),
    (catalog.parse_antigravity_models, "id\tlabel\ngemini-test\tName\ngemini-test\tOther"),
    (catalog.parse_antigravity_models, "bad model\tName"),
    (catalog.parse_antigravity_models, "model\tBad\x00label"),
    (catalog.parse_grok_models, GROK + "... more models"),
    (catalog.parse_grok_models, "grok-fake"),
    (catalog.parse_grok_models, GROK + " - grok-4.6"),
])
def test_malformed_list_never_returns_partial_models(parser, output):
    with pytest.raises(catalog.CatalogError):
        parser(output)


@pytest.mark.parametrize("age,expected", [(0, "recent"), (86400, "recent"), (86401, "stale"), (-1, "unknown")])
def test_cache_has_explicit_freshness_and_no_account_claim(age, expected):
    now = datetime(2026, 11, 4, tzinfo=timezone.utc)
    rows = catalog.parse_codex_cache(cache_data(fetched_at=(now - timedelta(seconds=age)).isoformat()), now=now)
    assert len(rows) == 1
    assert rows[0]["efforts"] == ["low", "ultra"]
    assert rows[0]["capability_status"] == "cached"
    assert rows[0]["catalog_freshness"] == expected
    assert rows[0]["availability_checked"] is False
    assert "private" not in json.dumps(rows)


@pytest.mark.parametrize("stamp", [None, "invalid", "2026-11-04T00:00:00", 12])
def test_cache_unknown_timestamp(stamp):
    assert catalog.parse_codex_cache(cache_data(fetched_at=stamp))[0]["catalog_freshness"] == "unknown"


@pytest.mark.parametrize("raw", [b"{", b"[]", b'{"models":null}', b'{"models":[null]}',
                                  b'{"models":[{"visibility":"list","slug":"bad\\nmodel"}]}'])
def test_cache_malformed(raw):
    with pytest.raises(catalog.CatalogError):
        catalog.parse_codex_cache(raw)


@pytest.mark.parametrize("provider,name,output", [("antigravity", "agy", AGY), ("grok", "grok", GROK)])
async def test_real_subprocess_success(provider, name, output, tmp_path):
    env = fake_cli(tmp_path, name, f"print({output!r})\n")
    result = await catalog.discover_native_models(provider, env=env)
    assert result["state"] == "ready" and result["error"] == ""
    assert result["transport"] == "native" and result["models"]
    assert datetime.fromisoformat(result["checked_at"]).tzinfo


@pytest.mark.parametrize("provider,name,output", [("antigravity", "agy", AGY), ("grok", "grok", GROK)])
async def test_desktop_trimmed_path_uses_shared_native_lookup(provider, name, output, tmp_path, monkeypatch):
    folder = tmp_path / ".local" / "bin"
    folder.mkdir(parents=True)
    fake_cli(folder, name, f"print({output!r})\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("NVM_DIR", raising=False)
    before = dict(os.environ)
    result = await catalog.discover_native_models(provider)
    assert result["state"] == "ready" and result["models"]
    assert dict(os.environ) == before


@pytest.mark.parametrize("provider,name,output", [("antigravity", "agy", AGY), ("grok", "grok", GROK)])
async def test_desktop_nvm_cli_gets_sibling_node(provider, name, output, tmp_path, monkeypatch):
    folder = tmp_path / ".nvm" / "versions" / "node" / "v24.0.0" / "bin"
    folder.mkdir(parents=True)
    cli = folder / name
    cli.write_text("#!/usr/bin/env node\n// disposable fixture; no generation\n")
    cli.chmod(0o700)
    node = folder / "node"
    node.write_text(f"#!{sys.executable}\nimport sys, os\n"
                    f"assert sys.argv[1:] == [{str(cli)!r}, 'models']\n"
                    f"assert os.environ['PATH'] == {str(folder)!r}\nprint({output!r})\n")
    node.chmod(0o700)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("NVM_DIR", raising=False)
    before = dict(os.environ)
    result = await catalog.discover_native_models(provider)
    assert result["state"] == "ready" and result["models"]
    assert dict(os.environ) == before


async def test_injected_environment_never_falls_back_to_parent_cli(tmp_path, monkeypatch):
    def forbidden(*args):
        pytest.fail("injected environments must not discover real account CLI installations")
    monkeypatch.setattr(catalog, "locate_command", forbidden)
    result = await catalog.discover_native_models("grok", env={"PATH": str(tmp_path)})
    assert result["state"] == "unavailable" and result["models"] == []


@pytest.mark.parametrize("exit_code", [0, 1])
async def test_auth_failure_redacts_all_process_output(tmp_path, exit_code):
    env = fake_cli(tmp_path, "grok", f"print({GROK!r})\nprint('Unauthorized private-token', file=sys.stderr)\nsys.exit({exit_code})\n")
    result = await catalog.discover_native_models("grok", env=env)
    assert result["state"] == "unauthenticated" and result["models"] == []
    assert "private-token" not in json.dumps(result)


async def test_failed_listing_does_not_offer_bundled_fallback(tmp_path):
    env = fake_cli(tmp_path, "agy", "print('private path /secret/account', file=sys.stderr)\nsys.exit(2)\n")
    result = await catalog.discover_native_models("antigravity", env=env)
    assert result["state"] == "command_failed" and result["models"] == []
    assert "/secret" not in json.dumps(result)


async def test_retry_rediscovers_and_does_not_reuse_prior_account_models(tmp_path):
    env = fake_cli(tmp_path, "grok", f"print({GROK!r})\n")
    first = await catalog.discover_native_models("grok", env=env)
    fake_cli(tmp_path, "grok", "print('Not logged in')\nsys.exit(1)\n")
    second = await catalog.discover_native_models("grok", env=env)
    assert first["state"] == "ready"
    assert second["state"] == "unauthenticated" and second["models"] == []


async def test_output_limit_reaps_owned_child(tmp_path):
    pidfile = tmp_path / "pid"
    env = fake_cli(tmp_path, "agy", f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\nwhile True: print('x' * 8192, flush=True)\n")
    result = await catalog.discover_native_models("antigravity", env=env)
    assert result["state"] == "output_limit" and result["models"] == []
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


@pytest.mark.parametrize("cancel", [False, True])
async def test_timeout_and_cancellation_reap_child(tmp_path, cancel):
    pidfile = tmp_path / "pid"
    env = fake_cli(tmp_path, "agy", f"import time\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n")
    task = asyncio.create_task(catalog.discover_native_models("antigravity", env=env, timeout=3 if cancel else 0.2))
    if cancel:
        async with asyncio.timeout(2):
            while not pidfile.exists():
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        assert result["state"] == "timeout" and result["models"] == []
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


async def test_codex_home_isolated_and_cache_reloaded(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    (first / "models_cache.json").write_bytes(cache_data())
    result = await catalog.discover_native_models("codex", env={"CODEX_HOME": str(first)})
    assert result["state"] == "cached" and result["models"][0]["id"] == "gpt-fixture"
    missing = await catalog.discover_native_models("codex", env={"CODEX_HOME": str(second)})
    assert missing["state"] == "unavailable" and missing["models"] == []
    (first / "models_cache.json").write_text("bad")
    bad = await catalog.discover_native_models("codex", env={"CODEX_HOME": str(first)})
    assert bad["state"] == "malformed" and bad["models"] == []


async def test_cache_fifo_does_not_block(tmp_path):
    os.mkfifo(tmp_path / "models_cache.json")
    result = await catalog.discover_native_models("codex", env={"CODEX_HOME": str(tmp_path)})
    assert result["state"] == "malformed" and result["models"] == []


@pytest.mark.parametrize("provider", ["unknown"])
async def test_unsupported_does_not_start_cli(provider, monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("unsupported discovery must not initialize a model session")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    result = await catalog.discover_native_models(provider)
    assert result["state"] == "unsupported" and result["models"] == []


CLAUDE_METADATA = {"account": {"email": "private@example.test", "token": "secret-token"}, "models": [
    {"value": "default", "resolvedModel": "claude-opus-5[1m]", "displayName": "Default (Opus)",
     "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"],
     "private": "secret-token"},
    {"value": "opus[1m]", "displayName": "Opus", "supportsEffort": True,
     "supportedEffortLevels": ["high", "max"]},
    {"value": "claude-fable-5-1[1m]", "displayName": "Fable"},
    {"value": "haiku", "displayName": "Haiku", "supportedEffortLevels": ["invented"]},
]}


def test_claude_native_aliases_and_verified_efforts_only():
    rows = catalog.parse_claude_metadata(json.dumps(CLAUDE_METADATA))
    assert [row["id"] for row in rows] == ["default", "opus[1m]", "claude-fable-5-1[1m]", "haiku"]
    assert rows[0]["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert rows[0]["capability_status"] == "verified"
    assert rows[2]["efforts"] == rows[3]["efforts"] == []
    assert rows[3]["capability_status"] == "unknown"
    assert "private" not in json.dumps(rows) and "secret" not in json.dumps(rows)
    assert "resolvedModel" not in json.dumps(rows)


@pytest.mark.parametrize("metadata", [
    {}, {"models": [None]}, {"models": []},
    {"models": [{"value": "opus[1m]; touch bad", "displayName": "Invalid"}]},
    {"models": [{"value": "opus", "displayName": "Opus", "supportsEffort": True,
                 "supportedEffortLevels": "high"}]},
])
def test_claude_malformed_metadata_never_offers_fallback(metadata):
    with pytest.raises(catalog.CatalogError):
        catalog.parse_claude_metadata(json.dumps(metadata))


async def test_claude_handshake_has_no_query_and_strips_private_fields(monkeypatch):
    import claude_agent_sdk
    calls = []
    class Client:
        def __init__(self, *, options):
            assert options.tools == [] and options.setting_sources == []
            assert options.mcp_servers == {} and options.strict_mcp_config is True
            assert json.loads(options.settings)["disableAllHooks"] is True
            assert options.cli_path == "/fixture/claude"
            assert options.model is None and options.effort is None
            self.folder = options.cwd
            calls.append("construct")
        async def __aenter__(self):
            assert Path(self.folder).is_dir()
            calls.append("connect")
            return self
        async def get_server_info(self):
            calls.append("metadata")
            return CLAUDE_METADATA
        async def query(self, *args, **kwargs):
            pytest.fail("model catalog must never send a query")
        async def __aexit__(self, *args):
            calls.append("disconnect")
    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)
    result = await catalog._claude_metadata("/fixture/claude")
    assert calls == ["construct", "connect", "metadata", "disconnect"]
    assert "secret" not in json.dumps(result) and "private" not in json.dumps(result)
    assert set(result) == {"models"}


@pytest.mark.parametrize("provider", ["claude", "anthropic"])
async def test_claude_discovery_uses_isolated_metadata_worker(provider, monkeypatch):
    monkeypatch.setattr(catalog, "_listing_environment", lambda command, env: ("/fixture/claude", env))
    async def run(argv, env):
        assert argv == [sys.executable, "-m", "dream.core.native_model_catalog",
                        "--claude-metadata", "/fixture/claude"]
        return 0, json.dumps(CLAUDE_METADATA), ""
    monkeypatch.setattr(catalog, "_run_command", run)
    result = await catalog.discover_native_models(provider)
    assert result["state"] == "ready" and len(result["models"]) == 4
    assert "secret" not in json.dumps(result) and "private" not in json.dumps(result)


async def test_claude_worker_failure_has_no_private_error(monkeypatch):
    async def failed(env):
        return 1, "", "private@example.test secret-token"
    monkeypatch.setattr(catalog, "_run_claude_metadata", failed)
    result = await catalog.discover_native_models("anthropic")
    assert result["state"] == "command_failed" and result["models"] == []
    assert "private" not in json.dumps(result) and "secret" not in json.dumps(result)
