"""Content search must not wait on pipes or silently follow substituted paths."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX named pipes")
def test_grep_finishes_with_unopened_fifo_before_matching_document(tmp_path):
    os.mkfifo(tmp_path / "a-events.fifo")
    (tmp_path / "z-guide.md").write_text("Whiteboard explainer\n")
    script = """
import re, sys
from pathlib import Path
from dream.tools.files import _grep
root = Path(sys.argv[1])
print(_grep(re.compile('whiteboard', re.I), root, root))
"""
    # run() kills and reaps ONLY this owned reproduction child if the old bug hangs.
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True, text=True, timeout=5, check=True,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert "z-guide.md:1" in result.stdout
    assert "special" in result.stdout.lower()


@pytest.mark.parametrize("replacement", ["fifo", "symlink", "parent_symlink"])
def test_candidate_replacement_cannot_block_or_follow_outside(tmp_path, replacement):
    folder = tmp_path / "inside"
    folder.mkdir()
    (folder / "a.md").write_text("needle original\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.md").write_text("needle OUTSIDE-SENTINEL\n")
    script = r'''
import os, re, sys
from pathlib import Path
from dream.tools import files
root = Path(sys.argv[1]) / 'inside'
kind = sys.argv[2]
original = files._iter_files

def replaced_candidates(path, errors=None):
    for candidate in original(path, errors):
        if kind == 'parent_symlink':
            root.rename(root.with_name('old-inside'))
            root.symlink_to(root.with_name('outside'), target_is_directory=True)
        else:
            candidate.unlink()
            if kind == 'fifo':
                os.mkfifo(candidate)
            else:
                candidate.symlink_to(root.with_name('outside') / 'a.md')
        yield candidate
files._iter_files = replaced_candidates
print(files._grep(re.compile('needle'), root, root))
'''
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), replacement],
        capture_output=True, text=True, timeout=5, check=True,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert "OUTSIDE-SENTINEL" not in result.stdout
    assert "> 1:" not in result.stdout
    assert "skipped" in result.stdout and "incomplete" in result.stdout


def test_symlink_file_directory_and_explicit_root_are_not_followed(tmp_path):
    import re
    from dream.tools.files import _grep
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("needle OUTSIDE-SENTINEL\n")
    (workspace / "a.md").symlink_to(outside / "secret.md")
    (workspace / "linked-dir").symlink_to(outside, target_is_directory=True)
    rx = re.compile("needle")
    for root in (workspace, workspace / "a.md", workspace / "linked-dir",
                 workspace / "linked-dir" / "secret.md"):
        result = _grep(rx, root, workspace)
        assert "OUTSIDE-SENTINEL" not in result and "> 1:" not in result
        assert "skipped" in result and "incomplete" in result


def test_binaries_and_oversized_files_report_skips_with_no_false_complete_search(tmp_path):
    import re
    from dream.tools.files import _grep, _GREP_MAX_BYTES
    (tmp_path / "a.bin").write_bytes(b"needle\x00binary")
    with (tmp_path / "b.md").open("wb") as stream:
        stream.write(b"needle\n")
        stream.truncate(_GREP_MAX_BYTES + 1)
    result = _grep(re.compile("needle"), tmp_path, tmp_path)
    assert "incomplete" in result
    assert "1 binary files" in result and "1 files over 2 MiB" in result
    assert "> 1:" not in result


def test_file_growth_after_fstat_is_bounded_and_reported(tmp_path, monkeypatch):
    from dream.tools import files
    path = tmp_path / "growing.md"
    path.write_text("initial")
    original_fstat = files.os.fstat
    original_read = files.os.read
    read_bytes = 0

    def grow(fd):
        info = original_fstat(fd)
        with path.open("wb") as stream:
            stream.write(b"needle\n")
            stream.truncate(files._GREP_MAX_BYTES + 4096)
        return info

    def counted_read(fd, size):
        nonlocal read_bytes
        chunk = original_read(fd, size)
        read_bytes += len(chunk)
        return chunk

    monkeypatch.setattr(files.os, "fstat", grow)
    monkeypatch.setattr(files.os, "read", counted_read)
    data, reason = files._grep_read(path)
    assert data is None and reason == "files over 2 MiB"
    assert read_bytes == files._GREP_MAX_BYTES + 1


def test_fstat_admits_regular_descriptor_after_pathname_changed(tmp_path, monkeypatch):
    from dream.tools import files
    path = tmp_path / "regular.md"
    path.write_text("needle stable descriptor")
    original_open = files.os.open
    replaced = False

    def swap_after_open(name, flags, **kwargs):
        nonlocal replaced
        fd = original_open(name, flags, **kwargs)
        if name == path.name and not replaced:
            replaced = True
            path.unlink()
            os.mkfifo(path)
        return fd

    monkeypatch.setattr(files.os, "open", swap_after_open)
    assert files._grep_read(path) == (b"needle stable descriptor", None)
    assert replaced


def test_regular_file_exact_limit_is_searchable(tmp_path):
    from dream.tools.files import _grep_read, _GREP_MAX_BYTES
    path = tmp_path / "boundary.md"
    path.write_bytes(b"a" * _GREP_MAX_BYTES)
    data, reason = _grep_read(path)
    assert reason is None and len(data) == _GREP_MAX_BYTES


def test_file_cap_and_match_cap_remain_visible(tmp_path, monkeypatch):
    import re
    from dream.tools import files
    for name in ("a", "b", "c"):
        (tmp_path / name).write_text("needle\n" * 3 if name == "c" else "empty\n")
    monkeypatch.setattr(files, "_GREP_MAX_FILES", 2)
    result = files._grep(re.compile("needle"), tmp_path, tmp_path)
    assert "No matches" in result and "incomplete" in result and "stopped after 2" in result
    result = files._grep(re.compile("needle"), tmp_path / "c", tmp_path, head_limit=2)
    assert result.count("c:") == 2 and "capped at 2 matches" in result


@pytest.fixture
def tool_workspace(tmp_path):
    from dream.tools.context import ToolContext, bind_context
    context = ToolContext(None, None, None, "grep-special-test", workspace=tmp_path)
    with bind_context(context):
        yield tmp_path


@pytest.mark.asyncio
async def test_actual_handler_honors_live_call_glob_and_head_limit(tool_workspace):
    from dream.tools.files import grep
    root = tool_workspace
    os.mkfifo(root / "a.fifo")
    (root / "b.txt").write_text("Whiteboard wrong extension")
    (root / "docs").mkdir()
    (root / "docs" / "guide.md").write_text("préface\none\nWHITEBOARD animé\nfour\nfive\nwhiteboard second\n")
    result = await grep.handler({"pattern": "whiteboard", "-i": True, "glob": "*.md", "head_limit": 1})
    assert not result.get("is_error")
    text = result["content"][0]["text"]
    assert "docs/guide.md:3" in text and "1: préface" in text and "5: five" in text
    assert "b.txt" not in text and "second" not in text and "capped at 1" in text
    result = await grep.handler({"pattern": "whiteboard", "glob": "docs/*.md"})
    assert result["content"][0]["text"].count("docs/guide.md:") == 2


@pytest.mark.asyncio
async def test_actual_handler_refuses_explicit_symlink_without_resolving_it(tool_workspace):
    from dream.tools.files import grep
    root = tool_workspace
    (root / "original.md").write_text("needle SECRET-TARGET")
    (root / "alias.md").symlink_to(root / "original.md")
    result = await grep.handler({"pattern": "needle", "path": "alias.md"})
    text = result["content"][0]["text"]
    assert "SECRET-TARGET" not in text and "symlinks" in text and "incomplete" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    {}, {"pattern": 3}, {"pattern": "x" * 4097}, {"pattern": "("},
    {"pattern": "x", "path": 4}, {"pattern": "x", "path": "a\x00b"},
    {"pattern": "x", "glob": 5}, {"pattern": "x", "glob": ""},
    {"pattern": "x", "glob": "x" * 1025},
    {"pattern": "x", "head_limit": True}, {"pattern": "x", "head_limit": 0},
    {"pattern": "x", "head_limit": 101}, {"pattern": "x", "head_limit": "2"},
    {"pattern": "x", "-i": False}, {"pattern": "x", "-i": 1},
    {"pattern": "x", "output_mode": "files_with_matches"},
])
async def test_invalid_or_unknown_inputs_fail_without_searching(tool_workspace, monkeypatch, args):
    from dream.tools import files

    def unexpected_search(*args, **kwargs):
        pytest.fail("invalid input reached filesystem search")

    monkeypatch.setattr(files, "_grep", unexpected_search)
    assert (await files.grep.handler(args)).get("is_error")


@pytest.mark.parametrize("replacement", ["fifo", "symlink"])
def test_leaf_replaced_at_open_is_admitted_by_descriptor_not_stale_stat(tmp_path, replacement):
    (tmp_path / "candidate.md").write_text("needle original")
    (tmp_path / "outside.md").write_text("needle OUTSIDE-SENTINEL")
    script = r'''
import os, sys
from pathlib import Path
from dream.tools import files
path = Path(sys.argv[1]) / 'candidate.md'
kind = sys.argv[2]
original_open = os.open
replaced = False

def replacement_open(name, flags, **kwargs):
    global replaced
    if name == path.name and not replaced:
        replaced = True
        path.unlink()
        if kind == 'fifo':
            os.mkfifo(path)
        else:
            path.symlink_to(path.with_name('outside.md'))
    return original_open(name, flags, **kwargs)
files.os.open = replacement_open
data, reason = files._grep_read(path)
assert replaced, 'race hook did not run'
assert data is None and reason, (data, reason)
print(reason)
'''
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), replacement],
        capture_output=True, text=True, timeout=5, check=True,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert "special" in result.stdout and "OUTSIDE-SENTINEL" not in result.stdout


def test_read_error_closes_owned_file_descriptor(tmp_path, monkeypatch):
    from dream.tools import files
    path = tmp_path / "a.md"
    path.write_text("needle")
    original_read = files.os.read
    captured = []

    def failed_read(fd, size):
        captured.append(fd)
        raise PermissionError("fixture read error")

    monkeypatch.setattr(files.os, "read", failed_read)
    assert files._grep_read(path) == (None, "unreadable files")
    assert len(captured) == 1
    with pytest.raises(OSError):
        original_read(captured[0], 1)
