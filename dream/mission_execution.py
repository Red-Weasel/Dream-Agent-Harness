"""Mission-only workspace tools and host acceptance evidence.

No registry discovery, host shell, plugins, MCP or fallback executors. The caller
must hold the run lease. Commands always use the existing contained executor.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from dataclasses import replace
import stat
import sqlite3
from typing import Callable

from claude_agent_sdk import SdkMcpTool

from .core.execution import ExecutionRefused, ExecutionScope, run_contained
from .core.run_state import inspect_run
from .core.task_checkpoints import note_outcome, note_refusal
from .core.tool_artifacts import ArtifactError

MAX_FILE_BYTES = 1_048_576
# DREAM-608: bytes of a worker's own command output that are kept. With the status line in front, the
# result still fits the 32,000 characters one tool result may have, so its end is never cut off.
MAX_COMMAND_OUTPUT = 32_000 - 160
MAX_TREE_BYTES = 512 * 1024 * 1024
MAX_TREE_FILES = 20_000
MAX_TREE_ENTRIES = 10_000
MAX_TREE_DIRS = 2_000
RESERVED = {".git", ".dream"}


def canonical_hash(value) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()


def _parts(value: str) -> tuple[str, ...]:
    if not isinstance(value, str) or not value or "\0" in value or len(value) > 4096:
        raise ValueError("A bounded relative workspace path is required")
    path = Path(value)
    if (
        path.is_absolute()
        or ".." in path.parts
        or not path.parts
        or any(p in RESERVED for p in path.parts)
    ):
        raise ValueError("Path is outside the editable workspace")
    return path.parts


def _parent(root: Path, parts: tuple[str, ...], *, create=False, made=None) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for component in Path(os.path.abspath(root)).parts[1:]:
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        for part in parts[:-1]:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                    if made is not None:
                        # DREAM-608: the caller learns that a folder now exists, even
                        # if a later step fails.
                        made.append(part)
                except FileExistsError:
                    pass
            next_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read(root: Path, parts: tuple[str, ...], *, maximum=MAX_FILE_BYTES) -> bytes:
    directory = _parent(root, parts)
    try:
        fd = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_size > maximum
            ):
                raise ValueError("Only bounded, unlinked regular files are supported")
            body = stream.read(maximum + 1)
            after = os.fstat(stream.fileno())
            if len(body) > maximum or (
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            ) != (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise ValueError("File changed during observation")
            return body
    finally:
        os.close(directory)


def workspace_digest(root: Path) -> str:
    """Bounded, descriptor-relative code identity using the snapshot exclusions."""
    from .mission_workspaces import excluded

    root = Path(root)
    entries = []
    total = visited = directories = 0
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(fd, prefix, depth):
        nonlocal total, visited, directories
        directories += 1
        if directories > MAX_TREE_DIRS or depth > 64:
            raise ValueError("Workspace exceeds directory evidence limit")
        children = []
        # Bound collection before sorting: os.walk/listdir would first allocate
        # the complete hostile directory, before the caller can enforce limits.
        with os.scandir(fd) as iterator:
            for item in iterator:
                visited += 1
                if visited > MAX_TREE_ENTRIES:
                    raise ValueError("Workspace exceeds entry evidence limit")
                relative = prefix + (item.name,)
                if excluded("/".join(relative)):
                    continue
                if item.is_symlink():
                    raise ValueError("Workspace contains a symlink")
                children.append((item.name, item.is_dir(follow_symlinks=False)))
        children.sort()
        for name, directory in children:
            if directory:
                continue
            parts = prefix + (name,)
            body = _read(root, parts, maximum=MAX_TREE_BYTES)
            total += len(body)
            if total > MAX_TREE_BYTES or len(entries) >= MAX_TREE_FILES:
                raise ValueError("Workspace exceeds bounded evidence limits")
            mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode & 0o777
            entries.append(["/".join(parts), mode, hashlib.sha256(body).hexdigest()])
        for name, directory in children:
            if not directory:
                continue
            child_fd = os.open(name, flags, dir_fd=fd)
            try:
                walk(child_fd, prefix + (name,), depth + 1)
            finally:
                os.close(child_fd)

    fd = _parent(root, ("__root_anchor__",))
    try:
        walk(fd, (), 0)
    finally:
        os.close(fd)
    return canonical_hash(entries)


def _result(text, error=False):
    return {
        "content": [{"type": "text", "text": str(text)[:32_000]}],
        "is_error": error,
    }


class WorkspaceTools:
    """Descriptor-relative files plus an always-contained shell adapter."""

    def __init__(
        self,
        workspace: Path,
        *,
        permission=None,
        executor=None,
        allowed_paths: Callable[[], list[str]] | None = None,
        admission=None,
        read_paths: Callable[[], list[str]] | None = None,
    ):
        self.workspace = Path(workspace).resolve()
        self.scope = ExecutionScope(self.workspace, network=False)
        self.permission = permission
        self.executor = executor or run_contained
        self.allowed_paths = allowed_paths or (lambda: ["."])
        self.admission = admission
        self.read_paths = read_paths

    async def _admit(self):
        if self.admission is not None:
            await self.admission()

    def _write_parts(self, value):
        parts = _parts(value)
        allowed = self.allowed_paths()
        if "." not in allowed and not any(
            parts[: len(_parts(p))] == _parts(p) for p in allowed
        ):
            raise ValueError("File is outside this task assignment")
        return parts

    def _checked_write(self, args):
        """DREAM-608: everything a write must pass BEFORE the workspace is touched.

        A refusal here has changed nothing, so it is marked: the run records it as
        refused and carries on, instead of stopping for an effect nobody can know.
        """
        reason = "path_not_allowed"
        try:
            parts = self._write_parts(args["path"])
            reason = "invalid_text"
            body = args["text"].encode("utf-8")
            reason = "file_too_large"
            if len(body) > MAX_FILE_BYTES:
                raise ValueError("File exceeds limit")
        except (ValueError, KeyError, AttributeError):
            note_refusal(self.write_file, reason)
            raise
        return parts, body

    def can_read(self, parts):
        if self.read_paths is None:
            return True
        allowed = self.read_paths()
        return "." in allowed or any(
            parts[: len(_parts(p))] == _parts(p) for p in allowed
        )

    async def read_file(self, args):
        await self._admit()
        looked = False
        try:
            parts = _parts(args["path"])
            if not self.can_read(parts):
                raise ValueError("File is outside the assigned assessment scope")
            looked = True
            body = _read(self.workspace, parts)
            start = args.get("start_line", 1)
            if type(start) is not int or start < 1:
                raise ValueError("Invalid start line")
            text = "\n".join(
                f"{n}: {line}"
                for n, line in enumerate(body.decode("utf-8").splitlines(), 1)
                if start <= n < start + 200
            )
            return _result(f"SHA256: {hashlib.sha256(body).hexdigest()}\n{text}")
        except (OSError, ValueError, KeyError, UnicodeError) as exc:
            # DREAM-608: either way the outcome is known and nothing changed. A path refused
            # before anything was opened is a refusal; after that this tool only reads.
            if not looked:
                note_refusal(self.read_file, "path_not_allowed")
            else:
                note_outcome(
                    self.read_file,
                    "failed-no-effect",
                    "file_missing" if isinstance(exc, FileNotFoundError) else "read_failed",
                )
            return _result(type(exc).__name__ + ": workspace file unavailable", True)

    async def list_files(self, args):
        await self._admit()
        contains = args.get("contains", "")
        if not isinstance(contains, str) or len(contains) > 256:
            note_refusal(self.list_files, "invalid_filter")  # DREAM-608: nothing was listed
            return _result("Invalid filter", True)
        names = []
        visited = directories = 0

        class ListingBound(Exception):
            pass

        def walk(fd, parts, depth):
            nonlocal visited, directories
            directories += 1
            if directories > MAX_TREE_DIRS or depth > 64:
                raise ListingBound
            entries = []
            with os.scandir(fd) as scan:
                for entry in scan:
                    visited += 1
                    if visited > MAX_TREE_ENTRIES:
                        raise ListingBound
                    entries.append(
                        (
                            entry.name,
                            entry.is_dir(follow_symlinks=False),
                            entry.is_file(follow_symlinks=False),
                        )
                    )
            for name, is_dir, is_file in sorted(entries):
                if name in RESERVED:
                    continue
                relative = parts + (name,)
                if (
                    is_file
                    and contains in "/".join(relative)
                    and self.can_read(relative)
                ):
                    names.append("/".join(relative))
                    if len(names) >= 200:
                        raise ListingBound
                if is_dir:
                    child = os.open(
                        name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                    )
                    try:
                        walk(child, relative, depth + 1)
                    finally:
                        os.close(child)

        fd = None
        try:
            fd = _parent(self.workspace, ())
            walk(fd, (), 0)
            return _result("\n".join(names))
        except ListingBound:
            return _result("\n".join(names) + "\nListing bounded; narrow the filter.")
        except OSError:
            # DREAM-608: listing only reads, so this failure changed nothing.
            note_outcome(self.list_files, "failed-no-effect", "listing_failed")
            return _result("Workspace listing changed or is unavailable.", True)
        finally:
            if fd is not None:
                os.close(fd)

    async def write_file(self, args):
        await self._admit()
        # DREAM-608: how far the write got, and any folder it made on the way, so a
        # failure can say whether anything changed.
        stage, made, created = "checking", [], False
        try:
            parts, body = self._checked_write(args)
            stage = "opening"
            directory = _parent(self.workspace, parts, create=True, made=made)
            try:
                # DREAM-630 (Codex 14b): the open below CREATES a missing file. Looked at first, so a failure
                # after it is not called "no effect" when it left a new, empty file behind.
                try:
                    os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
                    existed = True
                except FileNotFoundError:
                    existed = False
                # Open before truncate, validate link count and type first.
                fd = os.open(
                    parts[-1],
                    os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o600,
                    dir_fd=directory,
                )
                created = not existed
                with os.fdopen(fd, "wb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("Unsafe output file")
                    stage = "writing"
                    os.ftruncate(stream.fileno(), 0)
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
            finally:
                os.close(directory)
            return _result(
                "Saved workspace file; SHA256: " + hashlib.sha256(body).hexdigest()
            )
        except (OSError, ValueError, KeyError, AttributeError) as exc:
            if stage == "opening" and not made and not created:
                # DREAM-608: it failed before the file was emptied or written and made no
                # folder (something is in the way, or the file is a link), so nothing
                # changed. A write is not atomic: once it is "writing", or after a folder
                # was made, a failure stays an outcome nobody knows.
                note_outcome(self.write_file, "failed-no-effect", "file_not_written")
            return _result(type(exc).__name__ + ": workspace write refused", True)

    async def write_progress(self, args):
        await self._admit()
        from .core.task_checkpoints import current
        from .core.run_state import atomic_write

        coordinator = current()
        text = args.get("text")
        if (
            coordinator is None
            or not isinstance(text, str)
            or len(text.encode()) > 32_000
        ):
            note_refusal(self.write_progress, "invalid_progress")  # DREAM-608: nothing was saved
            return _result(
                "Active managed task and bounded progress text required", True
            )
        atomic_write(coordinator.journal.path / "progress.md", text)
        return _result(
            "Saved managed progress. This is a report, not acceptance evidence."
        )

    async def run_bash(self, args):
        await self._admit()
        command = args.get("command")
        timeout = args.get("timeout", 60)
        if (
            not isinstance(command, str)
            or not command.strip()
            or len(command) > 8192
            or "\0" in command
            or type(timeout) is not int
            or not 1 <= timeout <= 300
        ):
            note_refusal(self.run_bash, "invalid_command")  # DREAM-608: nothing was run
            return _result("Invalid bounded command", True)
        scope = self.scope
        if self.allowed_paths() != ["."]:
            scope = replace(
                scope,
                write_roots=tuple(
                    self.workspace.joinpath(*_parts(p)) for p in self.allowed_paths()
                ),
            )
        if self.permission is None or not await self.permission("run_bash", args):
            note_refusal(self.run_bash, "command_declined")  # DREAM-608: nothing was run
            return _result("Command declined", True)
        try:
            result = await self.executor(
                ["/bin/bash", "--noprofile", "--norc", "-c", command],
                scope,
                timeout=timeout,
                max_output=MAX_COMMAND_OUTPUT,
                keep_ends=True,
            )
            # DREAM-608: the command ran, so what happened is known and is the worker's to
            # read, not an effect to reconcile: Dream ended it at its time limit, or it
            # ended by itself with this exit status.
            if result.timed_out:
                note_outcome(self.run_bash, "ended-at-limit", "time_limit")
            elif result.returncode != 0:
                note_outcome(self.run_bash, "completed-with-error", "nonzero_exit")
            status = f"Exit: {result.returncode}; timeout: {result.timed_out}; truncated: {result.truncated}"
            shown = result.output
            if result.ends is not None:
                # DREAM-608: a long output has its error at the end. Show both ends, and
                # say in the first line how much is missing between them.
                status += f"; {result.ends_omitted} bytes omitted between the start and the end"
                shown = result.ends
            return _result(
                status + "\n" + shown.decode("utf-8", "replace"),
                result.returncode != 0 or result.timed_out,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            if isinstance(exc, ExecutionRefused):
                # DREAM-608: the executor raises this type only for a check that fails
                # before the command is started (an assigned path not created yet, no
                # sandbox). Any other failure here may follow a command that ran.
                note_refusal(self.run_bash, "execution_refused")
            return _result(
                type(exc).__name__ + ": contained execution unavailable; no fallback",
                True,
            )

    def tools(self):
        definitions = [
            (
                "read_file",
                "Read a workspace file. Paths are relative.",
                {"path": {"type": "string"}, "start_line": {"type": "integer"}},
                ["path"],
            ),
            (
                "list_files",
                "List bounded workspace filenames.",
                {"contains": {"type": "string"}},
                [],
            ),
            (
                "write_file",
                "Write UTF-8 text to an assigned workspace file.",
                {"path": {"type": "string"}, "text": {"type": "string"}},
                ["path", "text"],
            ),
            (
                "write_progress",
                "Save current managed-task progress for independent review.",
                {"text": {"type": "string"}},
                ["text"],
            ),
            (
                "run_bash",
                "Run a shell command in the isolated workspace, after explicit permission. No network.",
                {"command": {"type": "string"}, "timeout": {"type": "integer"}},
                ["command"],
            ),
        ]
        return [
            SdkMcpTool(
                name=name,
                description=description,
                input_schema={
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
                handler=getattr(self, name),
            )
            for name, description, properties, required in definitions
        ]


async def execute_acceptance(
    commands, file_check, workspace, *, executor=None, emit=None
):
    """Async host check; called only under PhaseRunner's check-intent journal."""
    executor = executor or run_contained
    before = workspace_digest(workspace)
    evidence = {"code_before": before, "commands": [], "file_predicates_passed": False}
    passed = True
    for command in commands:
        definition = canonical_hash(command)
        result = await executor(
            command["argv"],
            ExecutionScope(workspace, network=False),
            timeout=command["timeout"],
            max_output=32_000,
            keep_ends=True,
        )
        row = {
            "definition_sha256": definition,
            "exit_code": result.returncode,
            "timed_out": result.timed_out,
            "output_sha256": hashlib.sha256(result.output).hexdigest(),
            "output_base64": __import__("base64")
            .b64encode(result.output)
            .decode("ascii"),
            "output_truncated": result.truncated,
        }
        if result.ends is not None:
            # DREAM-608: a test run prints its failing assertion last, and the output
            # above stops at the first 32,000 bytes. That output is kept as it was;
            # the start and the end of an over-long one travel beside it.
            row["output_ends_sha256"] = hashlib.sha256(result.ends).hexdigest()
            row["output_ends_base64"] = (
                __import__("base64").b64encode(result.ends).decode("ascii")
            )
            row["output_omitted_bytes"] = result.ends_omitted
        evidence["commands"].append(row)
        passed &= result.returncode == 0 and not result.timed_out
    evidence["file_predicates_passed"] = file_check()
    evidence["code_after"] = workspace_digest(workspace)
    # Checks may generate build/test artifacts, but never silently certify code
    # different from the independently reviewed and pre-check tree.
    evidence["passed"] = bool(
        passed
        and evidence["file_predicates_passed"]
        and before == evidence["code_after"]
    )
    if emit is not None:
        emit(evidence)
    return evidence["passed"]


def verify_completion_evidence(state_dir, schedule_id, evidence) -> bool:
    """Read-only integration gate; JSONL status alone grants no acceptance."""
    try:
        state_dir = Path(state_dir)
        manifest = json.loads(_read(state_dir, ("manifest.json",)))
        if manifest["options"].get("strategy") == "swarm":
            from .mission_swarm_store import verify_swarm_completion_evidence

            return verify_swarm_completion_evidence(state_dir, evidence)
        workspace = Path(manifest["execution_workspace"])
        if not isinstance(evidence, dict) or evidence[
            "workspace_digest"
        ] != workspace_digest(workspace):
            return False
        if evidence["manifest_sha256"] != canonical_hash(manifest):
            return False
        observed = inspect_run(state_dir / "schedules", schedule_id)
        if observed["ownership"] != "free":
            return False
        schedule = observed["state"]["phase_schedule"]
        if schedule["last_status"] != "done" or schedule["cursor"] != len(
            schedule["phases"]
        ):
            return False
        from .memory.project import project_key

        if (
            schedule["manifest"]["workspace"] != str(workspace)
            or schedule["manifest"]["project"] != project_key(workspace)
            or schedule["manifest"]["goal"] != manifest["plan"]["goal"]
            or len(schedule["phases"]) != len(manifest["plan"]["tasks"])
            or len(schedule["manifest"]["phases"]) != len(schedule["phases"])
        ):
            return False
        completions = [p["completion"] for p in schedule["phases"]]
        if (
            evidence["phase_receipts_sha256"] != canonical_hash(completions)
            or not completions
        ):
            return False
        for phase, completion in zip(schedule["phases"], completions):
            if phase["status"] != "accepted":
                return False
            child = inspect_run(
                state_dir / "schedules" / "children", completion["run_id"]
            )
            if child["ownership"] != "free":
                return False
            from .core.tool_artifacts import ArtifactStore

            archive = child["state"]["context_archive"]
            ArtifactStore(workspace, archive["session_id"], completion["run_id"]).read(
                archive["handle"], limit=1
            )
            if archive != completion["context_archive"]:
                return False
            managed = child["state"]["managed"]
            check = child["state"]["phase_check"]
            if (
                managed["completed_receipt"] != completion["receipt_id"]
                or managed["unresolved"]
                or child["state"].get("uncertain")
                or check["status"] != "passed"
                or canonical_hash(managed["receipt"]) != completion["receipt_sha256"]
                or managed["boundary"]["status"] != "acknowledged"
                or managed["boundary"]["id"] != completion["boundary_id"]
                or check["check_version"] != completion["host_check_version"]
            ):
                return False
        check_rows = json.loads(_read(state_dir, ("check-evidence.json",)))
        if evidence["check_evidence_sha256"] != canonical_hash(check_rows):
            return False
        if len(check_rows) < len(completions):
            return False
        for row in check_rows:
            for command in row["commands"]:
                name = command.get("output_artifact")
                if name != command["output_sha256"] + ".txt":
                    return False
                output = _read(state_dir / "check-outputs", (name,))
                if hashlib.sha256(output).hexdigest() != command["output_sha256"]:
                    return False
        latest = {r["phase_id"]: r for r in check_rows}
        if (
            latest[schedule["phases"][-1]["id"]]["code_after"]
            != evidence["workspace_digest"]
        ):
            return False
        connection = sqlite3.connect(
            (state_dir / "tasks.db").as_uri() + "?mode=ro", uri=True
        )
        try:
            for phase, spec, task, completion in zip(
                schedule["phases"],
                schedule["manifest"]["phases"],
                manifest["plan"]["tasks"],
                completions,
            ):
                if (
                    spec["goal"] != task["goal"]
                    or spec["contract"] != task["contract"].strip()
                ):
                    return False
                row = latest[phase["id"]]
                if (
                    row["passed"] is not True
                    or row["file_predicates_passed"] is not True
                    or row["code_before"] != row["code_after"]
                    or row["check_version"] != spec["check_version"]
                    or row["check_version"] != completion["host_check_version"]
                    or phase["id"] != f"task-{task['task_id']}"
                ):
                    return False
                if len(row["commands"]) != len(task["commands"]):
                    return False
                for observed_command, command in zip(row["commands"], task["commands"]):
                    if (
                        observed_command["definition_sha256"] != canonical_hash(command)
                        or observed_command["exit_code"] != 0
                        or observed_command["timed_out"]
                    ):
                        return False
                saved_task = connection.execute(
                    "SELECT status, managed_receipt, project FROM tasks WHERE id=?",
                    (completion["task_id"],),
                ).fetchone()
                if saved_task != (
                    "done",
                    completion["receipt_id"],
                    project_key(workspace),
                ):
                    return False
            return True
        finally:
            connection.close()
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        sqlite3.Error,
        ArtifactError,
    ):
        return False
