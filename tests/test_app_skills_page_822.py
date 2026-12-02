"""DREAM-822: Read-only, session-scoped connected-app skills on the Skills page."""
from __future__ import annotations

import hashlib

import pytest
from playwright.async_api import expect

from dream import mcp_skills
from test_desktop_chat import chat  # noqa: F401
from test_workspace_library_ui import library  # noqa: F401


def _sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


async def test_app_skills_metadata_is_read_only_and_session_scoped():
    reads = []

    async def request(method, params):
        if method == "skills/list":
            return {
                "skills": [
                    {
                        "name": "deploy-check",
                        "description": "Verify deploy readiness before shipping.",
                        "uri": "skill://deploy-check/SKILL.md",
                        "frontmatter": {
                            "name": "deploy-check",
                            "description": "Verify deploy readiness before shipping.",
                        },
                        "resources": [
                            {"uri": "skill://deploy-check/SKILL.md", "digest": _sha("# deploy"), "size": 8},
                            {"uri": "skill://deploy-check/checklist.md", "digest": _sha("- item"), "size": 6},
                        ],
                    },
                    {
                        "name": "live-query",
                        "description": "Dynamic skill generated on demand.",
                        "uri": "skill://live-query/SKILL.md",
                        "frontmatter": {
                            "name": "live-query",
                            "description": "Dynamic skill generated on demand.",
                        },
                        "resources": "dynamic",
                    },
                ]
            }
        reads.append((method, params))
        raise AssertionError(f"metadata() must never call {method}")

    connected = {"cloud", "localtool"}
    session_a = mcp_skills.AppSkills(asks=True, connected=lambda: connected)
    session_b = mcp_skills.AppSkills(asks=True, connected=lambda: connected)

    assert await session_a.discover(
        "cloud", request, remote=True, identity="cloud\nhttps://secret-token@example.com/mcp"
    ) == []
    assert await session_a.discover(
        "localtool",
        lambda m, p: request(m, p),
        remote=False,
        identity="localtool\nlocal",
    ) == []

    rows = session_a.metadata(shadowed={"localtool:live-query"})
    assert reads == []
    assert session_a._system_seen is False
    assert session_b.metadata() == []  # strictly session-scoped

    by_name = {row["full_name"]: row for row in rows}
    assert set(by_name) == {
        "cloud:deploy-check",
        "cloud:live-query",
        "localtool:deploy-check",
        "localtool:live-query",
    }

    remote_static = by_name["cloud:deploy-check"]
    assert remote_static["read_only"] is True
    assert remote_static["origin"] == "remote"
    assert remote_static["dynamic"] is False
    assert remote_static["approval"] == "ask_on_open"
    assert remote_static["supporting_files"] == ["checklist.md"]
    assert "uri" not in remote_static
    assert "identity" not in remote_static
    assert "secret-token" not in str(remote_static)

    assert by_name["cloud:live-query"]["dynamic"] is True
    assert by_name["cloud:live-query"]["approval"] == "ask_each_read"
    assert by_name["localtool:deploy-check"]["approval"] == "local"
    assert by_name["localtool:live-query"]["shadowed"] is True

    # Approving in-conversation updates the read-only status label without mutating on metadata() read.
    session_a.allow(session_a.get("cloud:deploy-check"))
    updated = {row["full_name"]: row for row in session_a.metadata()}
    assert updated["cloud:deploy-check"]["approval"] == "approved_session"

    # Disconnecting an app removes its skills from metadata immediately.
    connected.remove("cloud")
    assert all(row["app"] != "cloud" for row in session_a.metadata())


async def test_skills_page_shows_read_only_connected_app_skills(library):
    _, page, prompts, _, _ = library
    xss_desc = '<img src=x onerror="window.__xss_fired=1"> Check staging status.'
    selection_state = {
        "session_id": "chat-app-skills",
        "revision": "r1",
        "names": [],
        "source": "All enabled skills",
        "app_skills": [
            {
                "app": "ops",
                "name": "staging-check",
                "full_name": "ops:staging-check",
                "description": xss_desc,
                "remote": True,
                "origin": "remote",
                "dynamic": False,
                "supporting_files": ["runbook.md"],
                "approval": "ask_on_open",
                "shadowed": False,
                "read_only": True,
            },
            {
                "app": "localbox",
                "name": "format-logs",
                "full_name": "localbox:format-logs",
                "description": "Summarize local diagnostic logs.",
                "remote": False,
                "origin": "local",
                "dynamic": False,
                "supporting_files": [],
                "approval": "local",
                "shadowed": False,
                "read_only": True,
            },
        ],
    }
    fetched_skill_urls = []

    async def route_selection(route):
        await route.fulfill(json=selection_state)

    async def route_skill_item(route):
        fetched_skill_urls.append(route.request.url)
        await route.continue_()

    await page.route("**/api/skill-selection", route_selection)
    await page.route("**/api/skills/*", route_skill_item)

    await page.locator("#dream-nav-skills").click()
    section = page.locator("#dream-connected-app-skills")
    await expect(section).to_be_visible()
    await expect(section.locator("h2")).to_have_text("Connected-app skills · 2")

    row = section.locator('[data-app-skill="ops:staging-check"]')
    await expect(row).to_be_visible()
    await expect(row).to_contain_text("Remote app · Static · Asks before opening")
    await expect(row).to_contain_text(xss_desc)
    assert await page.evaluate("Boolean(window.__xss_fired)") is False

    await row.click()
    detail = page.locator("#dream-skills-page .skills-app-detail")
    await expect(detail).to_be_visible()
    await expect(detail).to_contain_text("ops:staging-check")
    await expect(detail).to_contain_text("Read-only · Connected app")
    await expect(detail).to_contain_text("runbook.md")
    await expect(detail).to_contain_text("normal conversation approval flow")
    # Never editable or approvable from the Skills page, and never fetches /api/skills/<app:skill>.
    await expect(detail.locator("textarea")).to_have_count(0)
    await expect(detail.get_by_role("button", name="Save skill")).to_have_count(0)
    await expect(detail.get_by_role("button", name="Approve")).to_have_count(0)
    await expect(detail.get_by_role("button", name="Delete")).to_have_count(0)
    assert fetched_skill_urls == []

    # Search filters connected-app skills as well.
    await page.locator('#dream-skills-page input[type="search"]').fill("format-logs")
    await expect(section.locator('[data-app-skill="ops:staging-check"]')).to_have_count(0)
    await expect(section.locator('[data-app-skill="localbox:format-logs"]')).to_be_visible()

    # Draft a task prefills composer without sending.
    await section.locator('[data-app-skill="localbox:format-logs"]').click()
    await page.locator("#dream-skills-page .skills-app-detail").get_by_role("button", name="Draft a task").click()
    assert prompts == []
    assert "Use the localbox:format-logs skill." in await page.locator("#input").input_value()

    # Return to Skills, open ops:staging-check, update its approval/shadowed status, and refresh:
    # the open detail panel must redraw with the fresh status immediately.
    await page.locator("#dream-nav-skills").click()
    await page.locator('#dream-skills-page input[type="search"]').fill("")
    await section.locator('[data-app-skill="ops:staging-check"]').click()
    detail = page.locator("#dream-skills-page .skills-app-detail")
    await expect(detail).to_contain_text("Asks before opening")
    await expect(detail.get_by_role("button", name="Draft a task")).to_be_enabled()

    selection_state["app_skills"][0]["approval"] = "approved_session"
    selection_state["app_skills"][0]["shadowed"] = True
    await page.locator("#dream-skills-page").get_by_role("button", name="Refresh").click()
    await expect(detail).to_contain_text("Approved for this conversation")
    await expect(detail.get_by_role("button", name="Draft a task")).to_be_disabled()

    # Navigate away while the connected-app detail is open, disconnect the app, and return:
    # Skills must refresh automatically and clear the stale detail panel.
    await page.locator("#dream-nav-projects").click()
    selection_state["app_skills"] = []
    await page.locator("#dream-nav-skills").click()
    await expect(section).to_be_hidden()
    await expect(page.locator("#dream-skills-page .skills-app-detail")).to_have_count(0)
    await expect(page.locator("#dream-skills-page .library-empty")).to_be_visible()


async def test_runtime_control_skill_selection_status_exposes_session_app_skills():
    from types import SimpleNamespace
    from dream.tui.app import App

    async def request(method, params):
        assert method == "skills/list"
        return {
            "skills": [
                {
                    "name": "triage",
                    "description": "Triage open issues.",
                    "uri": "skill://triage/SKILL.md",
                    "frontmatter": {"name": "triage", "description": "Triage open issues."},
                    "resources": "dynamic",
                }
            ]
        }

    skills_registry = mcp_skills.AppSkills(asks=True, connected=lambda: {"tracker"})
    assert await skills_registry.discover("tracker", request, remote=True, identity="tracker\nhttps://example.test") == []

    engine = SimpleNamespace(
        session_id="sess-ctrl-821",
        bot=None,
        skill_selection=None,
        _tool_context=SimpleNamespace(skill_selection=None),
        _mcp=SimpleNamespace(skills=skills_registry),
    )
    app = App.__new__(App)
    app.engine = engine
    app._factory_scoped_payload = lambda payload: payload

    status = await app._runtime_control({"action": "skill_selection_status"})
    assert status["session_id"] == "sess-ctrl-821"
    assert isinstance(status["app_skills"], list) and len(status["app_skills"]) == 1
    row = status["app_skills"][0]
    assert row["full_name"] == "tracker:triage"
    assert row["approval"] == "ask_each_read"
    assert row["read_only"] is True

