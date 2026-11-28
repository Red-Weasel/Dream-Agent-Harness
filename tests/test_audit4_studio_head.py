from types import SimpleNamespace

import httpx

from dream.gui import media_routes
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer


async def test_head_can_read_and_cannot_dispatch_a_write(tmp_path, monkeypatch):
    calls = []

    class FakeMedia:
        def __init__(self, workspace):
            calls.append(("open", workspace))

        async def execute(self, action, payload):
            calls.append((action, payload))
            return {"ok": True}

    monkeypatch.setattr(media_routes, "MediaService", FakeMedia)
    bus = EventBus()
    session = {"workspace": str(tmp_path), "session_id": "fixture", "workspace_session_id": "view"}
    server = StudioServer(bus, session=session)
    bus.workspace_state = SimpleNamespace(
        conversation_id="view", workspace=str(tmp_path),
        draft_get=lambda sid: calls.append(("read draft", sid)) or {},
        draft_save=lambda *args: calls.append(("write draft", args)) or {},
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                 base_url="http://127.0.0.1",
                                 headers={"X-Dream-Token": server.token}) as client:
        assert (await client.head("/api/media/create")).status_code == 405
        assert (await client.head("/api/workflows/create")).status_code == 405
        assert calls == []
        assert (await client.head("/api/media/projects")).status_code == 200
        assert (await client.head("/api/workspace-draft")).status_code == 200
        assert calls == [("open", tmp_path), ("projects", {}), ("read draft", "fixture")]
        created = await client.post("/api/media/create", json={"title": "Example"},
                                    headers={"Origin": "http://127.0.0.1"})
        assert created.status_code == 200
        assert calls[-1] == ("create", {"title": "Example"})
