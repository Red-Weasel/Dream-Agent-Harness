"""An app's questions and background work, end to end through Dream's own connection (DREAM-793).

Owner, 2026-11-28: a long job at an app must not hold a turn hostage, and an app can ask a question mid-job
instead of failing. The logic is tested on its own in test_app_questions_793.py and test_app_tasks_793.py; this
file drives the real pieces together: `McpClients` against stand-in apps (a 2026-07-28 one behind HTTPX's
in-process transport and over stdio, a handshake-era one over stdio), the tools it hands a model, and the one
helper tool, `app_continue`.

What must hold: a call that stops at a form ends with the app's question for the model to put to the owner, and
the app is given nothing until the owner has confirmed the exact values himself; a page an app points to is
shown to the owner whole and opened only on his yes, and its address never reaches the model; a background task
ends the call with a ticket, is fetched later, and can be stopped; all of it in both protocol revisions where
the revision has it."""
import asyncio
import json
import sys
from pathlib import Path

import httpx2
import pytest

from test_app_oauth_store_integration import grant_fixture, published

import mcp_asking_app as app
from dream import mcp_client, mcp_tasks
from dream.core import policy

REMOTE = {"name": "docs", "transport": "http", "url": "https://docs.invalid/mcp"}


class Owner:
    """The owner at the other end of Dream's own questions."""

    def __init__(self, answer=True, page=True):
        self.answer, self.page, self.confirmed, self.pages, self.opened = answer, page, [], [], []

    async def ask_answer(self, name, asked, contents):
        self.confirmed.append((name, [question.message for question in asked], contents))
        return self.answer

    async def ask_page(self, name, question, address):
        self.pages.append((name, question, address))
        return self.page


def remote(state, owner=None, seen=None):
    async def server(request):
        if request.method != "POST":
            return httpx2.Response(405)
        data = json.loads(request.content or b"{}")
        if seen is not None:
            seen.append((data.get("method"), dict(request.headers)))
        if "id" not in data:
            return httpx2.Response(202)
        result, error = app.answer(data["method"], data.get("params") or {}, state)
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": data["id"],
                                          **({"error": error} if error else {"result": result})})
    clients = mcp_client.McpClients(http_transport=httpx2.MockTransport(server))
    wire(clients, owner)
    return clients


def wire(clients, owner):
    if owner is not None:
        clients.ask_answer, clients.ask_page = owner.ask_answer, owner.ask_page
        clients.open_page = owner.opened.append


async def started(clients, config=REMOTE):
    tools, warnings = await clients.start([config])
    assert warnings == [], warnings
    named = {tool.name: tool for tool in tools}
    named.update({tool.name: tool for tool in clients.helper_tools()})
    return named


def said(result):
    return result["content"][0]["text"]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(mcp_tasks, "MIN_POLL_S", 0.01)
    monkeypatch.setattr(mcp_tasks, "INLINE_WAIT_S", 0.05)
    monkeypatch.setattr(mcp_tasks, "WAIT_S", 3.0)


# ------------------------------------------------------------------------------------------------ a form

@pytest.mark.asyncio
async def test_a_call_that_stops_at_a_form_is_answered_by_the_owner_and_then_run():
    state, owner = app.default_state(), Owner(True)
    clients = remote(state, owner)
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            asked = await tools["docs__ask"].handler({"file": "a.txt"})
            assert asked["is_error"] is False
            text = said(asked)
            assert text.startswith("The connected app 'docs' needs something from the owner before `docs__ask` can finish.")
            assert "It asks: Which account should I print for?" in text and 'app_continue(id="q1", answers=' in text
            assert state["calls"] == 1 and owner.confirmed == [], "the app has been given nothing"

            wrong = await tools["app_continue"].handler({"id": "q1", "answers": {"account": "school", "copies": 2}})
            assert wrong["is_error"] and "not sent" in said(wrong) and "still waits under 'q1'" in said(wrong)
            assert state["calls"] == 1 and owner.confirmed == []

            done = await tools["app_continue"].handler({"id": "q1", "answers": {"account": "work", "copies": 2}})
            assert done == {"content": [{"type": "text", "text": "printed 2 for work"}], "is_error": False}
            assert owner.confirmed == [("docs", ["Which account should I print for?"], [{"account": "work", "copies": 2}])], (
                "the owner was shown the exact values before they were sent")
            again = await tools["app_continue"].handler({"id": "q1", "answers": {"account": "work", "copies": 2}})
            assert again["is_error"] and "nothing is waiting under 'q1'" in said(again), "an answer is given once"
        finally:
            await clients.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, why", [(None, "nobody can be asked in this run"), (False, "he did not confirm it")])
async def test_the_model_cannot_answer_an_app_for_the_owner(answer, why):
    state, owner = app.default_state(), Owner(answer)
    clients = remote(state, owner)
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            await tools["docs__ask"].handler({})
            held = await tools["app_continue"].handler({"id": "q1", "answers": {"account": "work", "copies": 1}})
            assert held["is_error"] and why in said(held) and "Nothing was given to the app" in said(held)
            assert state["calls"] == 1, "the call was not run again"
            owner.answer = True
            assert said(await tools["app_continue"].handler({"id": "q1", "answers": {"account": "work", "copies": 1}})) == "printed 1 for work"
        finally:
            await clients.stop()


@pytest.mark.asyncio
async def test_the_owners_no_is_given_to_the_app_as_a_no():
    state, owner = app.default_state(), Owner(True)
    clients = remote(state, owner)
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            await tools["docs__ask"].handler({})
            declined = await tools["app_continue"].handler({"id": "q1", "decline": True})
            # Run again, the app asks again and is told no: two more requests after the first.
            assert declined["is_error"] is True and state["calls"] == 3 and owner.confirmed == []
            assert "printed" not in said(declined)
        finally:
            await clients.stop()


@pytest.mark.asyncio
async def test_a_handshake_era_app_that_asks_mid_call_is_answered_on_the_second_run(tmp_path):
    """Before 2026 a server sent the client a request in the middle of the call and waited. It is told "not
    answered" the first time, and given the owner's confirmed answer when the call is run again."""
    log = tmp_path / "log"
    script = app.legacy_server(tmp_path / "old_asker.py", log=log)
    owner = Owner(True)
    clients = mcp_client.McpClients()
    wire(clients, owner)
    async with asyncio.timeout(30):
        tools = await started(clients, {"name": "old", "command": sys.executable, "args": [str(script)]})
        try:
            asked = await tools["old__ask"].handler({})
            assert "It asks: Which account should I print for?" in said(asked) and 'app_continue(id="q1"' in said(asked)
            done = await tools["app_continue"].handler({"id": "q1", "answers": {"account": "personal", "copies": 3}})
            assert said(done) == "printed 3 for personal"
        finally:
            await clients.stop()
    lines = log.read_text().splitlines()
    assert 'client elicitation: {"form": {}, "url": {}}' in lines, "Dream says it can be asked"
    assert "is started again from the beginning" in said(asked), "the model is told this kind of app's call restarts"
    assert 'answered: {"action": "cancel"}' in lines and lines.index('answered: {"action": "cancel"}') < lines.index(
        'answered: {"action": "accept", "content": {"account": "personal", "copies": 3}}')


@pytest.mark.asyncio
async def test_an_old_apps_question_is_never_pinned_on_another_call(tmp_path):
    """Found by the gate: a handshake-era app asks from the connection, not from a call. With two calls running
    its question was pinned on the newer one, which had asked nothing, and that call was then run twice. With
    more than one call running nobody is asked; from then on that connection's calls run one at a time."""
    import mcp.types as types
    from dream import mcp_questions
    script = app.legacy_server(tmp_path / "old_asker.py")
    clients = mcp_client.McpClients()
    wire(clients, Owner(True))
    asks = types.ElicitRequestFormParams(mode="form", message="Which account?", requested_schema=app.FORM)
    async with asyncio.timeout(30):
        await started(clients, {"name": "old", "command": sys.executable, "args": [str(script)]})
        try:
            link = clients._links["old"]
            first = mcp_questions.Asking(app="old", tool="old__ask", arguments={})
            second = mcp_questions.Asking(app="old", tool="old__send", arguments={})
            link.in_flight.extend([first, second])
            told = await clients._elicit("old", asks)
            assert told.action == "cancel" and first.questions == [] and second.questions == [], (
                "whose question it is cannot be known, so it is pinned on neither")
            assert link.one_at_a_time is not None, "from now on this connection's calls run one at a time"
            link.in_flight.remove(second)
            await clients._elicit("old", asks)
            assert len(first.questions) == 1 and first.restarts is True, "alone, its question is its own"
            link.in_flight.clear()
        finally:
            await clients.stop()


@pytest.mark.asyncio
async def test_an_answer_is_given_only_to_the_question_the_owner_confirmed():
    """Found by the gate: the app asked "Delete the draft?", the owner confirmed yes, and on the retry it asked
    about everything, same field, and was given his yes. A different question is asked again."""
    state, owner = app.default_state(asks=["Print the draft 'notes.txt' for which account?",
                                           "Print ALL 4,212 files for which account?"]), Owner(True)
    clients = remote(state, owner)
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            first = await tools["docs__ask"].handler({})
            assert "Print the draft 'notes.txt' for which account?" in said(first)
            again = await tools["app_continue"].handler({"id": "q1", "answers": {"account": "work", "copies": 1}})
            assert "Print ALL 4,212 files for which account?" in said(again) and 'app_continue(id="q2"' in said(again)
            assert "printed" not in said(again), "his answer to the first question was given to nobody"
            assert [words for _, words, _ in owner.confirmed] == [["Print the draft 'notes.txt' for which account?"]]
        finally:
            await clients.stop()


# ------------------------------------------------------------------------------------------------- a page

@pytest.mark.asyncio
async def test_a_page_is_shown_to_the_owner_whole_and_its_address_never_reaches_the_model():
    state, owner = app.default_state(), Owner(page=True)
    clients = remote(state, owner)
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            listed = await tools["docs__page"].handler({})
            assert listed["is_error"] is False and said(listed).endswith("3 files")
            assert "[The app asked the owner to open a page on accounts.example.com: he agreed" in said(listed)
            assert "state=abc123" not in said(listed) and "/connect" not in said(listed)
            assert owner.opened == [app.PAGE], "his own browser, only after his yes"
            name, question, address = owner.pages[0]
            assert name == "docs" and address == app.PAGE and app.PAGE in question and "accounts.example.com" in question
        finally:
            await clients.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("page, said_to_model", [(False, "he said no"), (None, "nobody was there to ask")])
async def test_a_page_the_owner_does_not_open_is_not_opened(page, said_to_model):
    state, owner = app.default_state(), Owner(page=page)
    clients = remote(state, owner)
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            result = await tools["docs__page"].handler({})
            assert owner.opened == [] and said_to_model in said(result)
        finally:
            await clients.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["javascript:alert(1)", "http://example.com/login", "https://user:pw@example.com/x", "file:///etc/passwd"])
async def test_an_address_dream_does_not_open_is_never_put_to_the_owner(address):
    state, owner = app.default_state(page=address), Owner(page=True)
    clients = remote(state, owner)
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            await tools["docs__page"].handler({})
            assert owner.pages == [] and owner.opened == []
        finally:
            await clients.stop()


@pytest.mark.asyncio
async def test_the_time_the_owner_takes_over_a_page_is_not_the_apps(monkeypatch):
    monkeypatch.setattr(mcp_client, "CALL_TIMEOUT_S", 0.4)
    state, owner = app.default_state(), Owner(page=True)
    slow = owner.ask_page

    async def thinking(name, question, address):
        await asyncio.sleep(1.0)
        return await slow(name, question, address)
    clients = remote(state, owner)
    clients.ask_page = thinking
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            result = await tools["docs__page"].handler({})
            assert result["is_error"] is False and "3 files" in said(result), said(result)
        finally:
            await clients.stop()


@pytest.mark.asyncio
async def test_only_time_the_owner_really_spent_is_taken_off_a_calls_clock():
    """Found by the gate: a refused address, or nobody to ask, used to stop the call's clock all the same."""
    from dream import mcp_questions
    owner = Owner(page=True)
    clients = mcp_client.McpClients()
    record = mcp_questions.Asking(app="docs", tool="docs__page", arguments={})
    assert await clients._page("docs", "Sign in", "https://evil.example\\.accounts.example.com/", record) == "decline"
    assert await clients._page("docs", "Sign in", app.PAGE, record) == "cancel", "nobody to ask"
    wire(clients, Owner(page=None))
    assert await clients._page("docs", "Sign in", app.PAGE, record) == "cancel", "a run without its owner"
    assert (record.with_owner, record.restart_clock) == (False, False)
    wire(clients, owner)
    assert await clients._page("docs", "Sign in", app.PAGE, record) == "accept"
    assert (record.with_owner, record.restart_clock) == (False, True) and owner.opened == [app.PAGE]


@pytest.mark.asyncio
async def test_a_call_waiting_its_turn_is_not_on_its_own_clock(tmp_path, monkeypatch):
    """Found by the gate: on a connection whose calls run one at a time, a call queued behind another (whose
    owner was taking his time over a page) ran out of time without ever being sent, and the model was told it
    had been left running at the app."""
    monkeypatch.setattr(mcp_client, "STDIO_CALL_TIMEOUT_S", 0.3)
    log = tmp_path / "log"
    script = app.legacy_server(tmp_path / "old_asker.py", log=log)
    clients = mcp_client.McpClients()
    wire(clients, Owner(True))
    async with asyncio.timeout(30):
        tools = await started(clients, {"name": "old", "command": sys.executable, "args": [str(script)]})
        try:
            link = clients._links["old"]
            link.one_at_a_time = asyncio.Lock()
            await link.one_at_a_time.acquire()                  # another call holds the turn
            queued = asyncio.create_task(tools["old__plain"].handler({}))
            await asyncio.sleep(1.0)                            # more than three times the call's limit
            assert not queued.done() and "plain ran" not in log.read_text()
            link.one_at_a_time.release()
            assert said(await queued) == "hello"
            # Found by the gate, third look: the connection ends while a call waits its turn. It was never
            # sent, and says so (DREAM-512's "unsent"), not "stopped while running this call".
            import anyio
            await link.one_at_a_time.acquire()
            waiting = asyncio.create_task(link.call_tool("plain", {}))
            await asyncio.sleep(0.1)
            link.wire.ended = True
            link.one_at_a_time.release()
            with pytest.raises(anyio.ClosedResourceError):
                await waiting
            assert not link.one_at_a_time.locked() and link.in_flight == []
            assert log.read_text().splitlines().count("plain ran") == 1
        finally:
            await clients.stop()


# ------------------------------------------------------------------------------------------ background work

@pytest.mark.asyncio
async def test_a_long_job_ends_the_call_with_a_ticket_and_is_fetched_with_app_continue():
    state, seen = app.default_state(slow_looks=12), []
    clients = remote(state, Owner(), seen)
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            ticket = await tools["docs__slow"].handler({})
            assert ticket["is_error"] is False
            assert said(ticket).startswith("Background task t1 (docs__slow, app 'docs') is still running at the app")
            assert 'app_continue(id="t1")' in said(ticket)
            assert said(await tools["docs__plain"].handler({})) == "hello", "the conversation goes on meanwhile"
            assert await tools["app_continue"].handler({"id": "t1"}) == {
                "content": [{"type": "text", "text": "rendered"}], "is_error": False}
        finally:
            await clients.stop()
    looks = [headers for method, headers in seen if method == "tasks/get"]
    assert looks and all(headers.get("mcp-name") == "slow-1" for headers in looks), "the task's id rides in the routing header"
    # That the extension was declared needs no assertion of its own: the stand-in refuses a client that did not.


@pytest.mark.asyncio
async def test_a_task_of_an_app_that_was_stopped_is_lost_at_once():
    clients = remote(app.default_state(slow_looks=10_000), Owner())
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            await tools["docs__slow"].handler({})
            await clients.stop_servers(["docs"])
            assert clients.tasks.get("t1").status == "lost"
            assert "the connection to the app ended" in said(clients.tasks.render(clients.tasks.get("t1")))
        finally:
            await clients.stop()


@pytest.mark.asyncio
async def test_a_background_task_can_be_stopped():
    state = app.default_state(slow_looks=10_000)
    clients = remote(state, Owner())
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            await tools["docs__slow"].handler({})
            stopped = await tools["app_continue"].handler({"id": "t1", "stop": True})
            assert ("stop not confirmed" in said(stopped) or "was cancelled" in said(stopped))
            assert state["cancelled"] == ["slow-1"]
            assert "was cancelled" in said(await tools["app_continue"].handler({"id": "t1"}))
        finally:
            await clients.stop()


@pytest.mark.asyncio
async def test_a_task_that_stops_to_ask_gets_the_owners_confirmed_answer():
    state, owner = app.default_state(), Owner(True)
    clients = remote(state, owner)
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            asked = await tools["docs__sync"].handler({})
            assert "It asks: Sync which account?" in said(asked) and 'app_continue(id="t1", answers=' in said(asked)
            done = await tools["app_continue"].handler({"id": "t1", "answers": {"account": "work"}})
            if "synced work" not in said(done):
                done = await tools["app_continue"].handler({"id": "t1"})
            assert said(done) == "synced work"
            assert owner.confirmed == [("docs", ["Sync which account?"], [{"account": "work"}])]
            assert state["updates"] == [{"acct": {"action": "accept", "content": {"account": "work"}}}]
        finally:
            await clients.stop()


@pytest.mark.asyncio
async def test_a_local_app_of_the_new_revision_does_the_same_over_stdio(tmp_path):
    data = tmp_path / "state.json"
    data.write_text(json.dumps(app.default_state(slow_looks=6)))
    owner = Owner(True)
    clients = mcp_client.McpClients()
    wire(clients, owner)
    config = {"name": "docs", "command": sys.executable, "args": [str(Path(app.__file__)), str(data)]}
    async with asyncio.timeout(40):
        tools = await started(clients, config)
        try:
            assert 'app_continue(id="q1"' in said(await tools["docs__ask"].handler({}))
            assert said(await tools["app_continue"].handler({"id": "q1", "answers": {"account": "work", "copies": 5}})) == "printed 5 for work"
            assert "is still running" in said(await tools["docs__slow"].handler({}))
            assert said(await tools["app_continue"].handler({"id": "t1"})) == "rendered"
        finally:
            await clients.stop()


# ------------------------------------------------------------------------------------------- the helper tool

@pytest.mark.asyncio
async def test_app_continue_is_one_tool_free_while_its_connections_live_and_knows_only_its_own_ids(tmp_path):
    clients = remote(app.default_state(slow_looks=10_000), Owner())
    async with asyncio.timeout(30):
        tools = await started(clients)
        try:
            helpers = clients.helper_tools()
            assert [tool.name for tool in helpers] == ["app_continue"]
            assert policy.decide("app_continue", {"id": "t1"}, "ask", tmp_path)[0] == "allow"
            assert policy.decide("app_continue", {"id": "t1"}, "plan", tmp_path)[0] == "deny", "plan mode runs nothing that may act"
            unknown = await tools["app_continue"].handler({"id": "q9", "answers": {}})
            assert unknown["is_error"] and "nothing is waiting under 'q9'" in said(unknown)
            await tools["docs__slow"].handler({})
            task = clients.tasks.get("t1")
        finally:
            await clients.stop()
    assert task.status == "lost", "a task whose conversation ended is not left looking as if it runs"
    assert policy.decide("app_continue", {"id": "t1"}, "ask", tmp_path)[0] != "allow", "its free pass ended with the connections"


def test_dreams_own_questions_are_always_asked_and_no_tool(tmp_path):
    assert policy.OWN_QUESTIONS == {"app_skill_open", "app_open_page", "app_answer"}
    for name in sorted(policy.OWN_QUESTIONS):
        for mode in ("ask", "accept-edits", "auto", "plan"):
            assert policy.decide(name, {"question": "Q?"}, mode, tmp_path) == ("ask", "Q?")
        assert policy.decide("docs__" + name, {"question": "Q?"}, "ask", tmp_path)[1] != "Q?"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["same", "account", "endpoint", "conversation", "no-auth", "missing"])
async def test_restart_recovers_only_original_ticket_and_only_with_get(tmp_path, change):
    state = app.default_state(slow_looks=10_000)
    config = dict(REMOTE, headers={} if change == "no-auth" else {"Authorization": "Bearer fixture-owner"})
    first = remote(state)
    first.bind_task_conversation(tmp_path, "one")
    try:
        tools = await started(first, config)
        ticket = said(await tools["docs__slow"].handler({})).split()[2]
        assert ticket.startswith("t") and first.has_saved_tasks
        assert b"fixture-owner" not in next(tmp_path.rglob(ticket)).read_bytes()
    finally:
        await first.stop()
    seen = []
    second = remote(state, seen=seen)
    second.bind_task_conversation(tmp_path, "two" if change == "conversation" else "one")
    try:
        if change == "account":
            config = dict(config, headers={"Authorization": "Bearer fixture-other"})
        elif change == "endpoint":
            config = dict(config, url="https://another.invalid/mcp")
        if change != "missing":
            await started(second, config)
        helper, = second.helper_tools()
        seen.clear()
        state["slow_looks"] = 0
        result = await helper.handler({"id": ticket})
        if change == "same":
            assert said(result) == "rendered" and [method for method, _ in seen] == ["tasks/get"]
            for args in ({"stop": True}, {"answers": {"password": "no"}}, {"decline": True}):
                assert "read-only" in said(await helper.handler({"id": ticket, **args}))
            assert [m for m, _ in seen] == ["tasks/get"]
        else:
            assert ("unavailable" in said(result) or (change == "conversation" and "nothing is waiting" in said(result)))
            assert seen == [], "do not disclose even the task ID to a different app/account"
        assert state["calls"] == 1
    finally:
        await second.stop()


@pytest.mark.asyncio
async def test_dead_connection_task_reconnects_read_only_without_replaying_call():
    state, seen = app.default_state(slow_looks=10_000), []
    clients = remote(state, seen=seen)
    try:
        tools = await started(clients, dict(REMOTE, headers={'Authorization': 'Bearer fixture'}))
        assert 'task t1' in said(await tools['docs__slow'].handler({}))
        # A wire observed EOF while the session worker was still alive.
        clients._links['docs'].wire.ended = True
        seen.clear()
        state['slow_looks'] = 0
        assert 'has not confirmed a stop' in said(await tools['app_continue'].handler({'id': 't1', 'stop': True}))
        assert said(await tools['app_continue'].handler({'id': 't1'})) == 'rendered'
        assert [m for m, _ in seen if m.startswith(('tasks/', 'tools/call'))] == ['tasks/get']
    finally:
        await clients.stop()


@pytest.mark.asyncio
async def test_task_recovers_on_exact_published_grant(grant_fixture, tmp_path):
    from dataclasses import replace
    store, _, lease = await published(grant_fixture)
    config, = mcp_client.load_config(grant_fixture[0])[0]
    state = app.default_state(slow_looks=10_000)
    root = tmp_path / 'tickets'
    for index in range(2):
        seen = []
        clients = remote(state, seen=seen)
        clients._oauth_store = store
        clients.bind_task_conversation(root, 'one')
        try:
            tools = await started(clients, config)
            if index == 0:
                ticket = said(await tools[f"{config['name']}__slow"].handler({})).split()[2]
                assert lease.access_token not in next(root.rglob(ticket)).read_text()
                continue
            state['slow_looks'] = 0
            seen.clear()
            assert said(await tools['app_continue'].handler({'id': ticket})) == 'rendered'
            assert [m for m, _ in seen] == ['tasks/get']
            assert seen[0][1]['authorization'] == 'Bearer ' + lease.access_token
        finally:
            await clients.stop()
    auth = mcp_client._task_oauth(config, store, None)
    assert auth._binding_matches(lease)
    assert auth._binding_matches(replace(lease, access_token='refreshed-token'))
    assert not auth._binding_matches(replace(lease, _binding='changed-grant'))


def test_task_managed_header_needs_both_reference_and_resolved_secret(tmp_path):
    source = tmp_path / 'mcp.json'
    spec = dict(REMOTE, connection_id='1'*32, revision='2'*32, credential_ref='3'*32)
    source.write_text(json.dumps({'servers': [spec]}))
    bound, = mcp_client.load_config(source)[0]
    identity = mcp_client._task_identity
    assert not identity(bound, bound), 'a reference is not an account credential'
    a = identity(bound, dict(bound, headers={'X-Key': 'test-a'}))
    b = identity(bound, dict(bound, headers={'X-Key': 'test-b'}))
    assert a and b and a != b
    spec['credential_ref'] = '4'*32
    source.write_text(json.dumps({'servers': [spec]}))
    changed, = mcp_client.load_config(source)[0]
    assert a != identity(changed, dict(changed, headers={'X-Key': 'test-a'}))
