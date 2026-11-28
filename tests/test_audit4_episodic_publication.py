from dream import config
from dream.memory import longterm
from test_consolidation_budget import engine, wire, SUMMARY  # noqa: F401


async def test_episodic_file_is_published_before_embedding(engine, monkeypatch):
    wire(engine, [SUMMARY], spent=0)
    observed = []

    def embed(slug, title, body, **kwargs):
        if not slug.startswith("session-"):
            return False
        assert not getattr(longterm._EDIT_LOCAL, "depth", 0)
        assert engine.store.get_memory(slug)["body"] == body
        assert longterm.read_file(config.MEMORY_DIR / f"{slug}.md")["body"] == body
        observed.append(slug)
        return False

    monkeypatch.setattr(engine.store, "_store_embedding", embed)
    await engine.consolidate()
    assert observed == [f"session-{engine.session_id.lower()}"]
