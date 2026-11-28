"""Enablement checks reuse one parse per state of the settings file (DREAM-513)."""
from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace

import pytest

from dream import extensions


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DREAM_EXTENSION_SETTINGS", str(tmp_path / "config" / "extensions.json"))
    monkeypatch.setattr(extensions, "_RUNTIME", {})
    monkeypatch.setattr(extensions, "_USAGE_WARNINGS", [])
    monkeypatch.setattr(extensions, "_CACHE", None)


def _counted(monkeypatch, name):
    """Count calls to one of the module's own readers without changing what it does."""
    calls = []
    original = getattr(extensions, name)

    def counting(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(extensions, name, counting)
    return calls


def _write(data):
    path = extensions.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, **data}))
    return path


def _tools():
    # The audited shape: 239 tools, 139 of them MCP-named and so checked twice (378 checks).
    return ([SimpleNamespace(name=f"plain_{i:03d}") for i in range(100)]
            + [SimpleNamespace(name=f"srv{i % 12}__remote_{i:03d}") for i in range(139)])


def test_one_filter_pass_parses_once_and_an_aged_file_costs_one_stat_per_check(monkeypatch):
    path = _write({"overrides": {"tool:plain_003": False, "mcp:srv7": False}})
    parses, opens = _counted(monkeypatch, "_parse"), _counted(monkeypatch, "_open_settings")
    tools = _tools()
    monkeypatch.setattr(extensions, "_SETTLE_NS", 10 ** 18)  # a file that was only just written
    assert len(extensions.filter_tools(tools)) == 227
    # Its timestamps prove nothing yet, so each check compared the bytes. None parsed them again.
    assert len(parses) == 1 and len(opens) == 378
    assert all(extensions.tool_enabled(tools[0]) for _ in range(500)) and len(parses) == 1

    monkeypatch.setattr(extensions, "_SETTLE_NS", 0)  # the same file two seconds later
    assert extensions.tool_enabled(tools[0])
    del opens[:]
    stats = []
    real_stat = os.stat

    def counting_stat(target, *args, **kwargs):
        if isinstance(target, (str, os.PathLike)) and os.fspath(target) == str(path):
            stats.append(target)
        return real_stat(target, *args, **kwargs)

    monkeypatch.setattr(extensions.os, "stat", counting_stat)
    assert len(extensions.filter_tools(tools)) == 227
    assert len(stats) == 378 and not opens and len(parses) == 1


def test_a_write_is_seen_by_the_next_read_even_when_stat_cannot_tell(monkeypatch):
    # The worst filesystem: every state of the file looks the same and already aged, so only
    # the writer's own notice can keep a read-after-write honest.
    monkeypatch.setattr(extensions, "_signature", lambda info: ("blind",))
    monkeypatch.setattr(extensions, "_SETTLE_NS", 0)
    assert extensions.is_enabled("tool:alpha")
    for _ in range(5):
        assert extensions.set_enabled("tool:alpha", False)["enabled"] is False
        assert not extensions.is_enabled("tool:alpha")
        assert extensions.settings()["overrides"] == {"tool:alpha": False}
        assert extensions.set_enabled("tool:alpha", True)["enabled"] is True
        assert extensions.is_enabled("tool:alpha")
    for count in range(1, 6):
        assert extensions.record_usage("tool:alpha", "attempted")
        assert extensions.usage("tool:alpha")["counts"] == {"attempted": count}
    extensions.clear_override("tool:alpha")
    assert extensions.settings()["overrides"] == {}


def test_an_outside_change_is_seen_by_the_next_check(monkeypatch):
    path = _write({"overrides": {"tool:alpha": False}})
    assert not extensions.is_enabled("tool:alpha")
    # Rewritten in place with the same size and its old mtime put back: only the bytes differ.
    before = path.stat()
    path.write_text(json.dumps({"version": 1, "overrides": {"tool:alpha": True}}).replace("true", "true "))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
    assert extensions.is_enabled("tool:alpha")

    # Once a file has aged, one stat decides: a new size or a new mtime is enough.
    monkeypatch.setattr(extensions, "_SETTLE_NS", 0)
    assert extensions.is_enabled("tool:alpha")
    opens = _counted(monkeypatch, "_open_settings")
    assert extensions.is_enabled("tool:alpha") and not opens
    path.write_text(json.dumps({"version": 1, "overrides": {"tool:alpha": False, "tool:beta": False}}))
    assert not extensions.is_enabled("tool:alpha") and len(opens) == 1
    stamp = path.stat()
    path.write_text(json.dumps({"version": 1, "overrides": {"tool:alpha": False, "tool:beta": True}}).replace(
        "true", "true "))
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns - 5_000_000_000))
    assert path.stat().st_size == stamp.st_size and extensions.is_enabled("tool:beta")
    # Another process publishes the way this module does: a new file moved over the old one.
    incoming = path.with_name("incoming.json")
    incoming.write_text(json.dumps({"version": 1, "overrides": {"tool:alpha": True}}))
    os.replace(incoming, path)
    assert extensions.is_enabled("tool:alpha")


def test_a_missing_file_gives_defaults_and_its_creation_and_removal_are_seen(monkeypatch):
    path = extensions.settings_path()
    opens = _counted(monkeypatch, "_open_settings")
    assert extensions.settings() == extensions._empty()
    assert all(extensions.is_enabled(f"tool:t{i}") for i in range(50)) and not extensions.is_enabled("hook:h")
    # Absence is remembered like any other state, and reading never creates anything.
    assert len(opens) == 1 and not path.parent.exists()
    _write({"overrides": {"tool:t1": False}})
    assert not extensions.is_enabled("tool:t1") and extensions.is_enabled("tool:t2")
    path.unlink()
    assert extensions.is_enabled("tool:t1") and extensions.settings() == extensions._empty()


@pytest.mark.parametrize("present", [False, True])
def test_changing_a_returned_value_changes_no_later_read(present):
    if present:
        _write({"overrides": {"tool:alpha": True}, "future": {"keep": [1, {"x": 2}]}, "usage": {"tool:alpha": {
            "counts": {"completed": 2}, "first_observed_at": "then", "last_observed_at": "now"}}})
    expected = extensions.settings()
    data = extensions.settings()
    assert data == expected and data is not expected
    data["overrides"]["tool:alpha"] = False
    data["overrides"]["mcp:added"] = False
    data["usage"].clear()
    data["hooks"]["planted"] = {"command": ["/bin/true"]}
    data.setdefault("future", {}).setdefault("keep", []).append("changed")
    del data["trusted_modules"]
    extensions.usage("tool:alpha")["counts"]["completed"] = 99
    assert extensions.settings() == expected
    assert extensions.is_enabled("tool:alpha") and extensions.is_enabled("mcp:added")
    assert extensions.usage("tool:alpha")["counts"] == ({"completed": 2} if present else {})


def test_an_invalid_file_is_parsed_once_keeps_denying_and_its_repair_is_seen(monkeypatch):
    path = extensions.settings_path()
    path.parent.mkdir(parents=True)
    path.write_text("{")
    parses = _counted(monkeypatch, "_parse")
    for _ in range(30):
        assert not extensions.is_enabled("tool:alpha")
        with pytest.raises(extensions.SettingsError, match="settings invalid"):
            extensions.settings()
    assert len(parses) == 1
    # A writer never trusts what readers remembered: it reads for itself and still refuses.
    with pytest.raises(extensions.SettingsError):
        extensions.set_enabled("tool:alpha", True)
    assert len(parses) == 2 and path.read_text() == "{"
    path.write_text('{"version": 1}')
    assert extensions.is_enabled("tool:alpha") and extensions.settings()["overrides"] == {}


def test_a_file_larger_than_its_reported_size_is_still_read_whole(monkeypatch):
    # The read asks for the size fstat reports; a file that grew, or a filesystem that
    # under-reports, must not lose its tail.
    path = _write({"overrides": {"tool:alpha": False}, "pad": "x" * 5000})
    real, size = os.fstat, path.stat().st_size

    def shrunk(fd):
        info = real(fd)
        if info.st_size != size:
            return info
        return SimpleNamespace(st_mode=info.st_mode, st_size=7, st_dev=info.st_dev, st_ino=info.st_ino,
                               st_mtime_ns=info.st_mtime_ns, st_ctime_ns=info.st_ctime_ns)

    monkeypatch.setattr(extensions.os, "fstat", shrunk)
    assert extensions.settings()["pad"] == "x" * 5000 and not extensions.is_enabled("tool:alpha")
    extensions.set_enabled("tool:alpha", True)
    assert extensions.is_enabled("tool:alpha") and extensions.settings()["pad"] == "x" * 5000


def test_readers_in_threads_see_whole_states_while_a_writer_publishes():
    def publish(flag):
        with extensions._transaction() as data:
            data["overrides"]["tool:left"] = data["overrides"]["tool:right"] = flag

    publish(True)
    stop, failures = threading.Event(), []

    def read():
        try:
            while not stop.is_set():
                data = extensions.settings()
                assert data["overrides"]["tool:left"] is data["overrides"]["tool:right"]
                data["overrides"]["tool:left"] = "scribbled on a private copy"
                assert extensions.is_enabled("tool:left") in (True, False)
        except Exception as exc:  # reported by the assertion below, in the main thread
            failures.append(repr(exc))

    readers = [threading.Thread(target=read) for _ in range(6)]
    for reader in readers:
        reader.start()
    try:
        for index in range(60):
            publish(index % 2 == 0)
            assert extensions.is_enabled("tool:left") is (index % 2 == 0)
    finally:
        stop.set()
        for reader in readers:
            reader.join(10)
    assert not failures
    assert extensions.settings()["overrides"] == {"tool:left": False, "tool:right": False}
