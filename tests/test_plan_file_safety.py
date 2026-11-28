"""Plan persistence must not read or overwrite targets outside the workspace."""
import asyncio
import os
from pathlib import Path

import pytest

from dream.tools import project
from dream.tools.context import ToolContext, bind_context


def test_plan_reader_rejects_device_without_opening_it(monkeypatch):
    device = Path("/dev/null")
    if not device.exists():
        pytest.skip("POSIX null device unavailable")
    original_open = project.os.open

    def no_device_open(name, *args, **kwargs):
        assert name != "null"
        return original_open(name, *args, **kwargs)

    monkeypatch.setattr(project.os, "open", no_device_open)
    assert project.plan_lessons(device) == []


def update(workspace, **extra):
    context = ToolContext(store=None, working=None, browser=None, session_id="plan-safety",
                          workspace=workspace)
    with bind_context(context):
        return asyncio.run(project.update_plan.handler({
            "phases": [{"name": "Build", "status": "pending"}], **extra}))


@pytest.mark.parametrize("lessons", [None, []])
def test_update_rejects_symlink_without_reading_or_writing_target(tmp_path, lessons):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "private.md"
    outside.write_text("## Lessons\n- private secret\n")
    (workspace / "PLAN.md").symlink_to(outside)
    result = update(workspace, lessons=lessons)
    assert result.get("is_error")
    assert outside.read_text() == "## Lessons\n- private secret\n"
    assert project.plan_lessons(workspace / "PLAN.md") == []


def test_lessons_reject_hardlink(tmp_path):
    outside = tmp_path / "private.md"
    outside.write_text("## Lessons\n- private secret\n")
    path = tmp_path / "PLAN.md"
    os.link(outside, path)
    assert project.plan_lessons(path) == []
    assert update(tmp_path).get("is_error")
    assert outside.read_text() == "## Lessons\n- private secret\n"


@pytest.mark.parametrize("kind", ["fifo", "directory", "dangling", "socket"])
def test_nonregular_plans_fail_without_blocking(tmp_path, kind):
    import socket

    path = tmp_path / "PLAN.md"
    sock = None
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    elif kind == "dangling":
        path.symlink_to(tmp_path / "missing")
    else:
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(str(path))
    try:
        assert project.plan_lessons(path) == []
        assert update(tmp_path).get("is_error")
    finally:
        if sock:
            sock.close()


def test_symlinked_parent_and_workspace_are_rejected(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "workspace").mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    assert update(link).get("is_error")
    assert update(link / "workspace").get("is_error")
    assert not (real / "PLAN.md").exists()
    assert not (real / "workspace" / "PLAN.md").exists()


def test_regular_save_retains_lessons_permissions_and_is_atomic(tmp_path):
    path = tmp_path / "PLAN.md"
    path.write_text("## Lessons\n- keep this\n")
    path.chmod(0o640)
    with path.open() as original:
        assert not update(tmp_path).get("is_error")
        assert original.read() == "## Lessons\n- keep this\n"
    assert project.plan_lessons(path) == ["keep this"]
    assert path.stat().st_mode & 0o777 == 0o640
    assert not list(tmp_path.glob(".PLAN-*.tmp"))


def test_failed_replace_keeps_existing_plan_and_cache(tmp_path, monkeypatch):
    path = tmp_path / "PLAN.md"
    path.write_text("owner content")
    project._LAST_PLAN.pop(str(tmp_path), None)

    def fail(*args, **kwargs):
        raise OSError("fixture disk failure")

    monkeypatch.setattr(project.os, "replace", fail)
    assert update(tmp_path).get("is_error")
    assert path.read_text() == "owner content"
    assert str(tmp_path) not in project._LAST_PLAN
    assert not list(tmp_path.glob(".PLAN-*.tmp"))


@pytest.mark.parametrize("swap", ["file", "symlink", "workspace", "parent"])
def test_changes_during_save_never_overwrite_replacement(tmp_path, monkeypatch, swap):
    parent = tmp_path / "parent"
    parent.mkdir()
    workspace = parent / "workspace"
    workspace.mkdir()
    path = workspace / "PLAN.md"
    path.write_text("original")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "PLAN.md").write_text("outside content")
    real_fsync = project.os.fsync

    def change(fd):
        real_fsync(fd)
        if swap == "file":
            path.write_text("new owner content")
        elif swap == "symlink":
            path.unlink()
            path.symlink_to(outside / "PLAN.md")
        elif swap == "workspace":
            workspace.rename(parent / "moved")
            workspace.symlink_to(outside, target_is_directory=True)
        else:
            parent.rename(tmp_path / "moved")
            parent.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(project.os, "fsync", change)
    assert update(workspace).get("is_error")
    assert (outside / "PLAN.md").read_text() == "outside content"
    if swap == "file":
        assert path.read_text() == "new owner content"
    assert not list(tmp_path.rglob(".PLAN-*.tmp"))


def test_concurrent_writer_reports_busy_then_retry_retains_latest_lessons(tmp_path):
    import fcntl

    path = tmp_path / "PLAN.md"
    path.write_text("## Lessons\n- original\n")
    with project._plan_directory(tmp_path) as directory:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert update(tmp_path).get("is_error")
        path.write_text("## Lessons\n- latest owner lesson\n")
    assert not update(tmp_path).get("is_error")
    assert project.plan_lessons(path) == ["latest owner lesson"]


def test_bounded_reads_detect_growth_and_oversized_writes(tmp_path, monkeypatch):
    path = tmp_path / "PLAN.md"
    path.write_text("## Lessons\n- original\n")
    monkeypatch.setattr(project, "_PLAN_MAX_BYTES", 128)
    real_read = project.os.read
    count = 0

    def growing(fd, size):
        nonlocal count
        count += 1
        assert size <= 129
        with path.open("a") as stream:
            stream.write("x" * 200)
        return real_read(fd, size)

    with monkeypatch.context() as patch:
        patch.setattr(project.os, "read", growing)
        assert project.plan_lessons(path) == []
    assert count == 1
    assert update(tmp_path).get("is_error")
    path.unlink()
    assert update(tmp_path, title="x" * 200).get("is_error")
    assert not path.exists()


def test_resume_excerpt_does_not_read_link_target(tmp_path):
    from dream.tui.app import _plan_excerpt

    secret = tmp_path / "secret"
    secret.write_text("## Lessons\n- private secret\n")
    path = tmp_path / "PLAN.md"
    path.symlink_to(secret)
    assert _plan_excerpt(path) == []


@pytest.mark.parametrize("replacement", ["fifo", "symlink"])
def test_swap_between_stat_and_open_is_rejected(tmp_path, monkeypatch, replacement):
    path = tmp_path / "PLAN.md"
    path.write_text("old plan")
    secret = tmp_path / "secret"
    secret.write_text("## Lessons\n- private secret\n")
    original_open = project.os.open
    swapped = False

    def swap(name, flags, *args, **kwargs):
        nonlocal swapped
        if name == "PLAN.md" and not swapped:
            swapped = True
            path.unlink()
            if replacement == "fifo":
                os.mkfifo(path)
            else:
                path.symlink_to(secret)
        return original_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(project.os, "open", swap)
    assert project.plan_lessons(path) == []
    assert swapped
    assert secret.read_text() == "## Lessons\n- private secret\n"
