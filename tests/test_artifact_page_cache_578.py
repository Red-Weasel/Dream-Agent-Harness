"""Artifact pages are served from the last verified read while the file is still that file (DREAM-578, 582)."""
import os

import pytest

from dream.core import tool_artifacts
from dream.core.tool_artifacts import ArtifactError, ArtifactStore


def test_pages_after_the_first_do_not_verify_the_whole_artifact_again(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path, "session", "run")
    receipt = store.save("line of text\n" * 5000, "call-1")
    verified = []
    real = ArtifactStore._verified
    monkeypatch.setattr(ArtifactStore, "_verified", lambda self, folder, r: verified.append(1) or real(self, folder, r))
    first = store.read(receipt.handle, offset=0, limit=4000)
    second = store.read(receipt.handle, offset=first["next_offset"], limit=4000)
    assert len(verified) == 1 and second["offset"] == first["next_offset"]
    assert first["text"] + second["text"] == ("line of text\n" * 5000)[:second["next_offset"]]


def test_the_cache_is_keyed_by_the_file_that_was_verified(tmp_path):
    store = ArtifactStore(tmp_path, "session", "run")
    receipt = store.save("the original evidence\n" * 200, "call-1")
    store.read(receipt.handle, offset=0, limit=100)
    (signature, data, text), = store._page_cache.values()
    with store._folder() as folder:
        named = os.stat(store._name(receipt), dir_fd=folder, follow_symlinks=False)
        assert signature == tool_artifacts._signature(named)                # the file the bytes came from
        # the file is replaced by other content of the same length: the cached bytes must not be served for it
        os.chmod(store._name(receipt), 0o600, dir_fd=folder)
        fd = os.open(store._name(receipt), os.O_WRONLY | os.O_TRUNC, dir_fd=folder)
        try:
            os.write(fd, b"tampered with afterwards\n" * 176)
        finally:
            os.close(fd)
    with pytest.raises(ArtifactError):
        store.read(receipt.handle, offset=0, limit=100)
