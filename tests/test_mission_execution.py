import asyncio

import pytest

from dream.mission_execution import WorkspaceTools, workspace_digest
from dream.core.execution import ProcessResult


@pytest.mark.asyncio
async def test_shell_is_contained_and_permissions_are_exact(tmp_path):
    calls = []

    async def execute(argv, scope, **kwargs):
        calls.append((argv, scope, kwargs))
        return ProcessResult(0, b"ok")

    async def permission(name, args):
        return args["command"] == "printf ok"

    tools = WorkspaceTools(tmp_path, permission=permission, executor=execute)
    assert not (await tools.run_bash({"command": "printf ok"})).get("is_error")
    assert (await tools.run_bash({"command": "printf no"}))["is_error"]
    assert len(calls) == 1
    assert calls[0][0] == ["/bin/bash", "--noprofile", "--norc", "-c", "printf ok"]
    assert calls[0][1].workspace == tmp_path
    assert not calls[0][1].network
    assert calls[0][1].read_roots == ()


@pytest.mark.asyncio
async def test_writes_cannot_escape_or_modify_hardlinks(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "private"
    outside.write_text("private")
    (root / "escape").symlink_to(outside)
    (root / "hard").hardlink_to(outside)
    tools = WorkspaceTools(root)
    for path in ("../private", str(outside), "escape", "hard", ".git/config"):
        result = await tools.write_file({"path": path, "text": "changed"})
        assert result.get("is_error"), path
    assert outside.read_text() == "private"
    result = await tools.write_file({"path": "src/a.txt", "text": "hello"})
    assert not result.get("is_error")
    assert (root / "src/a.txt").read_text() == "hello"


@pytest.mark.asyncio
async def test_restricted_paths_refuse_shell_and_other_writes(tmp_path):
    tools = WorkspaceTools(tmp_path, allowed_paths=lambda: ["src"])
    assert (await tools.write_file({"path": "other.txt", "text": "x"}))["is_error"]
    assert (await tools.run_bash({"command": "true"}))["is_error"]
    assert not (await tools.write_file({"path": "src/file", "text": "x"})).get(
        "is_error"
    )


def test_digest_changes_for_content_and_rejects_symlinks(tmp_path):
    (tmp_path / "f").write_text("before")
    before = workspace_digest(tmp_path)
    (tmp_path / "f").write_text("after")
    assert workspace_digest(tmp_path) != before
    (tmp_path / "link").symlink_to("f")
    with pytest.raises(ValueError):
        workspace_digest(tmp_path)


@pytest.mark.asyncio
async def test_contained_cancel_propagates_and_does_not_retry(tmp_path):
    started = asyncio.Event()
    finished = asyncio.Event()

    async def execute(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    async def permit(*args):
        return True

    tools = WorkspaceTools(tmp_path, permission=permit, executor=execute)
    task = asyncio.create_task(tools.run_bash({"command": "sleep 10"}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.asyncio
async def test_acceptance_fails_exit_error_and_changed_reviewed_code(tmp_path):
    from dream.mission_execution import execute_acceptance

    (tmp_path / "source.py").write_text("original")
    evidence = []

    async def failed(argv, scope, **kwargs):
        return ProcessResult(1, b"failed")

    command = {"argv": ["false"], "timeout": 3}
    assert not await execute_acceptance(
        [command], lambda: True, tmp_path, executor=failed, emit=evidence.append
    )
    assert evidence[-1]["commands"][0]["exit_code"] == 1

    async def changes_code(argv, scope, **kwargs):
        (tmp_path / "source.py").write_text("changed")
        return ProcessResult(0, b"ok")

    assert not await execute_acceptance(
        [command], lambda: True, tmp_path, executor=changes_code
    )


@pytest.mark.asyncio
async def test_acceptance_real_contained_command_allows_generated_cache(tmp_path):
    from dream.mission_execution import execute_acceptance

    (tmp_path / "source.txt").write_text("checked")
    evidence = []
    command = {
        "argv": [
            "/bin/sh",
            "-c",
            "mkdir -p __pycache__; printf cache > __pycache__/test.pyc; test -f source.txt",
        ],
        "timeout": 5,
    }
    assert await execute_acceptance(
        [command], lambda: True, tmp_path, emit=evidence.append
    )
    assert (tmp_path / "__pycache__" / "test.pyc").read_text() == "cache"
    assert evidence[0]["commands"][0]["exit_code"] == 0


@pytest.mark.asyncio
async def test_nested_root_symlink_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "workspace").mkdir()
    (tmp_path / "alias").symlink_to(real, target_is_directory=True)
    tools = WorkspaceTools(real / "workspace")
    # Simulate an admitted ancestor changing after construction.
    tools.workspace = tmp_path / "alias" / "workspace"
    assert (await tools.write_file({"path": "f", "text": "x"}))["is_error"]


def test_digest_bounds_empty_directories_and_unfiltered_entries(tmp_path, monkeypatch):
    import dream.mission_execution as execution

    for i in range(4):
        (tmp_path / f"dir{i}").mkdir()
    monkeypatch.setattr(execution, "MAX_TREE_DIRS", 3)
    with pytest.raises(ValueError, match="directory evidence"):
        workspace_digest(tmp_path)
    monkeypatch.setattr(execution, "MAX_TREE_DIRS", 20)
    monkeypatch.setattr(execution, "MAX_TREE_ENTRIES", 3)
    with pytest.raises(ValueError, match="entry evidence"):
        workspace_digest(tmp_path)


def test_digest_preserves_nested_memory_source_but_excludes_root_private_memory(
    tmp_path,
):
    source = tmp_path / "dream" / "memory"
    source.mkdir(parents=True)
    (source / "store.py").write_text("original source")
    private = tmp_path / "memory"
    private.mkdir(exist_ok=True)
    (private / "private.txt").write_text("private")
    first = workspace_digest(tmp_path)
    (private / "private.txt").write_text("other private")
    assert workspace_digest(tmp_path) == first
    (source / "store.py").write_text("changed source")
    assert workspace_digest(tmp_path) != first


@pytest.mark.asyncio
async def test_readonly_assessment_reads_and_lists_only_assigned_union(tmp_path):
    from dream.mission_execution import WorkspaceTools

    (tmp_path / "team-a.txt").write_text("a")
    (tmp_path / "team-b.txt").write_text("b")
    (tmp_path / "other.txt").write_text("not assigned")
    tools = WorkspaceTools(tmp_path, read_paths=lambda: ["team-a.txt", "team-b.txt"])
    assert not (await tools.read_file({"path": "team-a.txt"}))["is_error"]
    assert not (await tools.read_file({"path": "team-b.txt"}))["is_error"]
    assert (await tools.read_file({"path": "other.txt"}))["is_error"]
    names = (await tools.list_files({}))["content"][0]["text"]
    assert "team-a.txt" in names and "team-b.txt" in names and "other.txt" not in names


@pytest.mark.asyncio
async def test_workspace_listing_bounds_empty_directories(tmp_path, monkeypatch):
    import dream.mission_execution as execution

    for i in range(12):
        (tmp_path / f"dir-{i}").mkdir()
    monkeypatch.setattr(execution, "MAX_TREE_ENTRIES", 5)
    result = await execution.WorkspaceTools(tmp_path).list_files({})
    assert "Listing bounded" in result["content"][0]["text"]
