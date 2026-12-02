"""Live page through real ASGI actions and the in-process host, with a model-free engine.

Headless Chromium only; HTTP and WebSocket routes are intercepted, with no listener,
owner display, credentials, or provider call. Snapshots are the host's actual payloads.
"""
import asyncio
import json
import os
import re
import time
from pathlib import Path

import httpx
import pytest
from playwright.async_api import expect, Error as PlaywrightError

from test_bots_host import setup, eventually  # shared isolated host fixture
from test_bots_look import browser  # headless, GPU disabled


@pytest.fixture
async def live(browser, setup, request):
    # Overview reads computer status even when no computer was started. Keep
    # ordinary browser journeys independent of the owner's Docker daemon.
    async def dormant_computer(_bot):
        return {'running': False, 'exists': False}
    setup.host.computers.runtime.status = dormant_computer
    page = await browser.new_page(viewport={"width": 1440, "height": 900})
    page.set_default_timeout(6000)
    page.errors = []
    setup.server.refresh_auth = setup.host.refresh_auth
    page.actions = []
    page.fail_action = None
    page.action_failures = {}
    page.action_times = []
    if getattr(request, "param", None):
        await page.add_init_script("window.DreamBotsLiveTiming = " + json.dumps(request.param))
    sockets = []
    async def websocket(ws):
        sockets.append(ws)
        ws.send(json.dumps({"kind": "snapshot", "data": setup.host.snapshot()}))
    await page.route_web_socket("**/ws?*", websocket)
    def push(data):
        for ws in sockets:
            ws.send(json.dumps({"kind": "snapshot", "data": data}))
    setup.server.push = push
    page.push = lambda: push(setup.host.snapshot())
    page.sockets = sockets
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=setup.server.app), base_url="http://127.0.0.1:49637") as client:
        async def serve(route):
            req = route.request
            failure = None
            if req.method == "POST" and '/api/computer/' not in req.url:
                body = req.post_data_json
                page.actions.append(body)
                page.action_times.append((body["type"], time.monotonic()))
                failures = page.action_failures.get(body["type"], [])
                failure = failures.pop(0) if failures else None
                if failure == "abort":
                    await route.abort("connectionreset")
                    return
                if failure == "503":
                    await route.fulfill(status=503, json={"error": "Temporary fixture outage"})
                    return
                if failure == "400-nonjson":
                    await route.fulfill(status=400, body="Rejected", content_type="text/plain")
                    return
                assert req.headers.get("x-dream-token") == setup.server.token
                if body["type"] == page.fail_action:
                    await route.fulfill(status=400, json={"error": getattr(page, "failure_message", "Fixture rejected this write")})
                    return
            response = await client.request(req.method, req.url, headers=req.headers, content=req.post_data_buffer)
            if failure == "delivered-nonjson":
                await route.fulfill(status=200, body="Interrupted response", content_type="text/plain")
            else:
                try:
                    await route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)
                except PlaywrightError as exc:
                    if not (req.failure and "Route is already handled" in str(exc)):
                        raise
        await page.route("**/*", serve)
        async def catalog(route):
            from urllib.parse import urlparse, parse_qs
            from dream.bots import engines
            query = parse_qs(urlparse(route.request.url).query)
            payload = route.request.post_data_json if route.request.method == 'POST' else {k:v[0] for k,v in query.items()}
            provider = payload['provider']
            rows = engines.model_choices(provider) if provider != 'machx' else []
            if provider == 'machx':
                rows = [{'id':'fixture-local','label':'Fixture local','efforts':[]}]
            await route.fulfill(json={'ok':True,'result':{'provider':provider,'transport':payload['transport'],'state':'ready',
                'models':[{**r,'catalog_source':'fixture_provider','availability_checked':True} for r in rows]}})
        await page.route('**/api/model-catalog**', catalog)
        await page.goto("http://127.0.0.1:49637/#token=" + setup.server.token)
        await page.wait_for_function("!!window.DreamBots")
        page.setup = setup
        try:
            yield page
        finally:
            await page.close()
    assert not page.errors


async def create(page, name="Scout"):
    await page.get_by_role("button", name="New bot", exact=True).first.click()
    await page.locator('[data-key="new:name"]').fill(name)
    await page.locator('[data-key="new:ins"]').fill("Keep private notes and ask before commands.")
    await page.locator('[data-key="new:create"]').click()
    await expect(page.locator('[data-key="ed:instructions"]')).to_be_visible()
    return page.setup.store.list()[-1]


async def panel(page, view):
    await page.evaluate("view => DreamBots.act('panel', {view})", view)


async def audit(page, key, behavior, sizes=None):
    if not os.environ.get("DREAM_BOTS_UI_AUDIT"):
        return
    folder = Path("/tmp/dream301-ui-audit")
    folder.mkdir(exist_ok=True)
    original = page.viewport_size
    manifest = folder / "manifest.json"
    entries = json.loads(manifest.read_text()) if manifest.exists() else {}
    for label, width, height in sizes or [("desktop", 1440, 900), ("phone", 390, 844)]:
        await page.set_viewport_size({"width": width, "height": height})
        await page.evaluate("new Promise(resolve => requestAnimationFrame(()=>requestAnimationFrame(resolve)))")
        controls = await page.locator('button,input,select,textarea').evaluate_all("ns => ns.filter(n=>n.getClientRects().length).map(n=>({label:n.getAttribute('aria-label')||n.textContent||n.name,disabled:n.disabled,role:n.getAttribute('role')}))")
        selector = 'dialog[open]' if await page.locator('dialog[open]').count() else '.bt-dialog-body:visible' if await page.locator('.bt-dialog-body:visible').count() else '.bt-panel-body:visible' if await page.locator('.bt-panel-body:visible').count() else '.bt-stream:visible'
        scroll = page.locator(selector).last
        paths = []
        metrics = await scroll.evaluate("n=>({height:n.clientHeight,max:n.scrollHeight-n.clientHeight,top:n.scrollTop})") if await scroll.count() else {"height": height, "max": 0, "top": 0}
        positions = list(range(0, max(1, metrics["max"]), max(1, int(metrics["height"] * .85)))) + ([metrics["max"]] if metrics["max"] else [])
        for i, top in enumerate(positions[:8]):
            if await scroll.count():
                await scroll.evaluate("(n,top)=>n.scrollTop=top", top)
            path = folder / f"{key}-{label}-{i + 1}.png"
            await page.screenshot(path=str(path))
            paths.append(str(path))
        if await scroll.count():
            await scroll.evaluate("(n,top)=>n.scrollTop=top", metrics["top"])
        entries[f"{key}-{label}"] = {"behavior": behavior, "controls": controls, "screenshots": paths}
    manifest.write_text(json.dumps(entries, indent=2))
    await page.set_viewport_size(original)


async def test_create_save_failed_draft_and_live_updates(live):
    page = live
    bot = await create(page)
    assert page.setup.store.read(bot, "instructions") == "Keep private notes and ask before commands."
    ed = page.locator('[data-key="ed:instructions"]')
    await ed.fill("Unsaved work")
    page.push()
    await expect(ed).to_have_value("Unsaved work")
    page.fail_action = "save"
    await page.get_by_role("button", name="Save changes", exact=True).click()
    await expect(page.get_by_role("alert")).to_contain_text("Fixture rejected")
    await expect(ed).to_have_value("Unsaved work")
    assert page.setup.store.read(bot, "instructions") != "Unsaved work"
    page.fail_action = None
    await page.get_by_role("button", name="Save changes", exact=True).click()
    await eventually(lambda: page.setup.store.read(bot, "instructions") == "Unsaved work")
    await page.get_by_role("button", name="Undo last save").click()
    await expect(ed).to_have_value("Keep private notes and ask before commands.")
    assert all(a["p"].get("nonce") for a in page.actions if a["type"] == "create")
    await page.screenshot(path="/tmp/dream-bots-live-editor.png")


async def test_send_queue_stop_and_failure_keep_text(live):
    page = live
    bot = await create(page)
    await page.evaluate("DreamBots.act('panel-close')")
    text = page.get_by_role("textbox", name="Message Scout")
    await text.fill("first")
    await text.press("Enter")
    await eventually(lambda: page.setup.fleet and page.setup.fleet[0].prompts == ["first"])
    await expect(text).to_have_value("")
    await text.fill("second")
    await text.press("Enter")
    await expect(page.locator('.bt-tag', has_text="Queued")).to_have_count(1)
    assert page.setup.fleet[0].prompts == ["first"]
    await page.get_by_role("button", name="Stop", exact=True).click()
    await expect(page.locator('.bt-waiting')).to_contain_text("Stopped")
    page.fail_action = "send"
    await text.fill("failed send")
    await text.press("Enter")
    await expect(page.get_by_role("alert")).to_contain_text("Fixture rejected")
    await expect(text).to_have_value("failed send")
    sends = len([a for a in page.actions if a["type"] == "send"])
    await page.sockets[-1].close()
    await asyncio.sleep(2.3)
    assert len([a for a in page.actions if a["type"] == "send"]) == sends
    await expect(text).to_have_value("failed send")
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.screenshot(path="/tmp/dream-bots-live-mobile.png")
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


async def test_permission_confirmation_engine_switch_and_upload(live):
    page = live
    bot = await create(page)
    await panel(page, "permission")
    await page.get_by_role("radio", name="Runs commands without asking", exact=True).click()
    await audit(page, "permission-confirm", "Auto permission requires explicit confirmation before persistence")
    assert page.setup.store.get(bot.id).permission == "accept-edits"
    await page.get_by_role("button", name="Turn it on").click()
    await eventually(lambda: page.setup.store.get(bot.id).permission == "auto")
    assert next(a for a in page.actions if a["type"] == "perm")["p"]["confirm"] is True
    await panel(page, "engine")
    await page.locator('[data-key="engine:codex"]').click()
    await eventually(lambda: page.setup.store.get(bot.id).engine == "codex")
    await panel(page, "files")
    async with page.expect_file_chooser() as chooser:
        await page.get_by_role("button", name="Choose files").click()
    await (await chooser.value).set_files({"name": "brief.txt", "mimeType": "text/plain", "buffer": b"Source only"})
    await expect(page.get_by_role("button", name="Remove brief.txt")).to_be_visible()
    assert (bot.home() / "files" / "brief.txt").read_text() == "Source only"
    await page.get_by_role("button", name="Remove brief.txt").click()
    await page.get_by_role("button", name="Undo removing brief.txt").click()
    await expect(page.get_by_role("button", name="Remove brief.txt")).to_be_visible()


async def test_skills_routines_and_group_creation(live):
    page = live
    await create(page)
    await panel(page, "skills")
    await page.get_by_role("button", name="New skill", exact=True).click()
    dialog = page.get_by_role("dialog", name="New skill")
    await dialog.get_by_label("Name", exact=True).fill("Research")
    await dialog.get_by_label("Playbook").fill("Use primary sources.")
    await dialog.get_by_role("button", name="Create", exact=True).click()
    await expect(dialog).to_have_count(0)
    await expect(page.get_by_role("switch", name="Use Research")).to_be_visible()
    await panel(page, "routines")
    await page.get_by_role("button", name="New routine", exact=True).click()
    dialog = page.get_by_role("dialog", name="New routine")
    await dialog.get_by_label("Name", exact=True).fill("Daily notes")
    await dialog.get_by_label("What it does each time").fill("Summarize notes")
    await dialog.get_by_role("button", name="Create", exact=True).click()
    await expect(dialog).to_have_count(0)
    await expect(page.get_by_role("textbox", name="Routine name")).to_have_value("Daily notes")
    await expect(page.get_by_role("switch", name="Runs on schedule")).to_have_attribute("aria-checked", "false")
    await create(page, "Writer")
    await page.get_by_role("button", name="New group", exact=True).click()
    dialog = page.get_by_role("dialog", name="New group")
    await dialog.get_by_label("Name", exact=True).fill("Team")
    ids = [b.id for b in page.setup.store.list()]
    await dialog.get_by_label("Bots (select two or more)").select_option(ids)
    await dialog.get_by_role("button", name="Create", exact=True).click()
    await expect(dialog).to_have_count(0)
    await expect(page.get_by_role("textbox", name="Message Team")).to_be_visible()
    await page.get_by_role("textbox", name="Message Team").fill("Discuss this")
    await page.get_by_role("button", name="Send", exact=True).click()
    await expect(page.locator('.bt-live-error')).not_to_be_visible()
    try:
        await eventually(lambda: len(page.setup.fleet) == 2 and all(e.prompts for e in page.setup.fleet))
    except TimeoutError:
        pytest.fail(str({"errors": await page.locator('.bt-live-error').inner_text(), "fleet": len(page.setup.fleet), "actions": page.actions[-2:]}))
    await expect(page.get_by_role("button", name="Stop", exact=True)).to_be_visible()
    for engine in page.setup.fleet:
        engine.finish("Reply from " + engine.kwargs["bot"].name)
    await expect(page.get_by_role("log").get_by_text("Reply from Scout", exact=True)).to_be_visible()
    await expect(page.get_by_role("log").get_by_text("Reply from Writer", exact=True)).to_be_visible()
    await expect(page.locator('[data-key^="row:group:"]')).not_to_have_class(re.compile("unread"))
    await page.screenshot(path="/tmp/dream-bots-live-group.png")


async def test_approval_question_and_external_change_cards(live):
    page = live
    bot = await create(page)
    await page.evaluate("DreamBots.act('panel-close')")
    await page.get_by_role("textbox", name="Message Scout").fill("work")
    await page.get_by_role("button", name="Send", exact=True).click()
    await eventually(lambda: bool(page.setup.fleet))
    approval = asyncio.create_task(page.setup.host.request_permission(bot.id, "run_bash", {"command": "pwd"}))
    await expect(page.get_by_role("button", name="Allow once", exact=True)).to_be_visible()
    await audit(page, "tool-approval", "Owner Allow once resolves the pending permission future")
    await page.get_by_role("button", name="Allow once", exact=True).click()
    assert await approval == "y"
    await page.locator('.bt-activity > summary').last.click()
    await expect(page.get_by_text("Allowed once", exact=True)).to_be_visible()
    question = asyncio.create_task(page.setup.host.request_question(bot.id, "Which format?", ["Brief", "Detailed"]))
    choice = page.get_by_role("button", name="Brief", exact=True)
    await audit(page, "bot-choice-question", "Keyboard A chooses Brief and resolves host question")
    await choice.focus()
    await choice.press("A")
    assert await question == {"answer": "Brief"}
    await expect(page.get_by_text("Answered", exact=True)).to_be_visible()
    free = asyncio.create_task(page.setup.host.request_question(bot.id, "Name the folder", []))
    await expect(page.get_by_text("Name the folder", exact=True)).to_be_visible()
    await audit(page, "bot-freeform-question", "Composer answers a pending free-text question")
    await page.get_by_role("textbox", name="Message Scout").fill("reports")
    await page.get_by_role("button", name="Send", exact=True).click()
    assert await free == {"answer": "reports"}
    await page.setup.host.stop_turn(bot.id)
    (bot.home() / "BOT.md").write_text("External edit")
    page.push()
    await expect(page.get_by_role("button", name="Revert", exact=True)).to_be_visible()
    await page.get_by_text("Show the change", exact=True).click()
    await expect(page.locator('.bt-diff')).to_contain_text("+External edit")
    await page.get_by_role("button", name="Revert", exact=True).click()
    await expect(page.get_by_text("Reverted", exact=True)).to_be_visible()
    assert page.setup.store.read(bot, "instructions") == "Keep private notes and ask before commands."
    await page.screenshot(path="/tmp/dream-bots-live-requests.png")


async def test_signin_device_status_cancel_and_keyboard(live):
    page = live
    class Signin:
        def __init__(self):
            self.state = "pending"
            self.cancelled = []
        async def start(self, provider, method=None):
            assert method in ("device", "browser")
            if method == "browser":
                return {"login_id": "fixture-browser", "provider": provider, "mode": "auth-url", "url": "https://auth.example.test/browser", "message": "Finish browser sign-in.", "state": "pending"}
            return {"login_id": "fixture-login", "provider": provider, "mode": "device-code", "url": "https://auth.example.test/device", "user_code": "ABC-123", "expires_in": 300, "message": "Enter the code in your browser.", "state": "pending"}
        def status(self, login_id):
            return {"state": self.state, "message": "Still waiting"}
        async def cancel(self, login_id):
            self.cancelled.append(login_id)
    page.setup.server.signin = Signin()
    page.setup.engines._cloud["codex"]["signed"] = False
    page.push()
    await page.get_by_role("button", name="Settings", exact=True).click()
    await page.get_by_role("button", name="Models", exact=True).click()
    await page.context.route("https://auth.example.test/**", lambda route: route.fulfill(body="Sign-in fixture"))
    async with page.expect_popup() as opened:
        await page.get_by_role("button", name="Sign in to ChatGPT", exact=True).click()
    await expect(await opened.value).to_have_url("https://auth.example.test/device")
    assert [a for a in page.actions if a["type"] == "signin-start"][-1]["p"]["method"] == "device"
    await expect(page.get_by_text("Code: ABC-123", exact=True)).to_be_visible()
    await audit(page, "signin-device-code", "Device code shown; status polled and cancel tested")
    await expect(page.get_by_role("link", name="Open sign-in page")).to_have_attribute("href", "https://auth.example.test/device")
    assert len(page.context.pages) == 2  # the sign-in click reserves its popup before the request
    await page.context.pages[-1].close()
    await asyncio.sleep(1.7)
    assert any(a["type"] == "signin-status" for a in page.actions)
    await page.get_by_role("button", name="Cancel sign-in").click()
    await expect(page.get_by_text("Code: ABC-123", exact=True)).to_have_count(0)
    assert page.setup.server.signin.cancelled == ["fixture-login"]
    async with page.expect_popup() as opened:
        await page.get_by_role("button", name="Use browser sign-in", exact=True).click()
    await expect(await opened.value).to_have_url("https://auth.example.test/browser")
    assert [a for a in page.actions if a["type"] == "signin-start"][-1]["p"]["method"] == "browser"
    await expect(page.get_by_role("button", name="Paste return URL")).to_be_visible()
    await audit(page, "signin-codex-browser-secondary", "Explicit secondary browser method opens its provider page; primary remains device flow")
    await page.get_by_role("button", name="Cancel sign-in").click()
    await (await opened.value).close()
    await page.keyboard.press("Escape")
    await expect(page.get_by_role("dialog")).to_have_count(0)
    await page.keyboard.press("Control+n")
    await expect(page.locator('[data-key="new:name"]')).to_be_focused()


async def test_duplicate_delete_and_local_model_display(live):
    page = live
    original = await create(page)
    await panel(page, "home")
    await page.get_by_role("button", name="Duplicate", exact=True).click()
    dialog = page.get_by_role("dialog", name="Duplicate Scout")
    await expect(dialog.get_by_label("New bot name")).to_have_value("Scout copy")
    await audit(page, "bot-duplicate", "Explicit duplicate creates a private copy")
    await dialog.get_by_role("button", name="Create", exact=True).click()
    await expect(dialog).to_have_count(0)
    assert len(page.setup.store.list()) == 2
    await panel(page, "engine")
    await page.locator('[data-key="engine:local"]').click()
    await panel(page, "home")
    await expect(page.locator('[data-key="home:engine"]')).to_contain_text("Local, fixture")
    await page.get_by_role("button", name="Delete bot", exact=True).click()
    dialog = page.get_by_role("dialog", name="Delete Scout copy?")
    await audit(page, "bot-delete-confirm", "Confirm deletes selected copy; original preserved")
    await dialog.get_by_role("button", name="Confirm", exact=True).click()
    await expect(dialog).to_have_count(0)
    assert [b.id for b in page.setup.store.list()] == [original.id]
    # Reload uses only this tab's token; saved state still comes from the host.
    await page.wait_for_load_state("networkidle")
    await page.reload()
    await expect(page.locator('[data-key="row:bot:' + original.id + '"]')).to_be_visible()


async def test_provider_default_effort_stays_unset_and_explicit_choice_persists(live):
    page = live
    bot = await create(page)
    await page.get_by_role("button", name="Settings", exact=True).click()
    await page.get_by_role("button", name="Models", exact=True).click()
    default = page.get_by_role("combobox", name="Claude thinking", exact=True)
    await expect(default).to_have_value("")
    await expect(default.locator('option:checked')).to_have_text("Provider default")
    await default.select_option("high")
    await eventually(lambda: page.setup.host.snapshot()["MODELS"]["claude"]["effort"] == "high")
    await default.select_option("")
    await eventually(lambda: page.setup.host.snapshot()["MODELS"]["claude"]["effort"] is None)
    assert [a for a in page.actions if a["type"] == "default-effort"][-1]["p"]["effort"] is None
    await page.keyboard.press("Escape")
    await panel(page, "engine")
    model_id = page.setup.host.snapshot()["MODELS"]["claude"]["choices"][0][0]
    await page.get_by_role("combobox", name="Model", exact=True).select_option(model_id)
    thinking = page.get_by_role("combobox", name="Thinking", exact=True)
    await expect(thinking).to_have_value("")
    page.push()
    await expect(thinking.locator('option:checked')).to_have_text("Provider default")
    await thinking.select_option("high")
    await eventually(lambda: page.setup.store.get(bot.id).effort == "high")
    await thinking.select_option("")
    await eventually(lambda: page.setup.store.get(bot.id).effort is None)
    await expect(thinking).to_have_value("")
    assert [a for a in page.actions if a["type"] == "bot-effort"][-1]["p"]["effort"] is None
    await page.screenshot(path="/tmp/dream-bots-provider-default.png")


async def test_grok_off_effort_is_explicit_and_kept_on_snapshot(live):
    page = live
    await page.get_by_role("button", name="Settings", exact=True).click()
    await page.get_by_role("button", name="Models", exact=True).click()
    await page.get_by_role("combobox", name="Grok model", exact=True).select_option("grok-4.3")
    thinking = page.get_by_role("combobox", name="Grok thinking", exact=True)
    await expect(thinking.locator('option[value="off"]')).to_have_text("Off")
    await thinking.select_option("off")
    await eventually(lambda: page.setup.host.snapshot()["MODELS"]["grok"]["effort"] == "off")
    page.push()
    await expect(thinking).to_have_value("off")
    assert [a for a in page.actions if a["type"] == "default-effort"][-1]["p"]["effort"] == "off"


@pytest.mark.parametrize("live", [{"heartbeatMs": 600}], indirect=True)
async def test_silent_socket_reconnects_heartbeat_frames_keep_alive_and_draft_survives(live):
    page = live
    await page.get_by_role("button", name="New bot", exact=True).first.click()
    draft = page.locator('[data-key="new:name"]')
    await draft.fill("Unsaved bot")
    initial = len(page.sockets)
    for kind in ["hello", "ping", "hello", "ping"]:
        page.sockets[-1].send(json.dumps({"kind": kind, "data": {}}))
        await asyncio.sleep(.25)
        assert len(page.sockets) == initial
    # Simulate a peer that never completes the close handshake: no onclose can rescue the page.
    await page.evaluate("WebSocket.prototype.close = function(){window.botsCloseCalls = (window.botsCloseCalls || 0) + 1;}")
    async with asyncio.timeout(5):
        while len(page.sockets) == initial:
            await asyncio.sleep(.02)
    await expect(draft).to_have_value("Unsaved bot")
    assert page.actions == []
    assert await page.evaluate("window.botsCloseCalls") >= 1


@pytest.mark.parametrize("failure", ["abort", "503", "delivered-nonjson"])
@pytest.mark.parametrize("kind", ["send", "create"])
async def test_transient_action_retry_reuses_nonce_and_delivers_once(live, failure, kind):
    page = live
    if kind == "send":
        bot = await create(page)
        await page.evaluate("DreamBots.act('panel-close')")
    page.action_failures[kind] = [failure]
    before = len([a for a in page.actions if a["type"] == kind])
    if kind == "send":
        text = page.get_by_role("textbox", name="Message Scout")
        await text.fill("Deliver once")
        await text.press("Enter")
        await expect(text).to_have_value("")
        delivered = [m for m in page.setup.host.messages(bot.id) if m.get("who") == "you" and m.get("text") == "Deliver once"]
        assert len(delivered) == 1
    else:
        await create(page)
        assert len(page.setup.store.list()) == 1
    attempts = [a for a in page.actions if a["type"] == kind][before:]
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert attempts[0]["p"]["nonce"]
    times = [at for action, at in page.action_times if action == kind][-2:]
    assert times[1] - times[0] >= .9  # the requested one-second retry delay, allowing clock precision


@pytest.mark.parametrize("kind", ["send", "create"])
async def test_two_transient_failures_keep_draft_without_further_retries(live, kind):
    page = live
    if kind == "send":
        await create(page)
        await page.evaluate("DreamBots.act('panel-close')")
        text = page.get_by_role("textbox", name="Message Scout")
    else:
        await page.get_by_role("button", name="New bot", exact=True).first.click()
        text = page.locator('[data-key="new:name"]')
    page.action_failures[kind] = ["503", "abort"]
    await text.fill("Keep this draft")
    if kind == "send":
        await text.press("Enter")
    else:
        await page.get_by_role("button", name="Create", exact=True).click()
    await expect(page.get_by_role("alert")).to_contain_text("Your draft is kept")
    await expect(text).to_have_value("Keep this draft")
    await asyncio.sleep(1.1)
    attempts = [a for a in page.actions if a["type"] == kind]
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert page.setup.fleet == []
    if kind == "create":
        assert page.setup.store.list() == []


@pytest.mark.parametrize("nonjson", [False, True])
async def test_four_hundred_rejection_is_not_retried(live, nonjson):
    page = live
    await create(page)
    await page.evaluate("DreamBots.act('panel-close')")
    if nonjson:
        page.action_failures["send"] = ["400-nonjson"]
    else:
        page.fail_action = "send"
    text = page.get_by_role("textbox", name="Message Scout")
    await text.fill("Rejected draft")
    await text.press("Enter")
    await expect(page.get_by_role("alert")).to_contain_text("Your draft is kept")
    await asyncio.sleep(1.1)
    await expect(text).to_have_value("Rejected draft")
    assert len([a for a in page.actions if a["type"] == "send"]) == 1


async def test_files_safe_previews_download_and_missing_file(live, tmp_path):
    page = live
    bot = await create(page)
    work = bot.home() / "work"
    work.mkdir(exist_ok=True)
    html = b"<script>window.unsafeFileExecuted = true</script><h1>Report</h1>"
    (work / "report.html").write_bytes(html)
    (work / "paper.pdf").write_bytes(b"%PDF-fixture")
    from PIL import Image
    Image.new("RGB", (2, 2), "white").save(work / "pixel.png")
    page.setup.store.add_file(bot, "source.txt", b"Source material")
    page.push()
    await panel(page, "files")
    await page.get_by_role("button", name="Preview source.txt", exact=True).click()
    source = page.get_by_role("dialog", name="source.txt", exact=True)
    await expect(source.locator("pre")).to_have_text("Source material")
    await audit(page, "reference-preview", "Plain-text reference preview; Escape closes")
    await source.press("Escape")
    await page.get_by_role("button", name="Browse outputs and references").click()
    listing = page.get_by_role("dialog", name="Bot files", exact=True)
    await listing.get_by_role("button", name="Preview report.html", exact=True).click()
    preview = page.get_by_role("dialog", name="report.html", exact=True)
    await expect(preview.locator("pre")).to_have_text(html.decode())
    await audit(page, "output-text-preview", "HTML shown as inert text; download bytes checked")
    assert not await page.evaluate("!!window.unsafeFileExecuted")
    assert await preview.locator("script,iframe,object,embed").count() == 0
    async with page.expect_download() as download:
        await preview.get_by_role("button", name="Download", exact=True).click()
    downloaded = await download.value
    assert downloaded.suggested_filename == "report.html"
    target = tmp_path / "downloaded.html"
    await downloaded.save_as(target)
    assert target.read_bytes() == html
    await preview.press("Escape")
    await listing.get_by_role("button", name="Preview pixel.png", exact=True).click()
    preview = page.get_by_role("dialog", name="pixel.png", exact=True)
    await expect(preview.locator("img")).to_have_attribute("src", re.compile("^blob:"))
    await audit(page, "output-image-preview", "Raster preview uses object URL; no HTML embed")
    await preview.press("Escape")
    await listing.get_by_role("button", name="Preview paper.pdf", exact=True).click()
    preview = page.get_by_role("dialog", name="paper.pdf", exact=True)
    await expect(preview).to_contain_text("This file has no preview")
    await audit(page, "output-unpreviewable", "PDF offers download without active embed")
    await preview.press("Escape")
    (work / "report.html").unlink()
    await listing.get_by_role("button", name="Preview report.html", exact=True).click()
    preview = page.get_by_role("dialog", name="report.html", exact=True)
    await expect(preview.get_by_role("alert")).to_be_visible()
    await audit(page, "file-missing-error", "Deleted file reports error with Retry preview")
    await preview.press("Escape")
    await audit(page, "file-browser", "Lists output and reference file metadata")
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.screenshot(path="/tmp/dream-bots-files-mobile.png")
    assert await listing.evaluate("n => n.scrollWidth <= n.clientWidth")


async def test_library_import_folder_and_existing_group_edit(live, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from dream.bots import resources
    page = live
    source = tmp_path / "installed-skill"
    source.mkdir()
    (source / "SKILL.md").write_text("# Research\nRead primary sources.")
    (source / "reference.txt").write_text("Supporting resource")
    skill = SimpleNamespace(name="Research", description="Trace primary sources", root=source, manifest=source / "SKILL.md")
    monkeypatch.setattr(resources, "_inventory", lambda: [skill])
    page.setup.host._library_cache = None
    opener = AsyncMock()
    monkeypatch.setattr(resources, "_launch_folder", opener)
    bot = await create(page)
    await panel(page, "skills")
    await page.get_by_role("button", name="Add from Dream's skills", exact=True).click()
    dialog = page.get_by_role("dialog", name="Add from Dream’s skills", exact=True)
    await expect(dialog).to_contain_text("Trace primary sources")
    await audit(page, "library-import", "Import copies skill bundle; rejected import keeps selection")
    page.fail_action = "library-skill-import"
    await dialog.get_by_role("button", name="Import skill").click()
    await expect(dialog.get_by_role("alert")).to_contain_text("Your entries are kept")
    assert not page.setup.host._skills(bot)
    page.fail_action = None
    await dialog.get_by_role("button", name="Import skill").click()
    await expect(dialog).to_have_count(0)
    imported = page.setup.host._skills(bot)[0]
    assert (bot.home() / "skills" / imported["id"] / "reference.txt").read_text() == "Supporting resource"
    await panel(page, "home")
    await page.get_by_role("button", name="Open folder", exact=True).click()
    await eventually(lambda: opener.await_count == 1)
    other = page.setup.store.create("Writer", "", "claude")
    third = page.setup.store.create("Editor", "", "claude")
    group = page.setup.host.create_group("Team", [bot.id, other.id])
    page.push()
    await page.evaluate("id => DreamBots.act('select', {kind:'group',id})", group)
    await panel(page, "home")
    await page.get_by_role("button", name="Edit group", exact=True).click()
    dialog = page.get_by_role("dialog", name="Group settings", exact=True)
    assert await dialog.get_by_label("Bots (select two or more)").evaluate("n => [...n.selectedOptions].map(o=>o.value)") == [b.id for b in page.setup.store.list() if b.id in [bot.id, other.id]]
    await audit(page, "group-edit", "Preselected members; failed save retains name and selection")
    await dialog.get_by_label("Name", exact=True).fill("Editors")
    await dialog.get_by_role("tab", name="Members", exact=True).click()
    await dialog.get_by_label("Bots (select two or more)").select_option([bot.id, third.id])
    page.fail_action = "group-save"
    await dialog.get_by_role("button", name="Save changes", exact=True).click()
    await expect(dialog.get_by_label("Name", exact=True)).to_have_value("Editors")
    await expect(dialog.get_by_role("alert")).to_contain_text("Your entries are kept")
    page.fail_action = None
    await dialog.get_by_role("button", name="Save changes", exact=True).click()
    await expect(dialog).to_have_count(0)
    saved = next(g for g in page.setup.host.snapshot()["groups"] if g["id"] == group)
    assert saved["name"] == "Editors"
    assert set(saved["members"]) == {bot.id, third.id}
    await page.screenshot(path="/tmp/dream-bots-group-edited.png")


# DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
@pytest.mark.parametrize("engine,label", [("claude", "Claude"), ("codex", "ChatGPT"), ("grok", "Grok")])
async def test_each_signin_click_opens_provider_and_keeps_controls(live, engine, label):
    page = live
    class Signin:
        async def start(self, provider, method=None):
            return {"login_id": "fixture-" + engine, "provider": provider, "mode": "device-code" if engine == "codex" else "auth-url", "user_code": "ABC-123" if engine == "codex" else None, "url": "https://auth.example.test/" + engine, "message": "Finish sign-in in your browser.", "state": "pending"}
        def status(self, login_id):
            return {"state": "pending", "message": "Finish sign-in in your browser."}
        async def cancel(self, login_id):
            pass
    page.setup.server.signin = Signin()
    page.setup.engines._cloud[engine]["signed"] = False
    page.push()
    await page.context.route("https://auth.example.test/**", lambda route: route.fulfill(body="Provider login fixture"))
    await page.get_by_role("button", name="Settings", exact=True).click()
    await page.get_by_role("button", name="Models", exact=True).click()
    async with page.expect_popup() as opened:
        await page.get_by_role("button", name="Sign in to " + label, exact=True).click()
    popup = await opened.value
    await expect(popup).to_have_url("https://auth.example.test/" + engine)
    await expect(page.get_by_role("link", name="Open sign-in page")).to_be_visible()
    if engine == "codex":
        await expect(page.get_by_text("Code: ABC-123", exact=True)).to_be_visible()
        await expect(page.get_by_role("button", name="Paste return URL")).to_have_count(0)
    else:
        await expect(page.get_by_role("button", name="Paste return URL")).to_be_visible()
    assert [a for a in page.actions if a["type"] == "signin-start"][-1]["p"]["method"] == ("device" if engine == "codex" else None)
    await audit(page, "signin-pending-" + engine, "Click opens intercepted provider page; cancel works")
    assert any(a["type"] == "signin-start" and a["p"]["engine"] == engine for a in page.actions)
    await page.get_by_role("button", name="Cancel sign-in").click()
    await popup.close()


def setup_proposal():
    return {"instructions": "Drafted instructions: keep facts separate from guesses.", "routines": [{"name": "Daily review", "instruction": "Review notes", "every": "day", "at": "09:00", "tz": "UTC", "on": False}], "skills": [{"name": "Research", "text": "Read primary sources.", "on": False}], "questions": []}


async def test_setup_new_bot_preview_then_individual_apply_edit_discard(live):
    page = live
    async def drafter(bot, request):
        assert request == "Research notes every day at 09:00 UTC"
        return setup_proposal()
    page.setup.host._setup_drafter = drafter
    await page.get_by_role("button", name="New bot", exact=True).first.click()
    await page.locator('[data-key="new:name"]').fill("Researcher")
    # Broad setup remains a separate compatibility API; Optimize instructions is tested in its dedicated journey.
    await page.evaluate("DreamBotsTransport.setupDraft(true)")
    dialog = page.get_by_role("dialog", name="Draft bot setup")
    await dialog.get_by_label("What should this bot do?").fill("Research notes every day at 09:00 UTC")
    await audit(page, "setup-request", "Creates preview job without creating a bot")
    await dialog.get_by_role("button", name="Draft setup", exact=True).click()
    await expect(dialog).to_have_count(0)
    assert page.setup.store.list() == []
    await expect(page.locator('[data-key="new:ins"]')).to_have_value(setup_proposal()["instructions"])
    await audit(page, "new-bot-setup-preview", "Owner edits proposed BOT.md before explicit Create")
    await page.locator('[data-key="new:ins"]').fill("Owner reviewed instructions")
    await page.locator('[data-key="new:create"]').click()
    await expect(page.locator('[data-key="ed:instructions"]')).to_have_value("Owner reviewed instructions")
    bot = page.setup.store.list()[0]
    await page.evaluate("DreamBots.act('panel-close')")
    routine = page.get_by_role("group", name="Draft routine", exact=True)
    skill = page.get_by_role("group", name="Draft skill", exact=True)
    assert not page.setup.host._skills(bot)
    await routine.get_by_role("button", name="Edit", exact=True).click()
    edit = page.get_by_role("dialog", name="Edit Draft routine")
    await audit(page, "setup-routine-edit", "Edits draft fields before Apply; resulting routine paused")
    await edit.get_by_label("Name", exact=True).fill("Owner review")
    await edit.get_by_role("button", name="Apply changes", exact=True).click()
    await expect(edit).to_have_count(0)
    await expect(routine).to_contain_text("Applied (paused)")
    await skill.get_by_role("button", name="Discard", exact=True).click()
    await expect(skill).to_contain_text("Discarded")
    assert not page.setup.host._skills(bot)
    from dream.bots.routines import Routines
    rows = Routines(bot.home()).list()
    assert len(rows) == 1 and rows[0].name == "Owner review" and not rows[0].on
    await audit(page, "setup-reviewed-cards", "Routine edited/applied paused; skill discarded")
    await page.screenshot(path="/tmp/dream-bots-setup-reviewed.png")


async def test_setup_existing_questions_failure_retention_and_cancel(live):
    page = live
    bot = await create(page)
    calls = []
    async def drafter(bot, request):
        calls.append(request)
        if len(calls) == 1:
            return {**setup_proposal(), "questions": [{"question": "Which sources?", "reason": "Scope changes the playbook."}]}
        if len(calls) == 2:
            raise ValueError("Fixture drafting failure")
        await asyncio.Event().wait()
    page.setup.host._setup_drafter = drafter
    await page.locator('[data-key="foot:setup"]').click()
    dialog = page.get_by_role("dialog", name="Draft bot setup")
    request = dialog.get_by_label("What should this bot do?")
    await request.fill("Research notes")
    primary = dialog.get_by_role("button", name="Draft setup", exact=True)
    await primary.hover()
    gold = await primary.evaluate("n=>getComputedStyle(n).backgroundColor")
    await dialog.get_by_role("button", name="Draft setup", exact=True).click()
    await expect(dialog.get_by_role("status")).to_contain_text("Which sources?")
    await dialog.get_by_role("button", name="Continue drafting", exact=True).hover()
    assert await dialog.get_by_role("button", name="Continue drafting", exact=True).evaluate("n=>getComputedStyle(n).backgroundColor") == gold
    await audit(page, "setup-question", "One material question at a time; no proposals applied")
    await expect(request).to_have_value("Research notes\n\nQuestion: Which sources?\nAnswer: ")
    assert not any(m["t"] == "setup" for m in page.setup.host.snapshot()["bots"][0]["messages"])
    await request.fill((await request.input_value()) + "Primary sources")
    await dialog.get_by_role("button", name="Continue drafting", exact=True).click()
    await expect(dialog.get_by_role("alert")).to_contain_text("Fixture drafting failure")
    await audit(page, "setup-error", "Failed job keeps request; retry and Escape cancel tested")
    await expect(request).to_have_value(calls[-1])
    await dialog.get_by_role("button", name="Continue drafting", exact=True).click()
    await eventually(lambda: len(calls) == 3)
    await dialog.press("Escape")
    await eventually(lambda: any(a["type"] == "setup-cancel" for a in page.actions))
    assert page.setup.store.read(bot, "instructions") == "Keep private notes and ask before commands."
    await page.locator('[data-key="foot:setup"]').click()
    await expect(page.get_by_role("dialog").get_by_label("What should this bot do?")).to_have_value(calls[-1])


@pytest.mark.parametrize("width", [360, 390, 700, 1024, 1440])
async def test_live_settings_and_details_fit_viewport(live, width, monkeypatch):
    page = live
    await page.set_viewport_size({"width": width, "height": 900})
    model_listing = page.setup.engines.models
    def long_models(*args, **kwargs):
        result = model_listing(*args, **kwargs)
        result["claude"]["choices"][0][1] = "Research and documentation model with an unusually detailed provider display name"
        return result
    monkeypatch.setattr(page.setup.engines, "models", long_models)
    bot = await create(page, "ResearchAndDocumentationAssistantWithALongUnbrokenName")
    await page.evaluate("DreamBots.act('panel-close')")
    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    models = page.get_by_role("dialog", name="Settings", exact=True)
    await expect(models).to_be_visible()
    for view in ["models", "apps", "general"]:
        await page.evaluate("view => DreamBots.act('prefs-page', {view})", view)
        assert await models.evaluate("n => n.scrollWidth <= n.clientWidth"), view
        over = await models.evaluate("""n => [...n.querySelectorAll('button,select,input')].filter(e => e.getClientRects().length).filter(e => {const r=e.getBoundingClientRect(); return r.left < -1 || r.right > innerWidth+1}).map(e=>e.textContent || e.getAttribute('aria-label'))""")
        assert not over, (width, view, over)
        if view == "models":
            await page.screenshot(path=f"/tmp/dream-bots-models-{width}.png")
            if width == 360:
                await audit(page, "long-model-name", "Long provider model labels remain readable at 360px", [("narrow", 360, 900)])
    await page.keyboard.press("Escape")
    for view in ["home", "engine", "permission", "apps", "files", "skills", "routines", "instructions", "memory", "picture"]:
        await panel(page, view)
        box = page.locator('.bt-panel')
        assert await box.evaluate("n => n.scrollWidth <= n.clientWidth"), (width, view)
    await page.screenshot(path=f"/tmp/dream-bots-details-{width}.png")
    await panel(page, "instructions")
    await page.locator('[data-key="ed:instructions"]').fill("A retained owner draft")
    page.fail_action = "save"
    page.failure_message = "Unable to save because the connection to this workspace was interrupted. " + "Please check your connection and try again. " * 5
    await page.get_by_role("button", name="Save changes", exact=True).click()
    alert = page.locator('.bt-live-error')
    await expect(alert).to_be_visible()
    assert await alert.evaluate("n => n.scrollWidth <= n.clientWidth")
    await expect(page.locator('[data-key="ed:instructions"]')).to_have_value("A retained owner draft")
    await page.screenshot(path=f"/tmp/dream-bots-error-{width}.png")
    if width == 360:
        await audit(page, "retained-draft-long-error", "Long failed-save error wraps and retains editable draft", [("narrow", 360, 900)])



async def test_apps_add_toggle_source_review_and_stale_approval(live, monkeypatch, tmp_path):
    from dream import config, extensions
    from dream.bots import apps
    page = live
    root = tmp_path / "app-config"
    root.mkdir()
    plugins = root / "plugins"
    plugin = plugins / "fixture-tools"
    (plugin / "tools").mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: fixture-tools\ndescription: Fixture reviewed tool collection\nenabled: false\n")
    module = plugin / "tools" / "sample.py"
    module.write_text("raise AssertionError('UI review must never import this source')\n")
    monkeypatch.setattr(config, "PLUGINS_DIR", plugins)
    monkeypatch.setattr(config, "MCP_CONFIG_PATH", root / "mcp.json")
    monkeypatch.setenv("DREAM_EXTENSION_SETTINGS", str(root / "extensions.json"))
    page.setup.host._apps = lambda: {**apps.listing(), "skills": 0}
    page.setup.host._apps_cache = None
    page.push()
    await page.get_by_role("button", name="Settings", exact=True).click()
    await page.get_by_role("button", name="Apps", exact=True).click()
    await expect(page.get_by_text("No saved connections yet. Add an MCP server below, or read a setup guide.", exact=True)).to_be_visible()
    await page.get_by_role("button", name="Add an MCP server", exact=True).click()
    dialog = page.get_by_role("dialog", name="Add an MCP server", exact=True)
    await dialog.get_by_label("Server ID", exact=True).fill("fixture-server")
    await dialog.get_by_label("Endpoint URL").fill("https://mcp.example.test/server")
    await audit(page, "server-add-dialog", "Saves HTTPS MCP server configuration disabled without connecting")
    await dialog.get_by_role("button", name="Add server", exact=True).click()
    await expect(dialog).to_have_count(0)
    switch = page.get_by_role("switch", name="fixture-server", exact=True)
    await expect(switch).to_have_attribute("aria-checked", "false")
    await switch.click()
    await expect(switch).to_have_attribute("aria-checked", "true")
    assert json.loads((root / "mcp.json").read_text())["servers"][0]["url"] == "https://mcp.example.test/server"
    await page.get_by_role("button", name="Review fixture-tools", exact=True).click()
    review = page.get_by_role("dialog", name="Review fixture-tools", exact=True)
    await review.locator("summary").click()
    await expect(review.locator("pre")).to_have_text(module.read_text())
    await audit(page, "plugin-source-review", "Exact source shown without importing Python; hash checked on approval")
    module.write_text("raise AssertionError('changed source must require another review')\n")
    await review.get_by_role("button", name="Approve and enable", exact=True).click()
    await expect(review.get_by_role("alert")).to_contain_text("Approval failed")
    await audit(page, "plugin-source-changed", "Changed source rejects approval and retains dialog")
    assert not extensions.is_enabled("plugin:fixture-tools", False)
    await review.get_by_role("button", name="Close", exact=True).click()
    await page.get_by_role("button", name="Review fixture-tools", exact=True).click()
    review = page.get_by_role("dialog", name="Review fixture-tools", exact=True)
    await review.get_by_role("button", name="Approve and enable", exact=True).click()
    await expect(review).to_have_count(0)
    plugin_switch = page.get_by_role("switch", name="fixture-tools", exact=True)
    await expect(plugin_switch).to_have_attribute("aria-checked", "true")
    await plugin_switch.click()
    await expect(plugin_switch).to_have_attribute("aria-checked", "false")
    assert not page.setup.fleet  # reviewing and configuring apps never starts a model or MCP process
    await audit(page, "apps-configured", "Server added disabled, explicitly enabled; reviewed plugin enabled then disabled")
    await page.screenshot(path="/tmp/dream-bots-app-settings.png")


async def test_all_live_pages_and_creation_dialogs(live):
    page = live
    bot = await create(page)
    other = page.setup.store.create("Writer", "Write a concise review.", "codex")
    select = {"kind": "bot", "id": bot.id}
    skill = await page.setup.host.act({"type": "skill-new", "sel": select, "p": {"name": "Research", "text": "Read primary sources."}})
    routine = await page.setup.host.act({"type": "routine-new", "sel": select, "p": {"routine": setup_proposal()["routines"][0]}})
    page.setup.store.add_file(bot, "brief.txt", b"Reference source")
    page.push()
    for view in ["home", "engine", "instructions", "memory", "files", "skills", "routines", "permission", "apps", "picture"]:
        await panel(page, view)
        await audit(page, "bot-" + view, "Live host state; associated save/toggle/form actions covered by integration journeys")
    for view, item in [("skill", page.setup.host._skills(bot)[0]["id"]), ("routine", routine["id"])]:
        await page.evaluate("p=>DreamBots.act('panel',p)", {"view": view, "item": item})
        await audit(page, "bot-" + view, "Saved item editor with explicit Save changes")
    await panel(page, "home")
    await page.get_by_role("switch", name="Notify me when it finishes or needs me").click()
    await eventually(lambda: not page.setup.store.get(bot.id).notify)
    await panel(page, "memory")
    await page.get_by_role("switch", name="Can save memories", exact=True).click()
    await eventually(lambda: page.setup.store.get(bot.id).can_save)
    await panel(page, "picture")
    await page.get_by_role("radio", name="Echo cloud", exact=True).click()
    await eventually(lambda: page.setup.store.get(bot.id).picture == "echo")
    for kind in ["skill", "routine", "group"]:
        if kind != "group":
            await panel(page, "skills" if kind == "skill" else "routines")
        await page.get_by_role("button", name="New " + kind, exact=True).click()
        await audit(page, "new-" + kind + "-dialog", "Required fields and create behavior covered by creation journey; Cancel closes")
        await page.get_by_role("dialog").get_by_role("button", name="Cancel", exact=True).click()
    await page.get_by_role("button", name="New bot", exact=True).first.click()
    await audit(page, "bot-new", "Name required; explicit Create or Cancel")
    await page.evaluate("DreamBots.act('panel-close')")
    await audit(page, "bot-chat", "Send/queued messages/stop/reconnect tested against in-process fake Engine")
    for view in ["general", "models", "apps"]:
        await page.evaluate("view=>DreamBots.act('prefs',{view})", view)
        await audit(page, "settings-" + view, "Actual Settings page; respective state changes verified in live tests")
        if view == "general":
            await page.get_by_role("radio", name="Rings", exact=True).click()
            await expect(page.get_by_role("radio", name="Rings", exact=True)).to_have_attribute("aria-checked", "true")
        await page.keyboard.press("Escape")
    group = page.setup.host.create_group("Editorial team", [bot.id, other.id])
    page.push()
    await page.evaluate("id=>DreamBots.act('select',{kind:'group',id})", group)
    await audit(page, "group-chat", "Shared group conversation; multi-member send/stop covered by group journey")
    await panel(page, "home")
    await audit(page, "group-details", "Member links; edit name/members and delete actions")
    await page.get_by_role("button", name="Delete group", exact=True).click()
    await audit(page, "group-delete-confirm", "Confirmation deletes only selected group")
    await page.get_by_role("dialog").get_by_role("button", name="Confirm", exact=True).click()
    assert not page.setup.host.snapshot()["groups"]


async def test_signin_error_manual_submit_and_done(live):
    page = live
    class Signin:
        state = "pending"
        submitted = []
        async def start(self, provider, method=None):
            return {"login_id": "fixture-login", "provider": provider, "mode": "auth-url", "url": "https://auth.example.test/login", "message": "Finish sign-in in your browser.", "state": "pending"}
        def status(self, login_id):
            return {"state": self.state, "message": "Signed in." if self.state == "connected" else "Waiting for return URL"}
        async def submit(self, login_id, text):
            self.submitted.append(text)
        async def cancel(self, login_id):
            pass
    service = page.setup.server.signin = Signin()
    page.setup.engines._sign_in = lambda engine: {"signed": service.state == "connected" if engine == "claude" else True, "account": "Fixture account"}
    page.setup.engines._cloud["claude"]["signed"] = False
    page.push()
    await page.context.route("https://auth.example.test/**", lambda route: route.fulfill(body="Provider login fixture"))
    await page.get_by_role("button", name="Settings", exact=True).click()
    await page.get_by_role("button", name="Models", exact=True).click()
    page.fail_action = "signin-start"
    await page.get_by_role("button", name="Sign in to Claude", exact=True).click()
    await expect(page.locator('.bt-live-error')).to_contain_text("Fixture rejected")
    await audit(page, "signin-start-error", "Failed start closes reserved popup and leaves sign-in available")
    assert len(page.context.pages) == 1
    page.fail_action = None
    async with page.expect_popup() as opened:
        await page.get_by_role("button", name="Sign in to Claude", exact=True).click()
    popup = await opened.value
    await page.get_by_role("button", name="Paste return URL", exact=True).click()
    dialog = page.get_by_role("dialog", name="Finish Claude sign-in")
    await dialog.get_by_label("Return URL or code").fill("fixture-code")
    await audit(page, "signin-submit-return", "Explicit submit passes return code to isolated sign-in service")
    await dialog.get_by_role("button", name="Submit", exact=True).click()
    await expect(dialog).to_have_count(0)
    assert service.submitted == ["fixture-code"]
    service.state = "connected"
    await expect(page.get_by_text("Signed in.", exact=True)).to_be_visible()
    await expect(page.get_by_role("button", name="Sign out of Claude", exact=True)).to_be_visible()
    await audit(page, "signin-done", "Polling reports completed sign-in and refreshes readiness")
    await popup.close()


async def test_version_restore_draft_and_active_engine_switch(live):
    page = live
    bot = await create(page)
    for field in ["instructions", "memory"]:
        await panel(page, field)
        editor = page.locator('[data-key="ed:' + field + '"]')
        original = await editor.input_value()
        await editor.fill("Owner reviewed " + field)
        await page.get_by_role("button", name="Save changes", exact=True).click()
        await eventually(lambda: page.setup.store.read(bot, field) == "Owner reviewed " + field)
        await page.locator('[data-key="ed:versions"]').click()
        await expect(page.locator('[data-key="ed:restore:0"]')).to_be_visible()
        await audit(page, field + "-versions", "Earlier version expands; Restore fills a draft without changing saved content")
        await page.locator('[data-key="ed:restore:0"]').click()
        await expect(editor).to_have_value(original)
        assert page.setup.store.read(bot, field) == "Owner reviewed " + field
        await page.get_by_role("button", name="Discard changes", exact=True).click()
    await page.evaluate("DreamBots.act('panel-close')")
    await page.get_by_role("textbox", name="Message Scout").fill("Keep working until stopped")
    await page.get_by_role("button", name="Send", exact=True).click()
    await eventually(lambda: bool(page.setup.fleet and page.setup.fleet[0].prompts))
    await panel(page, "engine")
    await page.locator('[data-key="engine:local"]').click()
    await expect(page.get_by_role("group", name="Confirm engine switch")).to_be_visible()
    await audit(page, "active-engine-confirm", "Switch confirmation stops active work and changes the saved engine only after owner confirmation")
    assert page.setup.store.get(bot.id).engine == "claude"
    await page.locator('[data-key="engine:confirm"]').click()
    await eventually(lambda: page.setup.store.get(bot.id).engine == "local")
    await expect(page.get_by_role("group", name="Confirm engine switch")).to_have_count(0)
