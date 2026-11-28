"""Connected Apps browser contract, through isolated ASGI routing and CPU Chromium.

The connection API below is a deterministic UI fixture, not a transport/keyring
acceptance check. It never starts MCP, reads credentials, or opens a listener.
"""
import asyncio
import copy
import time
from types import SimpleNamespace

import pytest
from playwright.async_api import expect

from test_bots_host import setup, eventually  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser  # noqa: F401


@pytest.fixture
async def connections(live):
    page = live
    row = dict(id="alpha", name="alpha", connection_id="fixture-alpha", revision="rev-1",
               about="HTTP MCP · example.test", transport="http", on=False, configured=False,
               state="off", parent=None, editable=True, deletable=True, auth="keyring",
               credential_configured=True)
    plugin = dict(row, id="plugin-child", name="plugin-child", parent="fixture-plugin",
                  editable=False, deletable=False, credential_configured=False, auth="none")
    fixture = SimpleNamespace(page=page, rows={"alpha": row, "plugin-child": plugin}, jobs={},
                              received=[], targets={}, secrets={}, hold=asyncio.Event(), held=False,
                              status_error=False, status_override=None)
    page.setup.host._apps = lambda: {"servers": list(fixture.rows.values()), "plugins": [], "skills": 0}
    page.setup.host._apps_cache = None
    original = page.setup.server.on_act

    def push():
        page.setup.host._apps_cache = None
        page.push()
    fixture.push = push

    async def act(body):
        kind, p = body["type"], body.get("p", {})
        fixture.received.append(copy.deepcopy(body))
        if kind == "hold-action":
            fixture.held = True
            await fixture.hold.wait()
            return {}
        if kind == "server-add":
            if p["name"] in fixture.rows:
                raise ValueError("A server with this ID already exists.")
            added = dict(row, id=p["name"], name=p["name"], revision="rev-1",
                         transport=p["transport"], credential_configured=bool(p.get("credential")),
                         auth="keyring" if p.get("credential") else "none")
            fixture.rows[p["name"]] = added
            fixture.targets[p["name"]] = p["target"]
            fixture.secrets[p["name"]] = p.get("credential")
            push()
            return {"server": added, "message": "Server saved disabled."}
        if kind in ("server-edit", "server-delete", "server-verify-start", "server-toggle"):
            current = fixture.rows.get(p["id"])
            if not current or current["revision"] != p.get("expected_revision"):
                raise ValueError("Connection changed since this form opened. Reopen it before saving.")
            if kind == "server-toggle":
                current.update(configured=p["value"], on=p["value"], state="on" if p["value"] else "off")
                push()
                return {"server": current, "affected": [p["id"]]}
            if kind == "server-edit":
                if "target" in p and current["credential_configured"] and not (p.get("credential") or p.get("clear_credential")):
                    raise ValueError("Replace or remove the credential before changing the target.")
                if "target" in p:
                    fixture.targets[p["id"]] = p["target"]
                    current["transport"] = p["transport"]
                if p.get("clear_credential"):
                    current["credential_configured"] = False
                if p.get("credential"):
                    fixture.secrets[p["id"]] = p["credential"]
                    current["credential_configured"] = True
                current["revision"] += "-edited"
                push()
                return {"server": current, "message": "Connection saved."}
            if kind == "server-delete":
                del fixture.rows[p["id"]]
                push()
                return {"removed": True, "id": p["id"], "message": "Connection deleted."}
            job_id = "job-" + str(len(fixture.jobs) + 1)
            record = dict(job_id=job_id, id=p["id"], revision=current["revision"], state="running",
                          started_at=time.time(), finished_at=None, tool_count=None, message="")
            fixture.jobs[job_id] = record
            return record
        if kind == "server-verify-status":
            if fixture.status_error:
                raise ValueError("Fixture status unavailable")
            return fixture.status_override or fixture.jobs[p["job_id"]]
        if kind == "server-verify-cancel":
            record = fixture.jobs[p["job_id"]]
            record["state"] = "cancelling"
            return record
        return await original(body)

    page.setup.server.on_act = act
    push()
    await page.evaluate("DreamBots.act('prefs', {view:'apps'})")
    try:
        yield fixture
    finally:
        fixture.hold.set()
        page.setup.server.on_act = original


async def edit(page):
    await page.get_by_role("button", name="Edit alpha", exact=True).click()
    return page.get_by_role("dialog", name="Edit alpha", exact=True)


async def verify(page):
    await page.get_by_role("button", name="Verify alpha", exact=True).click()
    return page.get_by_role("dialog", name="Verify alpha", exact=True)


async def capture(page, name):
    for width, height in [(1440, 900), (390, 844)]:
        await page.set_viewport_size({"width": width, "height": height})
        await page.evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
        await page.screenshot(path=f"/tmp/dream-apps-connections-{name}-{width}.png")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        for surface in await page.locator("dialog[open], .bt-dialog-body:visible").all():
            assert await surface.evaluate("n=>n.scrollWidth<=n.clientWidth+1")
        for dialog in await page.locator("dialog[open]").all():
            dimensions = await dialog.evaluate("n=>({top:n.scrollTop,max:n.scrollHeight-n.clientHeight})")
            if dimensions["max"] > 1:
                for label, top in [("top", 0), ("bottom", dimensions["max"])]:
                    await dialog.evaluate("(n,top)=>n.scrollTop=top", top)
                    await page.screenshot(path=f"/tmp/dream-apps-connections-{name}-{width}-{label}.png")
                await dialog.evaluate("(n,top)=>n.scrollTop=top", dimensions["top"])


async def test_create_disabled_header_and_noauth_connections(connections):
    f, page = connections, connections.page
    await page.get_by_role("button", name="Add an MCP server", exact=True).click()
    dialog = page.get_by_role("dialog", name="Add an MCP server", exact=True)
    await dialog.get_by_label("Server ID", exact=True).fill("fixture-new")
    await dialog.get_by_label("Transport", exact=True).select_option("sse")
    await dialog.get_by_label("Endpoint URL", exact=True).fill("https://example.test/sse")
    await dialog.get_by_label("Authentication", exact=True).select_option("header")
    await dialog.get_by_label("Header name", exact=True).fill("X-Fixture-Token")
    await dialog.get_by_label("New credential", exact=True).fill("fixture-secret")
    await expect(dialog.get_by_label("New credential", exact=True)).to_have_attribute("type", "password")
    page.fail_action = "server-add"
    await dialog.get_by_role("button", name="Add server", exact=True).click()
    await expect(dialog.get_by_role("alert")).to_contain_text("Your draft is kept")
    await expect(dialog.get_by_label("Server ID", exact=True)).to_have_value("fixture-new")
    page.push()
    await expect(dialog.get_by_label("Endpoint URL", exact=True)).to_have_value("https://example.test/sse")
    await capture(page, "create-error")
    page.fail_action = None
    await dialog.get_by_role("button", name="Add server", exact=True).click()
    await expect(dialog).to_have_count(0)
    await expect(page.get_by_role("switch", name="fixture-new", exact=True)).to_have_attribute("aria-checked", "false")
    assert f.secrets["fixture-new"] == {"kind": "header", "name": "X-Fixture-Token", "value": "fixture-secret"}
    await expect(page.get_by_role("button", name="Add an MCP server", exact=True)).to_be_focused()
    await page.get_by_role("button", name="Add an MCP server", exact=True).click()
    dialog = page.get_by_role("dialog", name="Add an MCP server", exact=True)
    await dialog.get_by_label("Server ID", exact=True).fill("local-fixture")
    await dialog.get_by_label("Transport", exact=True).select_option("stdio")
    auth = dialog.get_by_label("Authentication", exact=True)
    # Playwright's disabled matcher follows an OPTION's enclosing label to the
    # SELECT. Check the native option property, then exercise keyboard selection.
    await expect(auth.locator('option[value="bearer"]')).to_have_js_property("disabled", True)
    await expect(auth.locator('option[value="header"]')).to_have_js_property("disabled", True)
    await auth.press("ArrowDown")
    await expect(auth).to_have_value("none")
    await dialog.get_by_label("Command and arguments", exact=True).fill("fixture --safe")
    await expect(dialog.get_by_label("New credential", exact=True)).to_be_hidden()
    await dialog.get_by_role("button", name="Add server", exact=True).click()
    await expect(dialog).to_have_count(0)
    created = next(a["p"] for a in f.received if a["type"] == "server-add" and a["p"]["name"] == "local-fixture")
    assert "credential" not in created and created["target"] == "fixture --safe"
    assert not page.setup.fleet


async def test_edit_keeps_private_target_blank_and_requires_credential_decision(connections):
    f, page = connections, connections.page
    dialog = await edit(page)
    await expect(dialog.get_by_label("Server ID", exact=True)).to_have_attribute("readonly", "")
    await expect(dialog.get_by_label("Transport", exact=True)).to_be_disabled()
    await expect(dialog.locator("input[name=target]")).to_have_value("")
    await expect(dialog.get_by_label("New credential", exact=True)).to_have_value("")
    await dialog.get_by_label("Replace connection target", exact=True).check()
    await dialog.get_by_label("Endpoint URL", exact=True).fill("https://replacement.test/mcp")
    await dialog.get_by_role("button", name="Save changes", exact=True).click()
    await expect(dialog.get_by_role("alert")).to_contain_text("requires a new credential")
    assert not any(a["type"] == "server-edit" for a in f.received)
    await expect(dialog.get_by_label("Authentication", exact=True)).to_be_focused()
    await dialog.get_by_label("Authentication", exact=True).select_option("bearer")
    await dialog.get_by_label("New credential", exact=True).fill("new-fixture-token")
    await capture(page, "edit")
    await dialog.get_by_role("button", name="Save changes", exact=True).click()
    await expect(dialog).to_have_count(0)
    assert f.targets["alpha"] == "https://replacement.test/mcp"
    assert f.secrets["alpha"] == {"kind": "bearer", "value": "new-fixture-token"}
    await expect(page.get_by_role("button", name="Edit alpha", exact=True)).to_be_focused()
    dialog = await edit(page)
    await expect(dialog.get_by_label("New credential", exact=True)).to_have_value("")
    await dialog.get_by_label("Authentication", exact=True).select_option("none")
    await dialog.get_by_role("button", name="Save changes", exact=True).click()
    await expect(dialog).to_have_count(0)
    saved = [a["p"] for a in f.received if a["type"] == "server-edit"][-1]
    assert saved["clear_credential"] is True and "target" not in saved and "transport" not in saved


async def test_stale_edit_retains_draft_and_keyboard_modal_focus(connections):
    f, page = connections, connections.page
    dialog = await edit(page)
    await dialog.get_by_label("Replace connection target", exact=True).check()
    await dialog.get_by_label("Endpoint URL", exact=True).fill("https://draft.test/mcp")
    await dialog.get_by_label("Authentication", exact=True).select_option("none")
    f.rows["alpha"]["revision"] = "changed-elsewhere"
    f.push()
    await dialog.get_by_role("button", name="Save changes", exact=True).click()
    await expect(dialog.get_by_role("alert")).to_contain_text("Connection changed")
    await expect(dialog.get_by_label("Endpoint URL", exact=True)).to_have_value("https://draft.test/mcp")
    await capture(page, "stale-edit")
    await dialog.get_by_role("button", name="Save changes", exact=True).focus()
    await page.keyboard.press("Tab")
    assert await dialog.evaluate("d=>d.contains(document.activeElement)")
    await page.keyboard.press("Shift+Tab")
    assert await dialog.evaluate("d=>d.contains(document.activeElement)")
    await page.keyboard.press("Escape")
    await expect(dialog).to_have_count(0)
    await expect(page.get_by_role("dialog", name="Settings", exact=True)).to_be_visible()
    await expect(page.get_by_role("button", name="Edit alpha", exact=True)).to_be_focused()
    assert not f.targets


async def test_delete_failure_then_success_and_plugin_readonly(connections):
    f, page = connections, connections.page
    for action in ("Edit", "Delete", "Verify"):
        await expect(page.get_by_role("button", name=action + " plugin-child", exact=True)).to_have_count(0)
    await expect(page.get_by_text("Managed by its plugin.", exact=False)).to_be_visible()
    await capture(page, "list")
    await page.get_by_role("button", name="Delete alpha", exact=True).click()
    dialog = page.get_by_role("dialog", name="Delete alpha", exact=True)
    page.fail_action = "server-delete"
    await dialog.get_by_role("button", name="Delete connection", exact=True).click()
    await expect(dialog.get_by_role("alert")).to_contain_text("Fixture rejected")
    assert "alpha" in f.rows
    await capture(page, "delete-error")
    page.fail_action = None
    await dialog.get_by_role("button", name="Delete connection", exact=True).click()
    await expect(dialog).to_have_count(0)
    await expect(page.get_by_role("switch", name="alpha", exact=True)).to_have_count(0)
    await expect(page.get_by_role("button", name="Add an MCP server", exact=True)).to_be_focused()


async def test_disabled_verification_failure_success_and_recorded_wording(connections):
    f, page = connections, connections.page
    dialog = await verify(page)
    assert not f.jobs  # Opening a form never starts an executable or request.
    await expect(dialog.get_by_text("not continuous connection health", exact=False)).to_be_visible()
    await dialog.get_by_role("button", name="Start check", exact=True).click()
    await expect(dialog.get_by_role("status")).to_contain_text("Checking initialize")
    await expect(page.get_by_role("switch", name="alpha", exact=True)).to_have_attribute("aria-checked", "false")
    f.jobs["job-1"].update(state="failed", message="Fixture authentication rejected", finished_at=time.time())
    await expect(dialog.get_by_role("status")).to_contain_text("Recorded check failed")
    await expect(dialog.get_by_role("alert")).to_contain_text("authentication rejected")
    await capture(page, "verify-failed")
    await dialog.get_by_role("button", name="Check again", exact=True).click()
    await eventually(lambda: "job-2" in f.jobs)
    f.jobs["job-2"].update(state="passed", tool_count=3, finished_at=time.time())
    await expect(dialog.get_by_role("status")).to_contain_text("Recorded check passed · 3 tools listed")
    await capture(page, "verify-passed")
    assert not page.setup.fleet


async def test_cancel_bypasses_queued_actions_and_waits_for_cleanup(connections):
    f, page = connections, connections.page
    await page.evaluate("void DreamBotsTransport.dispatch('hold-action',{})")
    await eventually(lambda: f.held)
    dialog = await verify(page)
    await dialog.get_by_role("button", name="Start check", exact=True).click()
    await expect(dialog.get_by_role("button", name="Cancel check", exact=True)).to_be_visible()
    await dialog.get_by_role("button", name="Cancel check", exact=True).click()
    await expect(dialog.get_by_role("status")).to_contain_text("Waiting for cleanup")
    assert not f.hold.is_set()
    assert f.jobs["job-1"]["state"] == "cancelling"
    await capture(page, "verify-cancelling")
    f.jobs["job-1"].update(state="cancelled", finished_at=time.time())
    await expect(dialog.get_by_role("status")).to_contain_text("cleanup completed")
    f.hold.set()


async def test_status_failure_manual_refresh_and_stale_result(connections):
    f, page = connections, connections.page
    dialog = await verify(page)
    f.status_error = True
    await dialog.get_by_role("button", name="Start check", exact=True).click()
    await expect(dialog.get_by_role("alert")).to_contain_text("Could not read check status")
    requests = len([a for a in f.received if a["type"] == "server-verify-status"])
    await page.wait_for_timeout(1000)
    assert len([a for a in f.received if a["type"] == "server-verify-status"]) == requests
    f.status_error = False
    f.rows["alpha"]["revision"] = "new-source"
    f.push()
    f.jobs["job-1"].update(state="passed", tool_count=999)
    await dialog.get_by_role("button", name="Refresh check status", exact=True).click()
    await expect(dialog.get_by_role("status")).to_contain_text("Check is stale")
    await expect(dialog.get_by_role("status")).not_to_contain_text("999")
    await expect(dialog.get_by_role("button", name="Check again", exact=True)).to_be_disabled()


async def test_escape_requests_cancellation_and_clears_secret_fields(connections):
    f, page = connections, connections.page
    dialog = await edit(page)
    await dialog.get_by_label("Authentication", exact=True).select_option("bearer")
    await dialog.get_by_label("New credential", exact=True).fill("ephemeral-fixture-secret")
    secret = await dialog.get_by_label("New credential", exact=True).element_handle()
    await page.keyboard.press("Escape")
    await expect(dialog).to_have_count(0)
    # Role locators stop matching as soon as a dialog is hidden, before its
    # queued close handler necessarily runs. Also wait for actual disposal.
    await expect(page.locator("dialog.bt-app-dialog")).to_have_count(0)
    assert await secret.evaluate("n=>n.value") == ""
    dialog = await verify(page)
    await dialog.get_by_role("button", name="Start check", exact=True).click()
    await expect(dialog.get_by_role("button", name="Cancel check", exact=True)).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(dialog).to_have_count(0)
    await eventually(lambda: f.jobs["job-1"]["state"] == "cancelling")
    await expect(page.get_by_role("dialog", name="Settings", exact=True)).to_be_visible()
    await expect(page.get_by_role("button", name="Verify alpha", exact=True)).to_be_focused()
    assert not any(a["type"] == "server-edit" for a in f.received)


async def test_mismatched_job_result_is_not_presented_as_success(connections):
    f, page = connections, connections.page
    dialog = await verify(page)
    await dialog.get_by_role("button", name="Start check", exact=True).click()
    await eventually(lambda: "job-1" in f.jobs)
    f.status_override = dict(f.jobs["job-1"], job_id="foreign-job", state="passed", tool_count=777)
    await expect(dialog.get_by_role("alert")).to_contain_text("does not match this connection revision")
    await expect(dialog.get_by_role("status")).not_to_contain_text("777")
    f.status_override = None
    await dialog.get_by_role("button", name="Cancel check", exact=True).click()
    await expect(dialog.get_by_role("status")).to_contain_text("Waiting for cleanup")


async def test_legacy_command_replacement_and_keyboard_submit(connections):
    f, page = connections, connections.page
    f.rows["alpha"].update(transport="stdio", auth="legacy", about="Local MCP command")
    f.push()
    dialog = await edit(page)
    await dialog.get_by_label("Replace connection target", exact=True).check()
    await dialog.get_by_label("Command and arguments", exact=True).fill("fixture-command --safe")
    await expect(dialog.get_by_text("clears its previous environment overrides", exact=False)).to_be_visible()
    await dialog.get_by_label("Authentication", exact=True).select_option("none")
    await expect(dialog.get_by_text("No authentication also clears", exact=False)).to_be_visible()
    await dialog.get_by_label("Command and arguments", exact=True).press("Enter")
    await expect(dialog).to_have_count(0)
    saved = next(a["p"] for a in f.received if a["type"] == "server-edit")
    assert saved["clear_credential"] is True and saved["transport"] == "stdio"
    assert saved["target"] == "fixture-command --safe" and "credential" not in saved
    dialog = await verify(page)
    await expect(dialog.get_by_text("trusted host integration", exact=False)).to_be_visible()


async def test_stale_toggle_cannot_enable_recreated_connection(connections):
    f, page = connections, connections.page
    switch = page.get_by_role("switch", name="alpha", exact=True)
    await expect(switch).to_have_attribute("aria-checked", "false")
    # Recreate the same server ID without delivering its new snapshot yet.
    previous = f.rows.pop("alpha")
    f.rows["alpha"] = dict(previous, connection_id="recreated-alpha", revision="recreated-revision")
    await switch.click()
    await expect(page.locator(".bt-live-error")).to_contain_text("Connection changed")
    await expect(page.locator(".bt-live-error")).to_be_visible()
    assert f.rows["alpha"]["configured"] is False
    rejected = [a["p"] for a in f.received if a["type"] == "server-toggle"]
    assert rejected == [{"id": "alpha", "expected_revision": "rev-1", "value": True}]
    # A fresh row requires a new explicit click and supplies the new revision.
    f.push()
    await page.wait_for_function("DreamBots.data.APPS.servers.find(s=>s.id==='alpha').revision === 'recreated-revision'")
    await switch.click()
    await expect(switch).to_have_attribute("aria-checked", "true")
    accepted = [a["p"] for a in f.received if a["type"] == "server-toggle"][-1]
    assert accepted == {"id": "alpha", "expected_revision": "recreated-revision", "value": True}
    assert f.rows["alpha"]["configured"] is True


async def test_webkit_unidentified_reverse_tab_preserves_dialog_focus(connections):
    page = connections.page
    dialog = await edit(page)
    first = dialog.get_by_label("Server ID", exact=True)
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    await save.focus()
    await page.keyboard.press("Tab")
    await expect(first).to_be_focused()
    # Exact native WebKitGTK reverse-keydown fields observed on private Xvfb.
    handled = await first.evaluate('''n => {
        const event = new KeyboardEvent('keydown', {key:'Unidentified',code:'Tab',
            keyCode:9,which:9,shiftKey:true,bubbles:true,cancelable:true});
        n.dispatchEvent(event);
        return event.defaultPrevented;
    }''')
    assert handled
    await expect(save).to_be_focused()
    await first.focus()
    unrelated = await first.evaluate('''n => {
        const event = new KeyboardEvent('keydown', {key:'Unidentified',code:'KeyA',
            keyCode:65,which:65,shiftKey:true,bubbles:true,cancelable:true});
        n.dispatchEvent(event);
        return event.defaultPrevented;
    }''')
    assert not unrelated
    await expect(first).to_be_focused()
