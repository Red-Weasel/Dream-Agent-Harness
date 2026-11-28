"""Undo for Dream's own edits — content-addressed file snapshots under ``var/``.

In auto mode Dream writes real files, and until now git was the only way back —
except that git is *the user's*, holding their work alongside Dream's. So the snapshots
live in Dream's own ``var/``: no commit, no stash, no index, no HEAD, nothing
inside a ``.git`` directory ever read or written. A workspace that isn't a repo
at all behaves identically, because none of this knows what a repo is.

What gets snapshotted is only what Dream is about to touch — the paths the
permission layer already names per write (``policy.classify_file_activity``) —
not the tree. A turn touches a handful of files, so a snapshot is a handful of
hashes; walking the whole tree before every prompt is not affordable, and most of
it would be bytes Dream never had any intention of changing.

Two observations per file are what make the rollback safe:

    take()  — the state BEFORE the write, which is what restore puts back
    seal()  — the state Dream LEFT, which is what restore expects to find

Without the second one a rollback cannot tell Dream's edit from an edit the user made
in their own editor afterwards, and "undo" quietly eats their work. A file in neither
state is reported and left alone; ``force`` is the only way past that, and it
says what it overwrote.
"""

from __future__ import annotations

import difflib
import fcntl
import functools
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from collections.abc import Iterable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import config

# Bounds. These follow the DREAM_* convention of config.py and belong there once
# something else needs them; they live here so the module owns its own limits.
LIMIT = int(os.environ.get("DREAM_CHECKPOINT_LIMIT", "100"))
# A snapshot has to stay cheap: above this a file is recorded as skipped rather
# than copied, because an undo that fills the disk is worse than no undo.
MAX_BYTES = int(os.environ.get("DREAM_CHECKPOINT_MAX_MB", "16")) * 1024 * 1024

# A current state that is deliberately not a sha, so it compares equal only to
# itself: a file that grew past the limit between take() and seal().
OVERSIZE = "oversize"


@dataclass
class RestoreReport:
    """Exactly what a restore did — and, just as importantly, didn't."""

    checkpoint_id: str
    label: str = ""
    restored: list[str] = field(default_factory=list)  # content written back
    deleted: list[str] = field(default_factory=list)  # created by the turn, removed
    unchanged: list[str] = field(default_factory=list)  # already at the snapshot state
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (path, why)

    def summary(self) -> str:
        lines = [f"Checkpoint {self.checkpoint_id}" + (f" — {self.label}" if self.label else "")]
        for label, paths in (("restored", self.restored), ("deleted", self.deleted)):
            for p in paths:
                lines.append(f"• {label}: {p}")
        for p in self.unchanged:
            lines.append(f"• unchanged (nothing to undo): {p}")
        for p, why in self.skipped:
            lines.append(f"• SKIPPED {p} — {why}")
        if not (self.restored or self.deleted or self.unchanged or self.skipped):
            lines.append("• nothing recorded in this checkpoint")
        return "\n".join(lines)


def _protected(p: Path) -> bool:
    """Anything inside a VCS directory. Dream's undo must not be able to rewrite
    the user's git state, so those paths are neither snapshotted nor restored."""
    return ".git" in p.parts


def _abs(raw: str | Path) -> Path:
    """Absolute path with the PARENT resolved — the leaf is left alone so a symlink
    stays visible as one instead of silently becoming its target."""
    p = Path(raw).expanduser()
    return p.parent.resolve() / p.name


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _locked(method):
    """Serialize independent store instances, threads and processes, including GC."""
    @functools.wraps(method)
    def run(self, *args, **kwargs):
        fd = os.open(self.root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return method(self, *args, **kwargs)
    return run


class CheckpointStore:
    """Snapshots of the files Dream touches, kept in Dream's own directory.

    ``session`` is recorded on each checkpoint so a listing can say which run made
    it; the store itself is shared, so a rollback still works after a restart.
    """

    def __init__(
        self,
        root: str | Path,
        session: str = "",
        limit: int = LIMIT,
        max_bytes: int = MAX_BYTES,
        workspace: str | Path | None = None,
    ) -> None:
        self.root = Path(root)
        self.objects = self.root / "objects"
        self.session = session
        self.limit = limit
        self.max_bytes = max_bytes
        self.workspace = Path(workspace).expanduser().resolve() if workspace is not None else None
        self.root.mkdir(parents=True, exist_ok=True)
        self.objects.mkdir(parents=True, exist_ok=True)

    # --- taking ---------------------------------------------------------------

    @_locked
    def take(self, label: str, paths: Iterable[str | Path], into: str | None = None) -> str:
        """Snapshot what's on disk NOW for ``paths`` — call before the write lands.

        ``into`` adds to an existing checkpoint instead of opening a new one, so a
        turn that writes five files across five tool calls is still one undo step.
        A path already recorded keeps its first observation, which is the state
        before the turn began. Returns the checkpoint id to pass back as ``into``.
        """
        cp = None
        if into:
            try:
                cp = self._load(into)
            except KeyError:  # pruned or never existed — open a fresh one
                cp = None
        fresh = cp is None
        if cp is None:
            cp = {
                "id": self._next_id(),
                "label": label,
                "session": self.session,
                "created_at": _now(),
                "entries": [],
            }
            if self.workspace is not None:
                cp["workspace"] = str(self.workspace)
        known = {e["path"] for e in cp["entries"]}
        for raw in paths:
            p = _abs(raw)
            if self.workspace is not None and not p.is_relative_to(self.workspace):
                continue  # Undo authority is limited to this workspace.
            if str(p) not in known:
                known.add(str(p))
                cp["entries"].append(self._observe(p))
        self._save(cp)
        if fresh:  # the bound holds once the new one is in, not before
            self._prune()
        return cp["id"]

    @_locked
    def seal(self, checkpoint_id: str) -> None:
        """Record what Dream LEFT — call once the write (or the turn) is finished.
        Restore compares against this to tell Dream's change from a later one of
        the user's. Idempotent: the newest observation wins."""
        cp = self._load(checkpoint_id)
        for e in cp["entries"]:
            if "skip" not in e:
                try:
                    e["after"] = self._current(Path(e["path"]))
                except OSError:
                    # A stale "after" would misattribute the user's later edit to
                    # Dream; no record at all makes restore refuse the file
                    # (with force as the stated way past) — the safe failure.
                    e.pop("after", None)
        self._save(cp)

    # --- reading --------------------------------------------------------------

    @_locked
    def list(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Checkpoints newest first, as display rows."""
        rows = []
        for cid in reversed(self._ids()):
            try:
                cp = self._load(cid)
            except KeyError:
                continue
            entries = cp["entries"]
            rows.append(
                {
                    "id": cp["id"],
                    "label": cp.get("label", ""),
                    "session": cp.get("session", ""),
                    "created_at": cp.get("created_at", ""),
                    "files": len(entries),
                    "paths": [e["path"] for e in entries],
                    "sealed": bool(entries) and all("after" in e for e in entries if "skip" not in e),
                }
            )
            if limit and len(rows) >= limit:
                break
        return rows

    @_locked
    def diff(self, checkpoint_id: str) -> str:
        """Unified diff from the snapshot to what's on disk now — what changed since
        this checkpoint was taken."""
        cp = self._load(checkpoint_id)
        out: list[str] = []
        for e in cp["entries"]:
            path = e["path"]
            if "skip" in e:
                out.append(f"# {path}: not snapshotted ({e['skip']})")
                continue
            try:
                before = self._blob_bytes(e["before"])
            except OSError as exc:
                out.append(f"# {path}: snapshot content unavailable ({type(exc).__name__})")
                continue
            if before is None:
                out.append(f"# {path}: snapshot content unavailable (missing or invalid object)")
                continue
            try:
                current = self._read_now(Path(path))
            except OSError as exc:
                out.append(f"# {path}: current file unavailable ({type(exc).__name__})")
                continue
            if current is None:
                if e["before"] is None:
                    continue  # Absent before and now: there is no file change.
                out.append(f"# {path}: deleted since checkpoint")
                current = b""
            elif e["before"] is None:
                out.append(f"# {path}: created since checkpoint")
            old = self._text(before)
            new = self._text(current)
            if old is None or new is None:
                out.append(f"# {path}: binary content, not shown")
                continue
            if old == new:
                continue
            out.extend(
                difflib.unified_diff(
                    old.splitlines(),
                    new.splitlines(),
                    fromfile=f"{path} (checkpoint {cp['id']})",
                    tofile=f"{path} (now)",
                    lineterm="",
                )
            )
        return "\n".join(out) if out else f"# checkpoint {cp['id']}: nothing has changed since"

    # --- restoring ------------------------------------------------------------

    @_locked
    def restore(self, checkpoint_id: str, force: bool = False) -> RestoreReport:
        """Put the snapshotted files back. Never touches a file whose current
        contents the store can't account for — that content is the user's, not Dream's,
        and it is reported instead of overwritten unless ``force`` says otherwise."""
        if not isinstance(force, bool):
            raise ValueError("force must be a boolean")
        cp = self._load(checkpoint_id)
        rep = RestoreReport(checkpoint_id=cp["id"], label=cp.get("label", ""))
        for e in cp["entries"]:
            path = e["path"]
            p = Path(path)
            if "skip" in e:
                rep.skipped.append((path, f"not snapshotted: {e['skip']}"))
                continue
            if _protected(p):
                rep.skipped.append((path, "inside .git — never restored"))
                continue
            # Per-file fault isolation: an unreadable or unwritable file is
            # reported and the rest of the checkpoint still restores.
            try:
                with ExitStack() as opened:
                    try:
                        parent = opened.enter_context(self._parent_fd(p))
                    except FileNotFoundError:
                        # Do not recreate directories unless the missing-file
                        # state itself is an approved restore outcome.
                        if not self._restore_allowed(e, None, force, rep):
                            continue
                        if self._blob_bytes(e["before"]) is None:
                            rep.skipped.append((path, "snapshot content missing from the store"))
                            continue
                        parent = opened.enter_context(self._parent_fd(p, create=True))
                    current_stat = self._stat_at(parent, p.name)
                    if current_stat is not None and not stat.S_ISREG(current_stat.st_mode):
                        rep.skipped.append((path, "a symlink or directory sits there now"))
                        continue
                    now = self._current_at(parent, p.name)
                    if not self._restore_allowed(e, now, force, rep):
                        continue
                    if e["before"] is None:
                        os.unlink(p.name, dir_fd=parent)
                        rep.deleted.append(path)
                        continue
                    data = self._blob_bytes(e["before"])
                    if data is None:
                        rep.skipped.append((path, "snapshot content missing from the store"))
                        continue
                    self._put_back_at(parent, p.name, data, e.get("mode"))
                    rep.restored.append(path)
            except OSError as exc:
                rep.skipped.append(
                    (path, f"restore failed: {type(exc).__name__}: {exc}")
                )
        return rep

    @staticmethod
    def _restore_allowed(e, now, force, rep) -> bool:
        path = e["path"]
        if now == e["before"]:
            rep.unchanged.append(path)
            return False
        if not force:
            if "after" not in e:
                rep.skipped.append((path, "no post-turn record — can't tell Dream's write from a "
                                    "later edit of yours; restore with force to override"))
                return False
            if now != e["after"]:
                rep.skipped.append((path, "changed since the snapshot — your edit would be lost; "
                                    "restore with force to override"))
                return False
        return True

    # --- bounding -------------------------------------------------------------

    @_locked
    def prune(self, keep: int | None = None) -> int:
        return self._prune(keep)

    def _prune(self, keep: int | None = None) -> int:
        """Drop the oldest checkpoints beyond ``keep``, then delete every blob
        nothing references any more. Returns how many checkpoints were dropped."""
        keep = self.limit if keep is None else keep
        if isinstance(keep, bool) or not isinstance(keep, int) or keep < 0:
            raise ValueError("checkpoint retention must be a nonnegative integer")
        ids = []
        for cid in self._ids():
            try:
                self._load(cid)
            except KeyError:
                continue
            ids.append(cid)
        if len(ids) <= keep:
            return 0
        for cid in ids[: len(ids) - keep]:
            (self.root / f"{cid}.json").unlink()
        live = set()
        for cid in self._ids():
            try:
                cp = self._load(cid, check_workspace=False)
            except KeyError:
                # Unknown/corrupt records may still need their blobs. Fail safe.
                return len(ids) - keep
            live.update(e["before"] for e in cp["entries"] if e.get("before"))
        for blob in self.objects.rglob("*"):
            if blob.is_file() and blob.name not in live:
                blob.unlink()
        return len(ids) - keep

    # --- storage --------------------------------------------------------------

    def _ids(self) -> list[str]:
        """Every checkpoint id, oldest first. Ids are zero-padded counters, so
        length-then-lexical ordering is numeric ordering without reading a file."""
        # glob suppresses directory permission errors and makes an unreadable
        # store look empty. iterdir propagates the actual failure to the caller.
        stems = [p.stem for p in self.root.iterdir()
                 if p.suffix == ".json" and re.fullmatch(r"[0-9]{4,32}", p.stem)]
        return sorted(stems, key=lambda s: (len(s), s))

    def _next_id(self) -> str:
        # Caller holds the store lock until both blobs and metadata are published.
        ids = self._ids()
        return f"{(int(ids[-1]) + 1) if ids else 1:04d}"

    def _path_for(self, checkpoint_id: str) -> Path:
        cid = str(checkpoint_id).strip()
        if not re.fullmatch(r"[0-9]{1,32}", cid):
            raise KeyError("invalid checkpoint id")
        cid = f"{int(cid):04d}"  # "7" and "0007" name the same checkpoint
        return self.root / f"{cid}.json"

    def _load(self, checkpoint_id: str, *, check_workspace: bool = True) -> dict[str, Any]:
        f = self._path_for(checkpoint_id)
        if f.is_symlink() or not f.is_file():
            raise KeyError(f"no checkpoint '{checkpoint_id}'")
        try:
            cp = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(cp, dict) or cp.get("id") != f.stem or not isinstance(cp.get("entries"), list):
                raise ValueError("invalid checkpoint record")
            scoped = check_workspace and self.workspace is not None
            if scoped:
                owner = cp.get("workspace")
                if owner is not None and owner != str(self.workspace):
                    raise ValueError("checkpoint belongs to another workspace")
                # Old records lack an owner: only a nonempty set of wholly local
                # paths proves ownership. Reject before consulting their paths.
                if owner is None and not cp["entries"]:
                    raise ValueError("checkpoint ownership unavailable")
            for entry in cp["entries"]:
                if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                    raise ValueError("invalid checkpoint entry")
                # Missing metadata is not evidence that the file was absent.
                # Only an explicit null authorizes undoing a file's creation.
                if "skip" not in entry and "before" not in entry:
                    raise ValueError("checkpoint entry lacks its pre-write state")
                p = Path(entry["path"])
                if not p.is_absolute() or ".." in p.parts:
                    raise ValueError("checkpoint path changed")
                if scoped and not p.is_relative_to(self.workspace):
                    raise ValueError("checkpoint contains paths outside workspace")
                mode = entry.get("mode")
                if mode is not None and (type(mode) is not int or not 0 <= mode <= 0o777):
                    raise ValueError("invalid checkpoint mode")
                for key in ("before", "after"):
                    value = entry.get(key)
                    if value is not None and value != OVERSIZE and (
                        not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                    ):
                        raise ValueError("invalid checkpoint digest")
            if check_workspace:
                # Validate every lexical path first: even a legacy mixed-project
                # record must not probe another project's filesystem. GC needs
                # only metadata/digests and deliberately does not resolve paths.
                for entry in cp["entries"]:
                    p = Path(entry["path"])
                    try:
                        resolved = _abs(p)
                    except (OSError, RuntimeError) as exc:
                        raise ValueError("checkpoint path cannot be verified") from exc
                    if resolved != p:
                        raise ValueError("checkpoint path changed")
            return cp
        except (ValueError, TypeError, UnicodeError) as exc:
            raise KeyError("checkpoint unavailable in this workspace or invalid") from exc

    def _save(self, cp: dict[str, Any]) -> None:
        f = self._path_for(cp['id'])
        self._put_back(f, json.dumps(cp).encode("utf-8"), 0o600)

    def _blob(self, sha: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise ValueError("invalid checkpoint digest")
        return self.objects / sha[:2] / sha

    def _store_bytes(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        blob = self._blob(sha)
        if not blob.exists():  # content-addressed: an unchanged file costs nothing
            blob.parent.mkdir(parents=True, exist_ok=True)
            self._put_back(blob, data, 0o600)
        return sha

    def _blob_bytes(self, sha: str | None) -> bytes | None:
        if not sha or sha == OVERSIZE:
            return b"" if sha is None else None
        blob = self._blob(sha)
        if blob.is_symlink() or blob.parent.is_symlink() or not blob.is_file():
            return None
        data = blob.read_bytes()
        return data if hashlib.sha256(data).hexdigest() == sha else None

    # --- observing ------------------------------------------------------------

    def _observe(self, p: Path) -> dict[str, Any]:
        """One entry: the file's current content stored, or why it couldn't be."""
        e: dict[str, Any] = {"path": str(p)}
        if _protected(p):
            e["skip"] = "inside .git"
            return e
        # One unreadable file must cost only ITSELF its snapshot, never the
        # other files of the turn — take() saves what it could observe.
        try:
            with ExitStack() as opened:
                try:
                    parent = opened.enter_context(self._parent_fd(p))
                except FileNotFoundError:
                    e["before"] = None  # parent missing: this would create a path
                    return e
                st = self._stat_at(parent, p.name)
                if st is None:
                    e["before"] = None
                elif not stat.S_ISREG(st.st_mode):
                    e["skip"] = "symlink" if stat.S_ISLNK(st.st_mode) else "not a regular file"
                elif st.st_size > self.max_bytes:
                    e["skip"] = f"{st.st_size} bytes, over the {self.max_bytes} byte snapshot limit"
                else:
                    data = self._read_at(parent, p.name, self.max_bytes + 1)
                    if data is None:
                        e["skip"] = "file disappeared or changed type during snapshot"
                    elif len(data) > self.max_bytes:
                        e["skip"] = f"over the {self.max_bytes} byte snapshot limit"
                    else:
                        e["before"] = self._store_bytes(data)
                        e["mode"] = st.st_mode & 0o777
        except OSError as exc:
            e.pop("before", None)
            e["skip"] = f"unreadable: {type(exc).__name__}: {exc}"
        return e

    def _read_now(self, p: Path) -> bytes | None:
        """Current contents of the regular file at ``p``; None if there isn't one."""
        try:
            with self._parent_fd(p) as parent:
                return self._read_at(parent, p.name)
        except FileNotFoundError:
            return None

    def _current(self, p: Path) -> str | None:
        """State of the regular file at ``p`` as a sha, or None for nothing there.
        A file that has grown past the snapshot limit reports OVERSIZE rather than
        being read into memory just to be compared."""
        try:
            with self._parent_fd(p) as parent:
                return self._current_at(parent, p.name)
        except FileNotFoundError:
            return None

    def _current_at(self, parent: int, name: str) -> str | None:
        st = self._stat_at(parent, name)
        if st is None or not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > self.max_bytes:
            return OVERSIZE
        data = self._read_at(parent, name, self.max_bytes + 1)
        if data is None:
            return None
        return OVERSIZE if len(data) > self.max_bytes else hashlib.sha256(data).hexdigest()

    @contextmanager
    def _parent_fd(self, p: Path, *, create: bool = False):
        """Pin the parent by walking directory descriptors, never symlinks.

        Every subsequent workspace read, replacement or unlink is relative to
        this descriptor. Renaming an ancestor cannot redirect it elsewhere.
        """
        if not p.is_absolute() or ".." in p.parts:
            raise PermissionError("checkpoint path must be absolute and normalized")
        if self.workspace is not None and not p.is_relative_to(self.workspace):
            raise PermissionError("checkpoint path is outside the workspace")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(p.anchor, flags)
        walked = Path(p.anchor)
        try:
            for component in p.parent.parts[1:]:
                walked = walked / component
                try:
                    child = os.open(component, flags, dir_fd=fd)
                except FileNotFoundError:
                    if not create or (self.workspace is not None and (
                        walked == self.workspace or not walked.is_relative_to(self.workspace)
                    )):
                        raise
                    try:
                        os.mkdir(component, dir_fd=fd)
                    except FileExistsError:
                        pass  # Open below still refuses an intervening symlink.
                    child = os.open(component, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _stat_at(parent: int, name: str):
        try:
            return os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None

    @staticmethod
    def _read_at(parent: int, name: str, limit: int = -1) -> bytes | None:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         dir_fd=parent)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError("current path is not a regular file")
            return stream.read(limit)

    @staticmethod
    def _put_back_at(parent: int, name: str, data: bytes, mode: int | None) -> None:
        temporary = f".dream-restore-{secrets.token_hex(16)}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                if mode is not None:
                    os.fchmod(stream.fileno(), mode)
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass

    def _put_back(self, p: Path, data: bytes, mode: int | None) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{p.name}.dream-restore-", dir=p.parent)
        tmp = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            if mode is not None:
                tmp.chmod(mode)
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)

    @staticmethod
    def _text(data: bytes | None) -> str | None:
        if data is None or b"\0" in data:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None


def default_store(session: str = "", *, workspace: str | Path | None = None) -> CheckpointStore:
    """The live store under Dream's ``var/``. Config is read at call time so a
    relocated DREAM_ROOT — or a test — lands in the right place."""
    return CheckpointStore(config.VAR_DIR / "checkpoints", session=session,
                           workspace=config.ROOT if workspace is None else workspace)
