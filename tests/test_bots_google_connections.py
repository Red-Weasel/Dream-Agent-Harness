"""Google setup discovery is side-effect free; prepared config uses real MCP validation."""
import json

import pytest

from dream.bots import google_connections as google
from dream.mcp_client import parse_config_document


def test_catalog_never_claims_account_connection_and_returns_fresh_rows():
    cards = google.catalog()
    assert {card["id"] for card in cards} == {"gmail", "google-calendar"}
    assert all(not card["direct_signin_available"] for card in cards)
    assert all(card["setup_state"] == "setup-required" for card in cards)
    assert "connected" not in json.dumps(cards)
    cards[0]["name"] = "Changed"
    assert google.catalog()[0]["name"] == "Gmail"


def test_bridge_guidance_distinguishes_separate_installation_from_hosted_preview():
    note = google.setup_guide('gmail')['alternative']['community_note']
    assert 'ordinary Google APIs' in note
    assert 'not been installed or validated' not in note
    assert 'own' in note and 'token storage' in note


@pytest.mark.parametrize("service", ["gmail", "google-calendar"])
def test_setup_identifies_actual_auth_gap_and_does_not_offer_automatic_install(service):
    guide = google.setup_guide(service)
    assert "Developer Preview" in guide["message"]
    assert "public clients" in guide["message"]
    assert "not an MCP endpoint" in guide["alternative"]["message"]
    assert guide["official_endpoint"].startswith("https://")
    assert "command" not in guide and "client_secret" not in guide
    with pytest.raises(ValueError, match="Direct Google sign-in"):
        google.prepare_custom_connection(service, guide["official_endpoint"])


@pytest.mark.parametrize("service", [None, [], "drive", "Gmail", "../../gmail"])
def test_unknown_service_rejected(service):
    with pytest.raises(ValueError, match="Choose Gmail"):
        google.setup_guide(service)
    with pytest.raises(ValueError, match="Choose Gmail"):
        google.prepare_custom_connection(service, "https://provider.example/mcp")


@pytest.mark.parametrize("endpoint", ["https://provider.example/mcp", "http://127.0.0.1:8000/mcp",
                                     "http://[::1]:8000/mcp"])
def test_custom_provider_prepares_effective_config_without_auth_or_enable(endpoint):
    spec = google.prepare_custom_connection("gmail", endpoint)
    rows, warnings = parse_config_document({"servers": [spec]})
    assert not warnings and rows[0]["url"] == endpoint
    assert set(spec) == {"name", "transport", "url"}


@pytest.mark.parametrize("endpoint", [None, [], "", "gmail.com", "https://GMAIL.COM./",
    "https://calendar.google.com/calendar", "https://mail.google.com/mail/u/0",
    "https://user:secret@provider.example/mcp", "http://provider.example/mcp",
    "file:///tmp/mcp", "python -m server", "https://provider.example:bad/mcp",
    "https://provider.example/mcp?api_key=secret", "https://provider.example/mcp#secret",
    "https://provider.example/mcp\nsecret", "https://provider.example/" + "a" * 4096])
def test_invalid_or_credential_bearing_endpoint_is_rejected_without_echo(endpoint):
    with pytest.raises(ValueError) as error:
        google.prepare_custom_connection("gmail", endpoint)
    assert "secret" not in str(error.value)


@pytest.mark.asyncio
async def test_prepared_config_uses_existing_disabled_publication_and_rejects_retry(tmp_path, monkeypatch):
    from dream import config, extensions, plugins
    from dream.bots import apps
    from dream.mcp_client import load_config

    monkeypatch.setenv("DREAM_EXTENSION_SETTINGS", str(tmp_path / "extensions.json"))
    monkeypatch.setattr(config, "MCP_CONFIG_PATH", tmp_path / "mcp.json")
    monkeypatch.setattr(config, "PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(extensions, "_RUNTIME", {})
    plugins.load()
    spec = google.prepare_custom_connection("gmail", "https://provider.example/mcp")
    result = await apps.add_connection(spec)
    assert result["server"]["on"] is False
    assert result["server"]["connection"] == "not-tested"
    rows, warnings = load_config(config.MCP_CONFIG_PATH)
    assert not warnings and rows[0]["url"] == spec["url"]
    assert extensions.filter_mcp_configs(rows) == []
    before = config.MCP_CONFIG_PATH.read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        await apps.add_connection(spec)
    assert config.MCP_CONFIG_PATH.read_bytes() == before


@pytest.mark.parametrize('target', ['gmail.com', 'https://gmail.com/', 'https://mail.google.com/mail/u/0/', 'calendar.google.com'])
def test_real_connection_form_refuses_google_websites_with_actionable_error(target):
    from dream.bots import apps
    with pytest.raises(ValueError, match='Google website, not an MCP endpoint'):
        apps.connection_spec('google', 'http', target)
