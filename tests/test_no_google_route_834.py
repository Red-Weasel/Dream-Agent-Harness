"""DREAM-834 (the owner, 2026-12-02): Dream's own route to Google is gone, and Dream holds no Google sign-in.

Until 2026-12-02 Dream signed in to Google itself, kept that sign-in in the keyring under "gemini", and sent Gemini
requests itself to Google's internal service as the Antigravity app, which Google's terms do not allow (it disables
the service on such accounts). DREAM-833 moved every Gemini request to Google's own program. This file pins what was then
taken out: the code of the old route, the sign-in, and every control that could start one. Nothing here reaches
Google or starts its program (tests/conftest.py makes the program "not installed" for every test).
"""
import importlib
import json
from pathlib import Path

import httpx
import pytest
from playwright.async_api import expect

import dream
import test_studio_controls
from dream.bots.server import BotsServer
from dream.core import sandman, signin
from dream.core.backends.transports import antigravity_cli
from dream.core.signin import cli as signin_cli
from dream.core.signin.manager import SignIn
from dream.core.signin.store import MemoryStore
from dream.desktop import startup
from dream.gui.accounts import StudioAccounts
from signin_fakes import ScriptedFlow, make_credential
from test_cleanup_ui import setup as accounts_fixture
from test_studio_accounts import key_store as _key_store

controls = test_studio_controls.controls
key_store = _key_store

REFUSED = "Gemini signs in inside Antigravity. Dream uses Antigravity's own program and keeps no Google sign-in."
INSTALLED = "Signs in inside Antigravity. Dream uses Antigravity's own program."
NOT_INSTALLED = "Install Google's Antigravity and sign in there. Dream uses Antigravity's own program."
GONE = ("cloudcode-pa", "v1internal", "AntigravityFlow", "AntigravityTransport", "signin.antigravity")
PRODUCT = Path(dream.__file__).resolve().parent


class NoReadOfGoogle(MemoryStore):
    """A keyring stand-in that fails the test if the Google entry is read. Deleting it is allowed: that is the
    removal of a sign-in an older version saved, and it reads nothing."""

    def __init__(self):
        super().__init__()
        self.deleted = []

    def read(self, provider):
        if provider == "gemini":
            pytest.fail("the saved Google sign-in was read")
        return super().read(provider)

    def delete(self, provider):
        self.deleted.append(provider)
        super().delete(provider)

    def holds(self, provider):
        return provider in self._entries


@pytest.fixture
def no_requests(monkeypatch):
    """Every HTTP request any client would send is recorded and refused."""
    sent = []

    async def refuse(self, request, **kwargs):
        sent.append(str(request.url))
        raise httpx.ConnectError("no request is allowed in this test")

    def refuse_sync(self, request, **kwargs):
        sent.append(str(request.url))
        raise httpx.ConnectError("no request is allowed in this test")
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    monkeypatch.setattr(httpx.Client, "send", refuse_sync)
    return sent


class GoogleFlow(ScriptedFlow):
    """A Google sign-in flow handed to a manager on purpose. Reaching any step of it fails the test."""
    provider, label = "gemini", "Gemini"

    async def begin(self, *, method=None):
        pytest.fail("a Google sign-in was started")

    async def submit(self, login_id, text):
        pytest.fail("a Google sign-in was continued")

    async def refresh(self, credential):
        pytest.fail("a Google sign-in was refreshed")


# (a) the old route's names are in no file of the product ------------------------------------------------------------
def test_no_file_of_the_product_names_the_old_route():
    found, leftovers = [], []
    for path in sorted(PRODUCT.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix == ".pyc" and path.parent.name == "__pycache__":
            # Bytecode Python writes from a source file is that file again, and is rewritten when it changes; the
            # source is what is scanned. Bytecode whose source is gone is a leftover and is scanned like any file.
            source = path.parent.parent / (path.name.split(".", 1)[0] + ".py")
            if source.is_file():
                continue
            leftovers.append(path)
        data = path.read_bytes()
        found.extend(f"{path.relative_to(PRODUCT.parent)}: {name}" for name in GONE if name.encode() in data)
    assert found == [], ("the old Google route is still named (a compiled leftover of a deleted module must be "
                         f"deleted by hand): {found}")
    assert not [p for p in leftovers if p.name.startswith("antigravity.")], \
        "a compiled copy of a deleted module is still on disk; delete it"


# (b) the two modules are gone ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["dream.core.signin.antigravity", "dream.core.backends.transports.antigravity"])
def test_the_old_modules_cannot_be_imported(name):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(name)
    assert not (PRODUCT.parent / (name.replace(".", "/") + ".py")).exists()


def test_the_route_through_googles_own_program_is_still_there():
    from dream.core.backends import antigravity_adapter, direct
    from dream.core.providers import get_provider
    made = direct.make_transport(get_provider("antigravity"), "gemini-4-hydrogen-high", session_id="s")
    assert isinstance(made, antigravity_cli.AntigravityCliTransport)
    assert hasattr(antigravity_adapter, "AntigravityAdapter")


# (c) no Google sign-in flow, by any name -----------------------------------------------------------------------------
def test_there_is_no_google_sign_in_flow():
    assert "gemini" not in signin.FLOWS and set(signin.FLOWS) == {"anthropic", "codex", "grok", "copilot"}
    for name in ("gemini", "google", "agy", "antigravity", " Gemini "):
        assert signin.resolve_provider(name) == "gemini"              # the name is known, so the answer is plain
    with pytest.raises(ValueError) as refused:
        signin.flow_for("gemini")
    assert str(refused.value) == REFUSED == signin.GOOGLE_MANAGED
    assert signin.unavailable_message("gemini") == REFUSED


async def test_a_manager_handed_a_google_flow_still_starts_and_refreshes_nothing(no_requests):
    store = NoReadOfGoogle()
    manager = SignIn(store, {"gemini": GoogleFlow()})
    for attempt in (manager.start("gemini"), manager.start("gemini", method="paste"), manager.refresh("gemini")):
        with pytest.raises(ValueError) as refused:
            await attempt
        assert str(refused.value) == REFUSED
    assert not manager._logins and not manager._active and no_requests == []
    await manager.close()


def test_the_terminal_command_refuses_google_and_removes_what_an_older_version_saved(capsys, no_requests):
    saved = signin.store.default_store()
    saved.write(make_credential("gemini", expires_at=9999999999))
    saved.write(make_credential("codex", expires_at=9999999999))
    for arguments in (["signin", "gemini"], ["signin", "google", "--paste"], ["signin", "antigravity", "--open"],
                      ["signout", "gemini"]):
        assert signin_cli.main(arguments) == 2
        captured = capsys.readouterr()
        assert captured.err == REFUSED + "\n" and captured.out == ""
    assert saved.read("gemini") is None and saved.read("codex") is not None
    assert signin_cli.main(["status"]) == 0
    assert "Gemini: signs in inside Antigravity" in capsys.readouterr().out
    assert no_requests == []


# (d) the Accounts row ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("program,status,detail", [("/fixture/bin/agy", "signed_in", INSTALLED),
                                                   (None, "signed_out", NOT_INSTALLED)])
async def test_the_gemini_row_follows_googles_program_and_never_reads_the_keyring(program, status, detail, key_store,
                                                                                 monkeypatch, no_requests):
    monkeypatch.setattr(antigravity_cli, "installed", lambda: program)      # looked up; the program is never started
    store = NoReadOfGoogle()
    store.write(make_credential("gemini", expires_at=9999999999))
    store.write(make_credential("codex", expires_at=9999999999))
    service = StudioAccounts(store=store, key_store=key_store[0], flows={"gemini": GoogleFlow()})
    result = await service.snapshot()
    assert [row["provider"] for row in result["accounts"]] == ["anthropic", "codex", "grok", "antigravity", "copilot"]
    row = result["accounts"][3]
    assert row == {"provider": "antigravity", "signin_provider": "gemini", "label": "Gemini",
                   "managed_by": "antigravity", "status": status, "detail": detail}
    assert all("managed_by" not in other for other in result["accounts"] if other is not row)
    assert result["accounts"][1]["status"] == "signed_in"                   # the others are read as before
    assert store.deleted == ["gemini"] and not store.holds("gemini") and store.holds("codex")
    assert service._signin is None and no_requests == []
    await service.close()


async def test_a_keyring_that_cannot_be_used_still_gives_the_gemini_row(key_store, monkeypatch):
    class Broken(MemoryStore):
        def read(self, provider):
            raise RuntimeError("locked")

        def delete(self, provider):
            raise RuntimeError("locked")
    monkeypatch.setattr(antigravity_cli, "installed", lambda: "/fixture/bin/agy")
    service = StudioAccounts(store=Broken(), key_store=key_store[0], flows={})
    rows = {row["provider"]: row for row in (await service.snapshot())["accounts"]}
    assert rows["antigravity"]["status"] == "signed_in" and rows["antigravity"]["detail"] == INSTALLED
    assert rows["codex"]["status"] == "unknown"                             # a keyring account still says it cannot tell
    await service.close()


# (e) every control that would start, continue, refresh or end a Google sign-in ---------------------------------------
GOOGLE_ACTIONS = [{"action": action, "provider": name, **extra}
                  for name in ("gemini", "antigravity")
                  for action, extra in (("signin_start", {}), ("signin_start", {"method": "browser"}),
                                        ("signin_start", {"method": "paste"}), ("signin_start", {"method": "device"}),
                                        ("signin_refresh", {}), ("signout", {}))]


@pytest.mark.parametrize("body", GOOGLE_ACTIONS, ids=lambda body: "-".join(str(v) for v in body.values()))
async def test_an_accounts_action_for_google_is_refused_in_one_sentence(body, key_store, no_requests):
    store = NoReadOfGoogle()
    store.write(make_credential("gemini", expires_at=9999999999))
    service = StudioAccounts(store=store, key_store=key_store[0], flows={"gemini": GoogleFlow()})
    with pytest.raises(ValueError) as refused:
        await service.control(body)
    assert str(refused.value) == REFUSED
    assert service._signin is None                                          # no manager, no flow, no keyring
    assert no_requests == [] and not key_store[1].items
    await service.close()


async def test_a_sign_in_cannot_be_continued_or_finished_for_google_either(key_store, no_requests):
    """Status, paste and cancel name a sign-in by its id. No Google sign-in can exist to have one."""
    service = StudioAccounts(store=NoReadOfGoogle(), key_store=key_store[0], flows={"gemini": GoogleFlow()})
    assert (await service.control({"action": "signin_status", "id": "abc"}))["state"] == "error"
    with pytest.raises(ValueError):
        await service.control({"action": "signin_submit", "id": "abc", "text": "pasted-code"})
    await service.control({"action": "signin_cancel", "id": "abc"})
    assert not service._signin._logins and not service._signin._active and no_requests == []
    await service.close()


async def test_the_accounts_route_says_the_sentence_and_nothing_else(monkeypatch):
    """The real route of the page. (This test's own client talks to the server in memory, so requests are not
    refused wholesale here; the service is checked for having made no manager, which is what would send one.)"""
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    store = NoReadOfGoogle()
    store.write(make_credential("gemini", expires_at=9999999999))
    monkeypatch.setattr(signin.store, "default_store", lambda: store)
    server = StudioServer(EventBus())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1") as client:
        headers = {"X-Dream-Token": server.token}
        for body in GOOGLE_ACTIONS:
            answer = await client.post("/api/accounts", headers=headers, json=body)
            assert answer.status_code == 400 and answer.json() == {"error": REFUSED}
            assert answer.headers["cache-control"] == "no-store"
        assert server._studio_accounts._signin is None
        other = await client.post("/api/accounts", headers=headers, json={"action": "signin_start", "provider": "nobody"})
        assert other.status_code == 400 and other.json()["error"] != REFUSED     # another refusal keeps its own words
        listed = (await client.get("/api/accounts", headers=headers)).json()["accounts"]
        assert next(row for row in listed if row["provider"] == "antigravity")["detail"] == NOT_INSTALLED
        assert not store.holds("gemini")                                    # reading the page removed the old sign-in
    await server.stop()


@pytest.mark.parametrize("kind", ["signin-start", "signout"])
@pytest.mark.parametrize("engine", ["gemini", "google", "antigravity", "agy"])
async def test_the_bots_sign_in_actions_refuse_google_the_same_way(kind, engine, no_requests):
    class Server:
        signin = None
        refresh_auth = None
    server = Server()
    with pytest.raises(ValueError) as refused:
        await BotsServer._signin_action(server, {"type": kind, "p": {"engine": engine, "method": "paste"}})
    assert str(refused.value) == REFUSED
    assert server.signin is None and no_requests == []


# (f) a sign-in an older version saved is removed, locally ------------------------------------------------------------
def test_forgetting_google_deletes_that_entry_and_leaves_the_others(no_requests):
    store = NoReadOfGoogle()
    for provider in ("anthropic", "codex", "grok", "gemini", "copilot"):
        store.write(make_credential(provider, expires_at=9999999999))
    signin.forget_google(store)
    assert not store.holds("gemini") and store.deleted == ["gemini"]
    assert all(store.holds(provider) for provider in ("anthropic", "codex", "grok", "copilot"))
    signin.forget_google(store)                                             # nothing there: still fine
    assert no_requests == []


def test_forgetting_google_never_raises():
    class Broken:
        def delete(self, provider):
            raise RuntimeError("the keyring is locked")
    signin.forget_google(Broken())
    signin.forget_google(object())
    saved = signin.store.default_store()
    saved.write(make_credential("gemini", expires_at=9999999999))
    signin.forget_google()                                                  # the default store, when none is given
    assert saved.read("gemini") is None


def test_the_start_screen_forgets_it_too_and_reads_nothing_of_googles(monkeypatch, no_requests):
    store = NoReadOfGoogle()
    store.write(make_credential("gemini", expires_at=9999999999))
    store.write(make_credential("grok", expires_at=9999999999))
    monkeypatch.setattr(signin.store, "default_store", lambda: store)
    rows, _ = startup.account_choices()
    by_id = {row["id"]: row for row in rows}
    assert by_id["antigravity"]["ready"] is False                           # the program is not installed here
    assert by_id["grok"]["ready"] is True
    assert store.deleted == ["gemini"] and not store.holds("gemini") and no_requests == []


def test_a_helper_from_gemini_is_offered_when_the_program_is_there_not_from_a_saved_sign_in(monkeypatch):
    store = NoReadOfGoogle()
    store.write(make_credential("gemini", expires_at=9999999999))
    monkeypatch.setattr(signin.store, "default_store", lambda: store)
    monkeypatch.setattr(sandman, "_SEEN", {})
    assert sandman._signed_in("antigravity") is False
    monkeypatch.setattr(sandman, "_SEEN", {})
    monkeypatch.setattr(antigravity_cli, "installed", lambda: "/fixture/bin/agy")
    assert sandman._signed_in("antigravity") is True


# The page ------------------------------------------------------------------------------------------------------------
async def test_the_gemini_card_has_the_logo_the_name_the_sentence_and_no_sign_in_controls(controls):
    server, page, api, url, errors = controls
    calls, state, accounts = await accounts_fixture(page)
    accounts["accounts"] = [
        {"provider": "anthropic", "signin_provider": "anthropic", "label": "Claude", "status": "signed_in",
         "detail": "Saved sign-in shared with Bots. Model access has not been tested."},
        {"provider": "antigravity", "signin_provider": "gemini", "label": "Gemini", "managed_by": "antigravity",
         "status": "signed_in", "detail": INSTALLED},
        {"provider": "grok", "signin_provider": "grok", "label": "Grok", "status": "signed_out",
         "detail": "Sign in to use this account in Dream and Bots."}]
    usage = {"usage": [{"provider": "antigravity", "label": "Gemini", "state": "unavailable", "plan": None, "windows": [],
                        "models": [], "limit_reached": False, "checked_at": "",
                        "error": "Gemini runs through Google's Antigravity program; its usage is shown there."},
                       {"provider": "anthropic", "label": "Claude", "state": "unavailable", "plan": None, "windows": [],
                        "models": [], "limit_reached": False, "checked_at": "", "error": "Claude would not say."}]}
    await page.route("**/api/accounts/usage*", lambda route: route.fulfill(json=usage))
    await page.set_viewport_size({"width": 1280, "height": 900})
    await page.goto(url)
    await page.evaluate("window.DreamAccounts.open()")
    cards = page.locator(".da-account")
    await expect(cards).to_have_count(3)
    assert await cards.evaluate_all("ns=>ns.map(n=>n.dataset.provider)") == ["anthropic", "antigravity", "grok"]
    claude, gemini, grok = cards.nth(0), cards.nth(1), cards.nth(2)
    await expect(claude.locator(".da-usage")).to_have_text("Claude would not say.")      # the usage read has landed

    await expect(gemini.get_by_role("heading", name="Gemini", exact=True)).to_be_visible()
    assert (await gemini.locator("img.da-logo").get_attribute("src")).endswith("/provider-logos/gemini.svg")
    await expect(gemini.locator(".da-badge")).to_have_text("Signed in")
    await expect(gemini).to_have_attribute("data-status", "signed_in")
    await expect(gemini.locator(":scope > .da-help")).to_have_text(INSTALLED)
    await expect(gemini.get_by_role("button")).to_have_count(0)                          # no Sign in, Refresh, Sign out
    await expect(gemini.locator(".da-usage")).to_have_count(0)                           # and no usage block
    assert "usage is shown there" not in await gemini.inner_text()
    # the other cards keep their controls, and the Gemini card is the same card: same row, same size, same parts
    await expect(claude.get_by_role("button", name="Sign out", exact=True)).to_be_visible()
    await expect(grok.get_by_role("button", name="Sign in with browser", exact=True)).to_be_visible()
    boxes = [await card.bounding_box() for card in (claude, gemini, grok)]
    assert boxes[0]["y"] == boxes[1]["y"] and boxes[0]["height"] == boxes[1]["height"]   # beside Claude, as tall
    assert len({round(box["width"]) for box in boxes}) == 1
    assert await gemini.locator(":scope > .da-actions").count() == 1

    accounts["accounts"][1].update(status="signed_out", detail=NOT_INSTALLED)
    await page.get_by_role("button", name="Refresh accounts").click()
    await expect(gemini.locator(".da-badge")).to_have_text("Signed out")
    await expect(gemini.locator(":scope > .da-help")).to_have_text(NOT_INSTALLED)
    await expect(gemini.get_by_role("button")).to_have_count(0)
    assert not [call for call in calls if "gemini" in json.dumps(call) or "antigravity" in json.dumps(call)]
    assert await page.evaluate("document.documentElement.scrollWidth<=innerWidth") and errors == []
