import asyncio
from contextlib import contextmanager
from threading import Event

import pytest

from dream import config
from dream.memory import longterm
from dream.tools import memory_file_tools as files
from dream.tools.context import ctx
from test_project_scoped_memory import call, two  # noqa: F401


@pytest.mark.parametrize("competitor", ["append", "replace", "write", "delete"])
async def test_version_only_admits_one_mutation(two, monkeypatch, competitor):
    a, b = two["a"], two["b"]
    name = "shared"
    initial = await call(a, files.memory_write, {"name": name, "content": "original", "scope": "user"})
    assert not initial.get("is_error")
    path = config.MEMORY_DIR / "shared.md"
    version = files.version_of(path.read_text())
    entered, competing = Event(), Event()
    actual_read, actual_lock = files._read, longterm.memory_edit_lock

    def read(slug):
        snapshot = actual_read(slug)
        if ctx() is a.ctx:
            entered.set()
            assert competing.wait(5), "second writer did not enter"
        else:
            competing.set()  # also exposes the old path, which reads before locking
        return snapshot

    @contextmanager
    def lock():
        if ctx() is b.ctx:
            competing.set()
        with actual_lock() as directory:
            yield directory

    monkeypatch.setattr(files, "_read", read)
    monkeypatch.setattr(longterm, "memory_edit_lock", lock)
    base = {"name": name, "if_version": version}
    first = asyncio.create_task(call(a, files.memory_append, {**base, "text": "first append"}))
    assert await asyncio.to_thread(entered.wait, 5)
    tool, extra = {
        "append": (files.memory_append, {"text": "second append"}),
        "replace": (files.memory_str_replace, {"old_string": "original", "new_string": "new"}),
        "write": (files.memory_write, {"content": "new"}),
        "delete": (files.memory_delete, {}),
    }[competitor]
    accepted, rejected = await asyncio.gather(first, call(b, tool, {**base, **extra}))
    assert not accepted.get("is_error")
    assert rejected.get("is_error") and "stale" in rejected["content"][0]["text"]
    assert longterm.read_file(path)["body"] == b.store.get_memory(name)["body"]
    assert "first append" in b.store.get_memory(name)["body"]


async def test_delete_wins_before_stale_write_cannot_recreate(two):
    a, b = two["a"], two["b"]
    created = await call(a, files.memory_write, {"name": "shared", "content": "original", "scope": "user"})
    assert not created.get("is_error")
    path = config.MEMORY_DIR / "shared.md"
    version = files.version_of(path.read_text())
    deleted = await call(a, files.memory_delete, {"name": "shared", "if_version": version})
    assert not deleted.get("is_error")
    stale = await call(b, files.memory_write, {"name": "shared", "if_version": version, "content": "stale"})
    assert stale.get("is_error") and "stale" in stale["content"][0]["text"]
    assert not path.exists() and b.store.get_memory("shared") is None
    # Creation is still explicit and valid after rereading the missing file.
    fresh = await call(b, files.memory_write, {"name": "shared", "content": "fresh"})
    assert not fresh.get("is_error")
    assert longterm.read_file(path)["body"] == b.store.get_memory("shared")["body"]


async def test_skill_section_patches_serialize_read_modify_publish(two, monkeypatch):
    from dream.tools import skill_tools
    from dream.memory import skills

    a, b = two["a"], two["b"]
    b.store.project = a.key  # two windows editing the same project's skill
    saved = await call(a, skill_tools.skill_save, {"title": "Deploy", "slug": "deploy", "when_to_use": "Release", "steps": ["original"], "verification": "check"})
    assert not saved.get("is_error")
    entered, competing = Event(), Event()
    read_a, read_b, actual_lock = a.store.get_memory, b.store.get_memory, longterm.memory_edit_lock

    def first_read(slug):
        row = read_a(slug)
        if not entered.is_set():
            entered.set()
            assert competing.wait(5), "second patch did not enter"
        return row

    def second_read(slug):
        row = read_b(slug)
        competing.set()
        return row

    @contextmanager
    def lock():
        if ctx() is b.ctx:
            competing.set()
        with actual_lock() as directory:
            yield directory

    monkeypatch.setattr(a.store, "get_memory", first_read)
    monkeypatch.setattr(b.store, "get_memory", second_read)
    monkeypatch.setattr(longterm, "memory_edit_lock", lock)
    first = asyncio.create_task(call(a, skill_tools.skill_patch, {"slug": "deploy", "steps": ["new step"]}))
    assert await asyncio.to_thread(entered.wait, 5)
    results = await asyncio.gather(first, call(b, skill_tools.skill_patch, {"slug": "deploy", "pitfalls": ["new pitfall"]}))
    assert all(not result.get("is_error") for result in results)
    row = read_a("deploy")
    skill = skills.parse_skill("deploy", row["title"], row["body"])
    assert skill.steps == ["new step"] and skill.pitfalls == ["new pitfall"]
    assert longterm.read_file(config.MEMORY_DIR / "deploy.md")["body"] == row["body"]


@pytest.mark.parametrize("operation", ["save", "patch"])
async def test_skill_publishes_before_embedding_and_releases_edit_lock(two, monkeypatch, operation):
    from dream.tools import skill_tools

    a = two["a"]
    fields = {"title": "Deploy", "slug": "deploy", "when_to_use": "Release", "steps": ["original"], "verification": "check"}
    if operation == "patch":
        assert not (await call(a, skill_tools.skill_save, fields)).get("is_error")
    observed = []

    def embed(slug, title, body, **kwargs):
        assert not getattr(longterm._EDIT_LOCAL, "depth", 0), "embedding owns edit lock"
        assert a.store.get_memory(slug)["body"] == body
        assert longterm.read_file(config.MEMORY_DIR / f"{slug}.md")["body"] == body
        observed.append(slug)
        return False

    monkeypatch.setattr(a.store, "_store_embedding", embed)
    result = await call(a, skill_tools.skill_save, fields) if operation == "save" else await call(a, skill_tools.skill_patch, {"slug": "deploy", "steps": ["changed"]})
    assert not result.get("is_error") and observed == ["deploy"]
