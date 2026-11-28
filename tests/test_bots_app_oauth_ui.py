"""Private ASGI/Chromium OAuth owner journeys. No provider, credentials or browser login.

The deterministic controller fixture tests the saved UI, not OAuth transport health.
"""
import asyncio
import copy
from types import SimpleNamespace

import pytest
from playwright.async_api import expect

from test_bots_host import setup, eventually  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser  # noqa: F401


@pytest.fixture
async def oauth(live):
    page = live
    row = dict(id="alpha", name="alpha", connection_id="fixture-alpha", revision="rev-1",
               about="HTTP MCP · resource.example.test", transport="http", on=False,
               configured=False, state="off", parent=None, editable=True, deletable=True,
               auth="none", credential_configured=False)
    f = SimpleNamespace(page=page, rows=[row], received=[], current=None, status_override=None,
                        hold=asyncio.Event(), held=False, hold_start=False, hold_write=False,
                        cancel_state="cancelled", discoveries=0, start_override=None,
                        discovery=dict(resource_host="resource.example.test", authorization_host="auth.example.test",
                                       scopes=["tools:read", "profile"], issuer_choices=[], requires_issuer_choice=False,
                                       registration=dict(client_id_entry=True, dynamic_advertised=False, cimd_configured=False)))
    page.setup.host._apps = lambda: {"servers": f.rows, "plugins": [], "skills": 0}
    original = page.setup.server.on_act
    def push():
        page.setup.host._apps_cache = None
        page.push()
    f.push = push
    async def act(body):
        kind, p = body["type"], body.get("p", {})
        f.received.append(copy.deepcopy(body))
        if kind == "hold-action":
            f.held = True
            await f.hold.wait()
            return {}
        if kind == "server-oauth-current":
            return f.current or dict(state="idle", authorization_url=None, connection_id="alpha", revision="rev-1")
        if kind == "server-oauth-discover":
            f.discoveries += 1
            return copy.deepcopy(f.discovery)
        if kind == "server-oauth-start":
            f.current = dict(id="attempt-1", connection_id="alpha", revision="rev-1", state="authorizing",
                             message="Waiting for browser authorization.", expires_in=600,
                             authorization_url="https://auth.example.test:8443/authorize?state=fixture",
                             authorization_host="auth.example.test", resource_host="resource.example.test", scopes=["tools:read"])
            if f.start_override:
                f.current.update(f.start_override)
            if f.hold_start:
                f.held = True
                await f.hold.wait()
            return f.current
        if kind == "server-oauth-status":
            return f.status_override or f.current
        if kind == "server-oauth-cancel":
            f.current = dict(f.current, state=f.cancel_state, authorization_url=None,
                             message="Cleanup needs retry." if f.cancel_state == "cleanup-required" else "Authorization cancelled.")
            return f.current
        if kind == "server-oauth-cleanup":
            return {"message": "Known retired credentials cleaned up."}
        if kind == "server-oauth-disconnect":
            row.update(auth="none", credential_configured=False, revision="rev-2")
            push()
            return {"message": "Authorization removed. Connection remains off."}
        return await original(body)
    page.setup.server.on_act = act
    await page.evaluate("""() => {
      window.oauthWindows=[];
      window.open=()=>{const w={closed:false,opener:window,location:{replace:u=>w.url=u},close:()=>w.closed=true};oauthWindows.push(w);return w;};
    }""")
    push()
    await page.evaluate("DreamBots.act('prefs', {view:'apps'})")
    try:
        yield f
    finally:
        f.hold.set()
        page.setup.server.on_act = original


async def open_signin(f):
    await f.page.get_by_role("button", name="Sign in to alpha", exact=True).click()
    return f.page.get_by_role("dialog", name="Sign in to alpha", exact=True)


async def start(f, dialog):
    await dialog.get_by_label("Public client ID", exact=True).fill("fixture-client")
    await dialog.get_by_role("button", name="Start authorization", exact=True).click()
    await expect(dialog.get_by_role("status")).to_contain_text("Waiting")


async def test_disclosure_explicit_start_and_browser_handoff(oauth):
    f = oauth
    dialog = await open_signin(f)
    await expect(dialog).to_contain_text("resource.example.test")
    await expect(dialog).to_contain_text("auth.example.test")
    await expect(dialog).to_contain_text("tools:read")
    assert not any(a["type"] == "server-oauth-start" for a in f.received)
    await start(f, dialog)
    assert await f.page.evaluate("oauthWindows[0].url") == "https://auth.example.test:8443/authorize?state=fixture"
    assert await f.page.evaluate("oauthWindows[0].opener === null")
    payload = next(a["p"] for a in f.received if a["type"] == "server-oauth-start")
    assert payload == dict(id="alpha", expected_revision="rev-1", client_id="fixture-client", registration="preregistered")
    await expect(f.page.get_by_role("switch", name="alpha", exact=True)).to_have_attribute("aria-checked", "false")


async def test_only_eligible_connections_offer_signin(oauth):
    f = oauth
    base = f.rows[0]
    f.rows.extend([dict(base, id="manual", name="manual", auth="keyring", credential_configured=True),
                   dict(base, id="local", name="local", transport="stdio"),
                   dict(base, id="child", name="child", parent="plugin"),
                   dict(base, id="saved", name="saved", auth="oauth", credential_configured=True)])
    f.push()
    await expect(f.page.get_by_role("button", name="Sign in to alpha", exact=True)).to_be_visible()
    for name in ("manual", "local", "child", "saved"):
        await expect(f.page.get_by_role("button", name=f"Sign in to {name}", exact=True)).to_have_count(0)
    await expect(f.page.get_by_role("button", name="Disconnect saved", exact=True)).to_be_visible()
    await expect(f.page.get_by_text("Remove manual authentication in Edit before using browser sign-in.")).to_be_visible()


async def test_issuer_choice_requires_rediscovery_and_explicit_dynamic(oauth):
    f = oauth
    f.discovery.update(requires_issuer_choice=True, authorization_host=None,
                       issuer_choices=[dict(id="issuer-a", host="auth.example.test"), dict(id="issuer-b", host="other.example.test")])
    d = await open_signin(f)
    await expect(d.get_by_role("button", name="Start authorization", exact=True)).to_have_count(0)
    await d.get_by_label("Authorization service", exact=True).select_option("issuer-a")
    f.discovery.update(requires_issuer_choice=False, authorization_host="auth.example.test")
    f.discovery["registration"]["dynamic_advertised"] = True
    await d.get_by_role("button", name="Review selected service", exact=True).click()
    await expect(d.get_by_label("Register a new client with this service")).not_to_be_checked()
    await expect(d.get_by_role("button", name="Start authorization", exact=True)).to_be_disabled()
    await d.get_by_label("Register a new client with this service").check()
    await d.get_by_role("button", name="Start authorization", exact=True).click()
    await expect(d.get_by_role("status")).to_contain_text("Waiting")
    discoveries = [a["p"] for a in f.received if a["type"] == "server-oauth-discover"]
    assert discoveries == [dict(id="alpha", expected_revision="rev-1"), dict(id="alpha", expected_revision="rev-1", issuer_id="issuer-a")]
    assert next(a["p"] for a in f.received if a["type"] == "server-oauth-start") == dict(id="alpha", expected_revision="rev-1", issuer_id="issuer-a", registration="dynamic")


async def test_browser_is_reserved_before_start_returns_and_close_cancels(oauth):
    f = oauth
    f.hold_start = True
    d = await open_signin(f)
    await d.get_by_label("Public client ID", exact=True).fill("fixture-client")
    await d.get_by_role("button", name="Start authorization", exact=True).click()
    await eventually(lambda: f.held)
    assert await f.page.evaluate("oauthWindows.length") == 1
    assert await f.page.evaluate("oauthWindows[0].url || null") is None
    await d.get_by_role("button", name="Close", exact=True).click()
    f.hold.set()
    await eventually(lambda: any(a["type"] == "server-oauth-cancel" for a in f.received))
    assert await f.page.evaluate("oauthWindows[0].closed")
    assert await f.page.evaluate("oauthWindows[0].url || null") is None
    assert len([a for a in f.received if a["type"] == "server-oauth-start"]) == 1


async def test_lost_start_response_recovers_same_attempt_without_replay(oauth):
    f = oauth
    f.page.action_failures["server-oauth-start"] = ["delivered-nonjson"]
    d = await open_signin(f)
    await start(f, d)
    await expect(d.get_by_role("link", name="Open authorization page", exact=True)).to_have_attribute("href", "https://auth.example.test:8443/authorize?state=fixture")
    assert len([a for a in f.received if a["type"] == "server-oauth-start"]) == 1
    assert len([a for a in f.received if a["type"] == "server-oauth-current"]) == 2


async def test_existing_attempt_is_recovered_without_discovery_or_start(oauth):
    f = oauth
    f.current = dict(id="existing", connection_id="alpha", revision="rev-1", state="authorizing",
                     authorization_url="https://auth.example.test/login", authorization_host="auth.example.test", message="Waiting for authorization.")
    d = await open_signin(f)
    await expect(d.get_by_role("link", name="Open authorization page", exact=True)).to_be_visible()
    assert not any(a["type"] in ("server-oauth-start", "server-oauth-discover") for a in f.received)
    assert await f.page.evaluate("oauthWindows.length") == 0


async def test_failed_current_blocks_new_start_until_manual_retry(oauth):
    f = oauth
    f.page.fail_action = "server-oauth-current"
    d = await open_signin(f)
    await expect(d.get_by_role("alert")).to_contain_text("Could not recover")
    await expect(d.get_by_role("button", name="Start authorization", exact=True)).to_have_count(0)
    f.page.fail_action = None
    await d.get_by_role("button", name="Refresh authorization status", exact=True).click()
    await expect(d.get_by_label("Public client ID", exact=True)).to_be_visible()
    assert not any(a["type"] == "server-oauth-start" for a in f.received)


@pytest.mark.parametrize("width", [320, 390, 720, 1440])
async def test_blocked_browser_keyboard_and_rendering(oauth, width):
    f = oauth
    await f.page.set_viewport_size(dict(width=width, height=900))
    await f.page.evaluate("window.open=()=>null")
    opener = f.page.get_by_role("button", name="Sign in to alpha", exact=True)
    await opener.focus()
    await opener.press("Enter")
    d = f.page.get_by_role("dialog", name="Sign in to alpha", exact=True)
    await start(f, d)
    link = d.get_by_role("link", name="Open authorization page", exact=True)
    await expect(link).to_be_visible()
    await link.focus()
    await link.press("Shift+Tab")
    await expect(d.get_by_role("button", name="Close", exact=True)).to_be_focused()
    await d.get_by_role("button", name="Close", exact=True).press("Tab")
    await expect(link).to_be_focused()
    await f.page.screenshot(path=f"/tmp/dream309d2d-oauth-{width}.png")
    assert await d.evaluate("n=>n.scrollWidth<=n.clientWidth+1")
    assert await f.page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    await d.press("Escape")
    await expect(d).to_have_count(0)
    await expect(opener).to_be_focused()
    await eventually(lambda: any(a["type"] == "server-oauth-cancel" for a in f.received))


async def test_cleanup_required_survives_close_and_retry_on_reopen(oauth):
    f = oauth
    f.cancel_state = "cleanup-required"
    d = await open_signin(f)
    await start(f, d)
    await d.get_by_role("button", name="Close", exact=True).click()
    await expect(f.page.get_by_text("Authorization: cleanup-required", exact=False)).to_be_visible()
    assert f.current["state"] == "cleanup-required"
    cancel_count = len([a for a in f.received if a["type"] == "server-oauth-cancel"])
    d = await open_signin(f)
    await expect(d.get_by_role("button", name="Retry cancellation", exact=True)).to_be_visible()
    assert len([a for a in f.received if a["type"] == "server-oauth-cancel"]) == cancel_count
    f.cancel_state = "cancelled"
    await d.get_by_role("button", name="Retry cancellation", exact=True).click()
    await expect(d.get_by_role("status")).to_contain_text("cancelled")
    await f.page.screenshot(path="/tmp/dream309d2d-oauth-cancelled.png")
    assert len([a for a in f.received if a["type"] == "server-oauth-start"]) == 1


async def test_poll_and_cancel_bypass_held_global_write(oauth):
    f = oauth
    d = await open_signin(f)
    await start(f, d)
    await f.page.evaluate("void DreamBotsTransport.dispatch('hold-action', {})")
    await eventually(lambda: f.held)
    await eventually(lambda: any(a["type"] == "server-oauth-status" for a in f.received))
    await d.get_by_role("button", name="Cancel authorization", exact=True).click()
    await expect(d.get_by_role("status")).to_contain_text("cancelled")
    assert not f.hold.is_set()


@pytest.mark.parametrize("change", [dict(id="another-attempt"), dict(revision="replaced"), dict(connection_id="another-server")])
async def test_poll_rejects_mismatched_identity(oauth, change):
    f = oauth
    d = await open_signin(f)
    await start(f, d)
    f.status_override = dict(f.current, **change)
    await expect(d.get_by_role("alert")).to_contain_text("does not match", timeout=5000)
    await d.get_by_role("button", name="Cancel authorization", exact=True).click()
    await expect(d.get_by_role("status")).to_contain_text("cancelled")
    assert next(a["p"] for a in f.received if a["type"] == "server-oauth-cancel") == dict(attempt_id="attempt-1")


async def test_cancel_failure_retained_and_manual_retry(oauth):
    f = oauth
    d = await open_signin(f)
    await start(f, d)
    f.page.fail_action = "server-oauth-cancel"
    await d.get_by_role("button", name="Cancel authorization", exact=True).click()
    await expect(d.get_by_role("alert")).to_contain_text("Could not confirm cancellation")
    await expect(d.get_by_role("link", name="Open authorization page", exact=True)).to_have_count(0)
    await f.page.screenshot(path="/tmp/dream309d2d-oauth-cancel-error.png")
    f.page.fail_action = None
    await d.get_by_role("button", name="Retry cancellation", exact=True).click()
    await expect(d.get_by_role("status")).to_contain_text("cancelled")


async def test_disconnect_and_retired_cleanup_never_enable_connection(oauth):
    f = oauth
    f.rows[0].update(auth="oauth", credential_configured=True)
    f.push()
    await f.page.get_by_role("button", name="Disconnect alpha", exact=True).click()
    d = f.page.get_by_role("dialog", name="Disconnect alpha", exact=True)
    f.page.fail_action = "server-oauth-disconnect"
    await d.get_by_role("button", name="Disconnect authorization", exact=True).click()
    await expect(d.get_by_role("alert")).to_contain_text("Fixture rejected")
    f.page.fail_action = None
    await d.get_by_role("button", name="Disconnect authorization", exact=True).click()
    await expect(d).to_have_count(0)
    await expect(f.page.get_by_role("switch", name="alpha", exact=True)).to_have_attribute("aria-checked", "false")
    await f.page.get_by_role("button", name="Retry credential cleanup", exact=True).click()
    await eventually(lambda: any(a["type"] == "server-oauth-cleanup" for a in f.received))
    assert not any(a["type"] in ("server-toggle", "app-toggle") for a in f.received)


@pytest.mark.parametrize("override", [
    {"authorization_url": "http://auth.example.test/authorize"},
    {"authorization_url": "https://user:password@auth.example.test/authorize"},
    {"authorization_url": "https://auth.example.test/authorize#fragment"},
    {"authorization_url": "https://different.example.test/authorize"},
    {"authorization_url": "https://different.example.test/authorize", "authorization_host": "different.example.test"},
])
async def test_invalid_authorization_link_never_navigates_and_remains_cancellable(oauth, override):
    f = oauth
    f.start_override = override
    d = await open_signin(f)
    await d.get_by_label("Public client ID", exact=True).fill("fixture-client")
    await d.get_by_role("button", name="Start authorization", exact=True).click()
    await expect(d.get_by_role("alert")).to_contain_text("authorization link is invalid")
    assert await f.page.evaluate("oauthWindows[0].url || null") is None
    await expect(d.get_by_role("link", name="Open authorization page", exact=True)).to_have_count(0)
    await d.get_by_role("button", name="Cancel authorization", exact=True).click()
    await expect(d.get_by_role("status")).to_contain_text("cancelled")


async def test_failed_cancel_is_not_replayed_by_background_poll(oauth):
    f = oauth
    d = await open_signin(f)
    await start(f, d)
    f.page.fail_action = "server-oauth-cancel"
    await d.get_by_role("button", name="Cancel authorization", exact=True).click()
    await expect(d.get_by_role("alert")).to_contain_text("Could not confirm cancellation")
    await eventually(lambda: len([a for a in f.page.actions if a["type"] == "server-oauth-status"]) >= 2)
    assert len([a for a in f.page.actions if a["type"] == "server-oauth-cancel"]) == 1


async def test_connection_replacement_cancels_original_and_retains_cleanup(oauth):
    f = oauth
    f.cancel_state = "cleanup-required"
    d = await open_signin(f)
    await start(f, d)
    f.rows[0]["revision"] = "rev-replacement"
    f.push()
    await eventually(lambda: any(a["type"] == "server-oauth-cancel" for a in f.received))
    await expect(d.get_by_role("status")).to_contain_text("Cleanup")
    await d.get_by_role("button", name="Close", exact=True).click()
    await expect(f.page.get_by_role("button", name="Review previous authorization for alpha", exact=True)).to_be_visible()
    await f.page.get_by_role("button", name="Review previous authorization for alpha", exact=True).click()
    d = f.page.get_by_role("dialog", name="Sign in to alpha", exact=True)
    f.cancel_state = "cancelled"
    await d.get_by_role("button", name="Retry cancellation", exact=True).click()
    await expect(d.get_by_role("status")).to_contain_text("cancelled")
    assert all(a["p"] == {"attempt_id": "attempt-1"} for a in f.received if a["type"] == "server-oauth-cancel")


async def test_connected_status_does_not_claim_service_health_or_enable(oauth):
    f = oauth
    d = await open_signin(f)
    await start(f, d)
    f.current = dict(f.current, state="connected", authorization_url=None, message="Authorization saved.")
    f.rows[0].update(auth="oauth", credential_configured=True, revision="rev-connected")
    f.push()
    await expect(d.get_by_role("status")).to_contain_text("Authorization saved")
    await expect(d.get_by_role("link", name="Open authorization page", exact=True)).to_have_count(0)
    await expect(d.get_by_role("button", name="Start authorization", exact=True)).to_have_count(0)
    await d.get_by_role("button", name="Close", exact=True).click()
    await expect(f.page.get_by_text("Saved app authorization. Service access has not been checked.")).to_be_visible()
    await expect(f.page.get_by_role("switch", name="alpha", exact=True)).to_have_attribute("aria-checked", "false")
    assert not any(a["type"] in ("server-toggle", "app-toggle") for a in f.received)


async def test_discovering_start_keeps_reserved_browser_for_later_authorizing_status(oauth):
    f = oauth
    f.start_override = dict(state="discovering", message="Preparing authorization.", authorization_url=None)
    d = await open_signin(f)
    await d.get_by_label("Public client ID", exact=True).fill("fixture-client")
    await d.get_by_role("button", name="Start authorization", exact=True).click()
    await expect(d.get_by_role("status")).to_contain_text("Preparing")
    assert not await f.page.evaluate("oauthWindows[0].closed")
    assert await f.page.evaluate("oauthWindows[0].url || null") is None
    f.current.update(state="authorizing", message="Waiting for browser authorization.", authorization_url="https://auth.example.test/authorize?state=later")
    await expect(d.get_by_role("status")).to_contain_text("Waiting")
    assert await f.page.evaluate("oauthWindows[0].url") == "https://auth.example.test/authorize?state=later"
    assert len([a for a in f.received if a["type"] == "server-oauth-start"]) == 1


async def test_discovery_failure_keeps_explicit_retry_and_no_start(oauth):
    f = oauth
    f.page.fail_action = "server-oauth-discover"
    d = await open_signin(f)
    await expect(d.get_by_role("alert")).to_contain_text("Fixture rejected")
    await expect(d.get_by_role("button", name="Start authorization", exact=True)).to_have_count(0)
    f.page.fail_action = None
    await d.get_by_role("button", name="Refresh authorization status", exact=True).click()
    await expect(d.get_by_label("Public client ID", exact=True)).to_be_visible()
    for width in [1440, 390]:
        await f.page.set_viewport_size(dict(width=width, height=900))
        await f.page.screenshot(path=f"/tmp/dream309d2d-oauth-disclosure-{width}.png")
        assert await d.evaluate("n=>n.scrollWidth<=n.clientWidth+1")
    assert not any(a["type"] == "server-oauth-start" for a in f.received)


async def test_browser_navigation_failure_keeps_same_attempt_link(oauth):
    f = oauth
    await f.page.evaluate("window.open=()=>({closed:false,opener:window,location:{replace:()=>{throw Error('blocked')}},close:()=>{}})")
    d = await open_signin(f)
    await start(f, d)
    await expect(d.get_by_role("alert")).to_contain_text("browser could not be opened")
    await expect(d.get_by_role("link", name="Open authorization page", exact=True)).to_be_visible()
    assert len([a for a in f.received if a["type"] == "server-oauth-start"]) == 1


async def test_connected_session_cleanup_warning_remains_visible_without_reauthorization(oauth):
    f = oauth
    d = await open_signin(f)
    await start(f, d)
    warning = "Authorization was saved, but some previous app sessions are still closing."
    f.current = dict(f.current, state="connected", authorization_url=None, message="Authorization saved.",
                     connection_cleanup_pending=True, cleanup_warning=warning)
    f.rows[0].update(auth="oauth", credential_configured=True, revision="rev-connected")
    f.push()
    await expect(d).to_contain_text(warning)
    await expect(d.get_by_role("button", name="Start authorization", exact=True)).to_have_count(0)
    await d.get_by_role("button", name="Close", exact=True).click()
    await expect(f.page.get_by_role("status").filter(has_text=warning)).to_be_visible()
    await expect(f.page.get_by_role("button", name="Disconnect alpha", exact=True)).to_be_visible()
    assert len([a for a in f.received if a["type"] == "server-oauth-start"]) == 1


async def test_rejected_start_keeps_draft_and_visible_failure_without_replay(oauth):
    f = oauth
    d = await open_signin(f)
    await d.get_by_label("Public client ID", exact=True).fill("keep-public-client")
    f.page.fail_action = "server-oauth-start"
    await d.get_by_role("button", name="Start authorization", exact=True).click()
    await expect(d.get_by_role("alert")).to_contain_text("Authorization did not start")
    await expect(d.get_by_label("Public client ID", exact=True)).to_have_value("keep-public-client")
    assert len([a for a in f.page.actions if a["type"] == "server-oauth-start"]) == 1
    assert f.current is None


@pytest.mark.parametrize("receipt_after_snapshot", [False, True])
async def test_own_publication_revision_finishes_without_self_cancellation(oauth, receipt_after_snapshot):
    f = oauth
    d = await open_signin(f)
    await start(f, d)
    publication = "a" * 64
    f.current.update(state="finishing", message="Finishing authorization.", authorization_url=None)
    if not receipt_after_snapshot:
        f.current["publication_revision"] = publication
    f.rows[0].update(auth="oauth", credential_configured=True, revision=publication)
    f.push()
    await eventually(lambda: sum(a["type"] == "server-oauth-status" for a in f.received) >= 2)
    await expect(d.get_by_role("status")).to_contain_text("Finishing authorization")
    assert not any(a["type"] == "server-oauth-cancel" for a in f.received)
    # The publication snapshot may arrive before the broker's commit receipt.
    # Both orders must keep the original attempt, then accept its bound receipt.
    if receipt_after_snapshot:
        polls = sum(a["type"] == "server-oauth-status" for a in f.received)
        f.current["publication_revision"] = publication
        await eventually(lambda: sum(a["type"] == "server-oauth-status" for a in f.received) > polls)
        await expect(d.get_by_role("status")).to_contain_text("Finishing authorization")
        assert not any(a["type"] == "server-oauth-cancel" for a in f.received)
    f.current.update(publication_revision=publication, state="connected", message="Authorization saved.")
    await expect(d.get_by_role("status")).to_contain_text("Authorization saved")
    assert not any(a["type"] == "server-oauth-cancel" for a in f.received)
    assert sum(a["type"] == "server-oauth-start" for a in f.received) == 1


async def test_finishing_without_publication_receipt_keeps_polling_and_explicit_cancel(oauth):
    f = oauth
    d = await open_signin(f)
    await start(f, d)
    f.current.update(state="finishing", message="Finishing authorization.", authorization_url=None)
    f.rows[0]["revision"] = "b" * 64
    f.push()
    await eventually(lambda: sum(a["type"] == "server-oauth-status" for a in f.received) >= 2)
    assert not any(a["type"] == "server-oauth-cancel" for a in f.received)
    await d.get_by_role("button", name="Cancel authorization", exact=True).click()
    await expect(d.get_by_role("status")).to_contain_text("cancelled")
    assert [a["p"] for a in f.received if a["type"] == "server-oauth-cancel"] == [{"attempt_id": "attempt-1"}]


async def test_finishing_with_receipt_cancels_a_different_connection_revision(oauth):
    f = oauth
    d = await open_signin(f)
    await start(f, d)
    f.current.update(state="finishing", message="Finishing authorization.", authorization_url=None,
                     publication_revision="a" * 64)
    f.rows[0]["revision"] = "b" * 64
    f.push()
    await expect(d.get_by_role("status")).to_contain_text("cancelled")
    assert [a["p"] for a in f.received if a["type"] == "server-oauth-cancel"] == [{"attempt_id": "attempt-1"}]
    assert sum(a["type"] == "server-oauth-start" for a in f.received) == 1


async def test_external_replacement_after_own_receipt_was_accepted_still_cancels(oauth):
    f = oauth
    d = await open_signin(f)
    await start(f, d)
    f.current.update(state="finishing", message="Finishing authorization.", authorization_url=None,
                     publication_revision="a" * 64)
    f.rows[0]["revision"] = "a" * 64
    f.push()
    await expect(d.get_by_role("status")).to_contain_text("Finishing authorization")
    assert not any(a["type"] == "server-oauth-cancel" for a in f.received)
    f.rows[0]["revision"] = "b" * 64
    f.push()
    await expect(d.get_by_role("status")).to_contain_text("cancelled")
    assert [a["p"] for a in f.received if a["type"] == "server-oauth-cancel"] == [{"attempt_id": "attempt-1"}]
