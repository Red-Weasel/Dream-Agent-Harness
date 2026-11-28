"""Raw captures stay local even after force-add or a standalone source rebuild."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tomllib
import zipfile

import pytest

import test_distribution_audit as wheel_tests
from test_source_distribution_privacy import auditor, build_env, fixture_members, write_archive


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/audit_raw_privacy.py"
PRIVATE = [
    ".dream/raw/provider/session.jsonl", "raw/session.jsonl", "nested/raw/session.jsonl",
    "dream/gui/static/raw/capture.jsonl", "skills/coding/raw/prompt.txt",
    "data/raw-trace.json", "raw-trace.json", "dream/resources/raw-trace.json",
]
CANARY = b"Synthetic private capture CANARY-399; no real user data."


def raw_auditor():
    spec = importlib.util.spec_from_file_location("raw_audit_fixture", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build(source, destination, kind):
    destination.mkdir()
    # Reuse cached build dependencies read-only; uv's lock/cache writes belong
    # to this disposable fixture, never the user's package cache.
    env = build_env()
    env["UV_CACHE_DIR"] = str(destination.parent / "build-cache")
    result = subprocess.run([
        "uv", "build", "--offline", "--no-build-isolation", "--python", sys.executable,
        f"--{kind}", "--out-dir", str(destination), str(source),
    ], capture_output=True, text=True, timeout=120, env=env)
    assert result.returncode == 0, result.stderr
    return next(destination.glob("*.whl" if kind == "wheel" else "*.tar.gz"))


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.fixture
def repository(tmp_path):
    git(tmp_path, "init", "--quiet")
    (tmp_path / ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
    (tmp_path / "raw_trace.py").write_text("# Public implementation, not captured content.\n")
    git(tmp_path, "add", ".gitignore", "raw_trace.py")
    return tmp_path


@pytest.mark.parametrize("name", PRIVATE)
def test_private_capture_is_ignored_and_force_add_is_rejected_without_disclosure(repository, name):
    path = repository / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(CANARY)
    git(repository, "check-ignore", "--", name)
    # Untracked, ignored captures are permitted in the private working copy.
    assert raw_auditor().audit(repository)["raw_privacy_audit"] == "passed"
    git(repository, "add", "--force", "--", name)
    before = (repository / ".git/index").read_bytes()
    result = subprocess.run([sys.executable, str(SCRIPT), str(repository)], capture_output=True)
    assert result.returncode == 1
    assert b"release blocked" in result.stderr
    assert name.encode() not in result.stderr and CANARY not in result.stderr
    assert str(repository).encode() not in result.stderr
    assert result.stdout == b""
    assert (repository / ".git/index").read_bytes() == before
    assert path.read_bytes() == CANARY


def test_audit_checks_tracked_paths_even_when_file_missing_from_worktree(repository):
    path = repository / "raw/private\nname.jsonl"
    path.parent.mkdir()
    path.write_bytes(CANARY)
    git(repository, "add", "--force", "--", path.relative_to(repository).as_posix())
    git(repository, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Synthetic privacy fixture")
    path.unlink()
    with pytest.raises(ValueError, match="release blocked"):
        raw_auditor().audit(repository)


def test_public_implementation_and_unrelated_index_override_are_safe(repository, monkeypatch):
    # Raw_trace.py must ship; an inherited empty index must not hide a force-add.
    assert raw_auditor().audit(repository)["indexed_paths"] == 2
    path = repository / "raw-trace.json"
    path.write_bytes(CANARY)
    git(repository, "add", "--force", "--", path.name)
    monkeypatch.setenv("GIT_INDEX_FILE", str(repository / "nonexistent-index"))
    with pytest.raises(ValueError, match="release blocked"):
        raw_auditor().audit(repository)


def test_subdirectory_cannot_accidentally_audit_parent_repository(repository):
    nested = repository / "nested"
    nested.mkdir()
    with pytest.raises(ValueError, match="checkout root"):
        raw_auditor().audit(nested)


@pytest.mark.parametrize("name", [
    "dream/raw/private.jsonl", "dream/resources/nested/raw/private.txt",
    "dream/raw-trace.json", "dream/resources/RAW/private.jsonl", "dream/RAW-TRACE.JSON",
])
def test_both_archive_auditors_reject_raw_paths_with_generic_errors(tmp_path, name):
    wheel, _ = wheel_tests.DistributionAuditTests().audit([name])
    assert wheel.returncode != 0
    assert "Private raw capture" in wheel.stderr
    assert name not in wheel.stderr
    archive = tmp_path / "source.tar.gz"
    members = fixture_members()
    members[name] = CANARY
    write_archive(archive, members)
    with pytest.raises(ValueError, match="Private raw capture") as error:
        auditor().audit(archive, ROOT)
    assert name not in str(error.value)


def test_both_archive_auditors_allow_raw_trace_source(tmp_path):
    wheel, _ = wheel_tests.DistributionAuditTests().audit(["dream/core/raw_trace.py"])
    assert wheel.returncode == 0, wheel.stderr
    archive = tmp_path / "source.tar.gz"
    members = fixture_members()
    members["dream/core/raw_trace.py"] = b"# Public source fixture.\n"
    write_archive(archive, members)
    assert auditor().audit(archive, ROOT)["source_audit"] == "passed"


def test_real_offline_builds_exclude_raw_canaries_without_gitignore(tmp_path):
    # Copy the real build selection/exclusion contract into a synthetic project.
    # No owner capture, private example, credentials or repository history copied.
    source = tmp_path / "source"
    source.mkdir()
    project = (ROOT / "pyproject.toml").read_bytes()
    (source / "pyproject.toml").write_bytes(project)
    (source / ".gitignore").write_text("# Deliberately no ignore rules.\n")
    (source / "uv.lock").write_text("# Offline synthetic source fixture.\n")
    (source / "NOTICE").write_text("Synthetic fixture notice.\n")
    (source / "licenses").mkdir()
    (source / "licenses/fixture.txt").write_text("Synthetic fixture license.\n")
    config = tomllib.loads(project.decode())
    for selected in config["tool"]["hatch"]["build"]["targets"]["wheel"]["only-include"]:
        folder = source / selected
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ("__init__.py" if selected == "dream" else "SKILL.md")).write_text("# Public fixture.\n")
    replacement = source / "packaging/skills/thinking-out-loud-example.md"
    replacement.parent.mkdir(parents=True)
    replacement.write_text("Fictional public example.\n")
    implementation = source / "dream/core/raw_trace.py"
    implementation.parent.mkdir(parents=True)
    implementation.write_text("# Public raw trace implementation fixture.\n")
    for name in PRIVATE:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(CANARY)
    before = {name: hashlib.sha256((source / name).read_bytes()).digest() for name in PRIVATE}
    wheel = build(source, tmp_path / "wheel", "wheel")
    sdist = build(source, tmp_path / "sdist", "sdist")
    policy = raw_auditor()
    with zipfile.ZipFile(wheel) as archive:
        assert "dream/core/raw_trace.py" in archive.namelist()
        assert not any(policy.private_raw_path(name) for name in archive.namelist())
        assert all(CANARY not in archive.read(member) for member in archive.infolist() if not member.is_dir())
    with tarfile.open(sdist) as archive:
        members = archive.getmembers()
        assert any(member.name.endswith("/dream/core/raw_trace.py") for member in members)
        assert not any(policy.private_raw_path(member.name) for member in members)
        assert all(CANARY not in archive.extractfile(member).read() for member in members if member.isfile())
        archive.extractall(tmp_path / "rebuild-source", filter="data")
    rebuilt = build(next((tmp_path / "rebuild-source").iterdir()), tmp_path / "rebuilt-wheel", "wheel")
    with zipfile.ZipFile(rebuilt) as archive:
        assert "dream/core/raw_trace.py" in archive.namelist()
        assert not any(policy.private_raw_path(name) for name in archive.namelist())
        assert all(CANARY not in archive.read(member) for member in archive.infolist() if not member.is_dir())
    assert before == {name: hashlib.sha256((source / name).read_bytes()).digest() for name in PRIVATE}


def test_clean_index_cli_returns_machine_readable_scope(repository):
    result = subprocess.run([sys.executable, str(SCRIPT), str(repository)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["raw_privacy_audit"] == "passed"
    assert report["scope"] == "current Git index only; history and renamed content not inspected"
