"""General settings journeys using isolated storage and intercepted provider IO."""
from pathlib import Path

import pytest
from playwright.async_api import expect

from dream.core import profiles, settings
from dream.gui import settings_panel
from test_studio_controls import controls as _studio_controls

controls = _studio_controls


ARTIFACTS = Path("artifacts/dream-home-settings-review-20261020")


def test_profile_form_writer_preserves_other_limits_and_rejects_bad_payloads():
    profiles.save_settings("balanced", {"context_limit": 750000, "max_run_tools": 120})
    result = settings_panel.save_profile({"action": "profile", "profile": "lean",
                                         "overrides": {"output_tokens": 8000},
                                         "replace": ["output_tokens", "idle_timeout_s", "vision"]})
    assert result == {"applies": "new sessions", "profile": "lean"}
    saved = profiles.read_settings()
    assert saved["overrides"] == {"context_limit": 750000, "max_run_tools": 120, "output_tokens": 8000}
    before = profiles.settings_path().read_bytes()
    for payload in (
        {"action": "profile", "profile": "bogus"},
        {"action": "profile", "profile": "lean", "scope": "project"},
        {"action": "profile", "profile": "lean", "overrides": []},
        {"action": "profile", "profile": "lean", "overrides": {"output_tokens": 7000}, "replace": []},
    ):
        with pytest.raises(ValueError):
            settings_panel.save_profile(payload)
        assert profiles.settings_path().read_bytes() == before
    projection = settings_panel.view(provider="machx", model=None)
    assert projection["profile_default"] == {"profile": "lean", "overrides": {"output_tokens": 8000}}


@pytest.fixture
async def organized_settings(controls, tmp_path):
    server, page, api, url, errors = controls
    settings.set_workspace(tmp_path)
    profiles.save_settings("balanced", {"context_limit": 750000})
    api.runtime = {"available": False}
    writes, refusal = [], []
    identity = {"workspace": server._session["workspace"], "session_id": "startup:navigation-fixture",
                "settings_session_kind": "startup"}

    async def route(request):
        payload = request.request.post_data_json
        if payload["action"] == "settings_get":
            result = {**settings_panel.view(provider="machx", model=None), **identity}
            result["session_active"] = False
        elif payload["action"] in {"profile", "settings_save"}:
            writes.append(payload)
            if refusal:
                await request.fulfill(status=400, json={"error": refusal[0]})
                return
            if payload["action"] == "profile":
                result = settings_panel.save_profile(payload)
            else:
                result = settings_panel.save(payload["key"], payload["value"], payload["scope"])
                assert payload["expected_workspace"] == identity["workspace"]
                assert payload["expected_session_id"] == identity["session_id"]
                result["settings"] = {**settings_panel.view(provider="machx", model=None), **identity}
        else:
            return await api.route(request)
        await request.fulfill(json={"ok": True, "result": result})

    await page.route("**/api/control", route)
    await page.goto(url)
    await page.locator("#dream-nav-settings").click()
    await expect(page.locator("#dc-settings-content")).to_be_visible()
    return page, writes, refusal, errors


async def test_general_search_defaults_before_engine_and_refusal(organized_settings):
    page, writes, refusal, errors = organized_settings
    await expect(page.locator("#dc-tab-settings")).to_have_text("General")
    await expect(page.locator("#dc-context-title")).to_be_visible()
    await expect(page.locator(".dc-page-art")).to_have_count(0)
    search = page.get_by_role("searchbox", name="Find a setting")
    await search.fill("Image input")
    await expect(page.locator("#dc-vision")).to_be_visible()
    await expect(page.locator("#dc-context-settings")).to_be_hidden()
    await page.locator("#dc-profile").select_option("lean")
    refusal.append("The settings file is busy. Try again.")
    await page.get_by_role("button", name="Save for next session").click()
    await expect(page.locator("#dc-feedback")).to_contain_text("file is busy")
    await expect(page.locator("#dc-profile")).to_have_value("lean")
    refusal.clear()
    await page.get_by_role("button", name="Save for next session").click()
    await expect(page.locator("#dc-feedback")).to_contain_text("when you start a chat")
    assert profiles.read_settings()["profile"] == "lean"
    assert profiles.read_settings()["overrides"]["context_limit"] == 750000
    await search.fill("Output reserve")
    await expect(page.locator("#dc-output_tokens")).to_be_visible()
    await search.fill("zz-no-such-setting")
    await expect(page.locator("#dc-settings-empty")).to_be_visible()
    await search.fill("Context")
    await expect(page.locator("#dc-context-settings")).to_be_visible()
    assert len(writes) == 2 and not errors


async def test_drafts_survive_other_save_scope_and_navigation(organized_settings):
    page, _, _, errors = organized_settings
    search = page.get_by_role("searchbox", name="Find a setting")
    await search.fill("tool calls")
    tool = page.get_by_label("Tool calls per prompt", exact=True)
    await tool.fill("125")
    await search.fill("Max output tokens")
    output = page.get_by_label("Max output tokens", exact=True)
    await output.fill("12000")
    await page.locator('[data-key="output.max_tokens"]').get_by_role("button", name="Save", exact=True).click()
    await expect(page.locator("#dc-feedback")).to_contain_text("Saved")
    await page.locator('[data-settings-scope][value="project"]').check()
    await output.fill("15000")
    # Reset removes the global source, not the unsaved workspace draft.
    await page.locator('[data-key="output.max_tokens"]').get_by_role("button", name="Use default").click()
    await expect(output).to_have_value("15000")
    await page.locator('[data-settings-scope][value="global"]').check()
    await page.locator("#dc-tab-accounts").click()
    await page.locator("#dc-tab-settings").click()
    await search.fill("tool calls")
    await expect(tool).to_have_value("125")
    assert "tool_budget" not in profiles.read_settings().get("numeric", {})
    assert not errors


@pytest.mark.parametrize("width,height", [(1440, 1000), (390, 844)])
async def test_settings_navigation_keyboard_mobile_render(organized_settings, width, height):
    page, _, _, errors = organized_settings
    await page.set_viewport_size({"width": width, "height": height})
    await page.locator("#dc-tab-settings").focus()
    await page.keyboard.press("ArrowRight")
    await expect(page.locator("#dc-tab-accounts")).to_be_focused()
    await page.keyboard.press("End")
    await expect(page.locator("#dc-tab-runtime")).to_be_focused()
    await expect(page.locator("#dc-runtime-state")).to_contain_text("until an engine session")
    await page.keyboard.press("Home")
    await expect(page.locator("#dc-tab-settings")).to_be_focused()
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert await page.locator("#dream-controls").evaluate("e=>e.scrollWidth<=e.clientWidth+1")
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(ARTIFACTS / f"settings-general-{width}.png"))
    assert not errors
