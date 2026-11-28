"""File tools the model can trust: surgical edits, search, copy, delete, image
facts, and a bounded wait — for backends without the SDK's built-ins.

Each is a dedicated tool rather than a bash incantation for two reasons. The
description is instruction: a model that reads "old_string must match exactly
once" edits differently from one told to run sed. And a dedicated tool carries its
own policy class — `grep` is read-only and free in auto mode, `delete_file` asks in
every mode — where a bash call is one class for everything it might do.

Names follow the Design prompt these were specified from, so its guidance
transfers verbatim.
"""

from __future__ import annotations

import asyncio
import errno
import fnmatch
import json
import os
import re
import shutil
import stat
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool

from . import mirror
from .safe_write import FileChanged, replace_text, revision, write_turn
from .context import ctx, err, in_thread, ok

_NEAR_MISS_QUOTE = 600


def _near_miss_hint(text: str, old: str) -> str:
    """Where old_string matches once each line's leading and trailing whitespace is ignored, quote the file's exact
    text there. A local model began three old_strings in a row mid-line WITH indentation and only "read the file
    again" came back (2026-09-23, live session 20260923-094144-f5ed)."""
    if not old.strip():
        return ""
    pattern = r"[ \t]*\r?\n[ \t]*".join(re.escape(line.strip()) for line in old.split("\n"))
    found = [m for _, m in zip(range(3), re.finditer(pattern, text))]
    if len(found) > 1:
        return (f" Ignoring indentation it would match in {len(found)}{'+' if len(found) == 3 else ''} places;"
                " widen it with a neighbouring line.")
    if not found:
        # No whitespace near miss: name the first old_string line the file lacks and the file's closest line. The
        # model's recall of its own earlier write drifted by look-alike characters (`"Fac”` for `"Fac"]`, 2026-09-23).
        import difflib
        file_lines = [entry.strip() for entry in text.split("\n")]
        for i, line in enumerate(old.split("\n"), 1):
            want = line.strip()
            if want and want not in text:
                close = difflib.get_close_matches(want, [entry for entry in file_lines if entry], n=1, cutoff=0.8)   # 0.6 named unrelated lines
                if close and len(close[0]) <= _NEAR_MISS_QUOTE:
                    at = file_lines.index(close[0]) + 1
                    return (f" Line by line, line {i} of old_string is not in the file; closest is line {at}: "
                            f"{json.dumps(close[0], ensure_ascii=False)} — copy the file's text exactly.")
                return f" Line by line, line {i} of old_string is not in the file."
        return ""
    if len(found[0].group()) > _NEAR_MISS_QUOTE:
        return ""
    line = text.count("\n", 0, found[0].start()) + 1
    return (f" Ignoring indentation it matches once, at line {line}: the file has {json.dumps(found[0].group())}"
            " — copy that exactly as old_string.")


_GREP_MAX_FILES = 3000
_GREP_MAX_HITS = 100
_GREP_MAX_BYTES = 2 * 1024 * 1024
_GREP_PATTERN_CHARS = 4096
_GREP_CONTEXT = 2
_GREP_LINE_CHARS = 300
_GREP_SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "dist", "build",
}
_SLEEP_MAX = 60.0


def _resolve(raw: str) -> Path:
    """Relative paths live in the session workspace; absolute paths pass through."""
    return (ctx().workspace / Path(raw).expanduser()).resolve()


def _resolve_nofollow(raw: str) -> Path:
    """Like _resolve, but the LAST component is never followed: the parents are
    resolved, the leaf stays whatever it is. delete_file must act on a link, not
    on what the link points at (Gate 3 finding 1)."""
    p = ctx().workspace / Path(raw).expanduser()
    if p.name in ("", ".", ".."):
        return p.resolve()  # not a leaf that can be a link; ".." must not survive
    return p.parent.resolve() / p.name


def _count_overlapping(text: str, needle: str) -> int:
    """`str.count` is non-overlapping: "aa" in "aaa" counts 1 and the edit would
    still be ambiguous. Count every position instead."""
    n = start = 0
    while (i := text.find(needle, start)) != -1:
        n += 1
        start = i + 1
    return n


# --- str_replace_edit -----------------------------------------------------------------


@tool(
    "str_replace_edit",
    "Edit a file by replacing strings. Each old_string must appear EXACTLY once — zero "
    "or several matches are refused with the count. For zero matches, reread the file "
    "and copy its current text exactly; for several, include surrounding lines until "
    "unique. Pass `edits` for several replacements in one atomic call "
    "(all or none); use path+old_string+new_string OR path+edits, not both. Read the file "
    "first; prefer this to rewriting a file.",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
            "edits": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {"old_string": {"type": "string"},
                                   "new_string": {"type": "string"}},
                    "required": ["old_string", "new_string"],
                },
            },
        },
        "required": ["path"],
        "oneOf": [
            {"required": ["old_string", "new_string"], "not": {"required": ["edits"]}},
            {"required": ["edits"], "not": {"anyOf": [
                {"required": ["old_string"]}, {"required": ["new_string"]},
            ]}},
        ],
    },
)
async def str_replace_edit(args: dict[str, Any]) -> dict[str, Any]:
    raw = args.get("path")
    if not raw:
        return err("str_replace_edit needs a 'path' argument.")
    from ..core.worker_checkpoints import protected_write
    if protected_write(ctx().workspace, raw):
        return err("Dream checkpoint authority and saved originals cannot be edited by file tools.")
    single = "old_string" in args or "new_string" in args
    batch = args.get("edits")
    if single and batch is not None:
        return err("Use either old_string/new_string or edits, not both.")
    if batch is not None:
        if not isinstance(batch, list) or not batch:
            return err("'edits' must be a non-empty list of {old_string, new_string}.")
        edits: list[tuple[str, str]] = []
        for i, e in enumerate(batch):
            if not isinstance(e, dict) or "old_string" not in e or "new_string" not in e:
                return err(f"edits[{i}] needs both old_string and new_string.")
            edits.append((str(e["old_string"]), str(e["new_string"])))
    elif single:
        if args.get("old_string") is None or args.get("new_string") is None:
            return err("str_replace_edit needs both old_string and new_string.")
        edits = [(str(args["old_string"]), str(args["new_string"]))]
    else:
        return err("str_replace_edit needs old_string/new_string, or edits.")

    p = _resolve(raw)
    if not p.is_file():
        return err(f"No file at {p}")
    read_at = revision(p)
    try:
        # newline="" keeps the file's own line endings: a CRLF file edited on one
        # line must not come back LF on every line.
        with p.open("r", encoding="utf-8", newline="") as fh:
            text = fh.read()
    except UnicodeDecodeError:
        return err(f"{p} is not UTF-8 text; str_replace_edit only edits text files.")
    except Exception as e:
        return err(f"{type(e).__name__}: {e}")

    # Verify every edit against the progressively edited text BEFORE writing, so a
    # batch is all-or-nothing and a later edit may build on an earlier one.
    new = text
    for i, (old, rep) in enumerate(edits):
        label = f"edits[{i}]: " if batch is not None else ""
        if not old:
            return err(f"{label}old_string is empty. Nothing was changed.")
        if old == rep:
            return err(f"{label}old_string and new_string are identical. Nothing was changed.")
        n = _count_overlapping(new, old)
        if n != 1:
            hint = ""
            if n == 0 and "\r\n" in new and "\n" in old and "\r\n" not in old:
                hint = (" This file uses CRLF line endings and your old_string uses bare "
                        "\\n — spell its line breaks as \\r\\n.")
            elif n == 0:
                hint = _near_miss_hint(new, old)
            recovery = ("Read the current file and copy the exact text to replace."
                        if n == 0 else "Widen it with surrounding text until it is unique.")
            return err(
                f"{label}old_string matches {n} time(s) in {p}; it must match exactly "
                f"once. {recovery}{hint} Nothing "
                f"was changed."
            )
        new = new.replace(old, rep, 1)
    if revision(p) != read_at:
        # DREAM-567: something else wrote the file while this edit was being worked out.
        return err(f"{p} changed while it was being edited. Nothing was changed; read it again and redo the edit.")
    try:
        # DREAM-567: never open the file for writing before the new text is known to be writable -- that
        # empties it, and a text that then failed to encode left the file empty.
        async with write_turn(p):                 # DREAM-590: a busy lock is waited for with the loop running
            replace_text(p, new, expect=read_at)  # DREAM-581: checked again at the last moment before the write
    except FileChanged:
        return err(f"{p} changed while it was being edited. Nothing was changed; read it again and redo the edit.")
    except UnicodeEncodeError as e:
        return err(f"new_string contains a character that cannot be written as UTF-8 (position {e.start}: "
                   f"{e.object[e.start:e.start + 1]!r}), usually a broken \\u escape. Nothing was changed.")
    except Exception as e:
        return err(f"{type(e).__name__}: {e}")
    mirror.file_written(p)   # the shown page reloads in the owner's pane (DREAM-104)
    return ok(f"Edited {p}: {len(edits)} replacement(s).")


# --- grep -----------------------------------------------------------------------------


@tool(
    "grep",
    "Search file contents for a regex (Python regex syntax, case-insensitive). Each match returns "
    "file path, line number, and 2 lines of context either side. Searches up to 3000 "
    "file candidates under the workspace, skipping .git, .venv, node_modules, other "
    "dot-folders, symlinks, special files, binaries and files over 2 MiB. Skips and "
    "search caps are reported. No approval needed. Returns up to 100 matches; narrow "
    "the pattern, use glob, or scope with path (directory or file).",
    {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "minLength": 1, "maxLength": 4096},
            "path": {"type": "string", "maxLength": 4096,
                     "description": "Directory or file; default: whole workspace. Symlinks are not followed."},
            "glob": {"type": "string", "minLength": 1, "maxLength": 1024,
                     "description": "Shell wildcard filter: without / matches each basename (e.g. *.md); "
                                    "with / matches the path relative to the search root. "
                                    "Uses fnmatch wildcards; * can span /; no brace expansion."},
            "head_limit": {"type": "integer", "minimum": 1, "maximum": 100,
                           "description": "Maximum matching lines; default 100."},
            "-i": {"type": "boolean", "const": True,
                   "description": "Optional true only; search is always case-insensitive."},
        },
        "required": ["pattern"],
        "additionalProperties": False,
    },
)
async def grep(args: dict[str, Any]) -> dict[str, Any]:
    unknown = set(args) - {"pattern", "path", "glob", "head_limit", "-i"}
    if unknown:
        return err(f"Unsupported grep arguments: {', '.join(sorted(unknown))}.")
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern or len(pattern) > _GREP_PATTERN_CHARS:
        return err("grep needs a non-empty 'pattern' string of at most 4096 characters.")
    raw = args.get("path", ".")
    if not isinstance(raw, str) or len(raw) > 4096 or "\0" in raw:
        return err("grep path must be a string of at most 4096 characters without NUL bytes.")
    glob = args.get("glob")
    if glob is not None and (not isinstance(glob, str) or not glob or len(glob) > 1024 or "\0" in glob):
        return err("grep glob must be a non-empty string of at most 1024 characters without NUL bytes.")
    limit = args.get("head_limit", _GREP_MAX_HITS)
    if type(limit) is not int or not 1 <= limit <= _GREP_MAX_HITS:
        return err("grep head_limit must be an integer from 1 to 100.")
    if "-i" in args and args["-i"] is not True:
        return err("grep is always case-insensitive; omit -i or set it to true.")
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        return err(f"Bad regex /{pattern}/: {e}")
    timed = _timed_pattern(pattern)
    if timed is not None:
        rx = timed                    # DREAM-583: a time limit per line; no pattern needs refusing
    runaway = None if timed is not None else _runaway_pattern(pattern)
    if runaway:
        return err(f"Pattern refused: {runaway} Such a pattern can take minutes on one line and freezes Dream "
                   "meanwhile. Nothing was searched. Use a plain word or a pattern without a repeated group that "
                   "itself repeats; search for the literal text first and narrow from there.")
    # Do not resolve away a symlink before the descriptor-based no-follow checks.
    root = Path(os.path.abspath(ctx().workspace / Path(raw or ".").expanduser()))
    if not os.path.lexists(root):
        return err(f"No such path: {root}")
    return ok(await in_thread(_grep, rx, root, ctx().workspace, glob, limit))


# DREAM-578: a line this long is one minified file; past it the search sees only the head.
_GREP_SEARCH_LINE_CHARS = 20_000
# A quantifier applied to a group that itself ends in a quantifier: the shape whose time doubles per character
# of a near-match. `(a+)+`, `(a*)*`, `(a+)*`, `(\\w*\\s?)*`, `(.*b)+`; a `?` on the group is not a repeat.
_NESTED_QUANTIFIER = re.compile(r"\)\s*(?:[*+]|\{\s*\d+\s*,\s*\d*\s*\})\??")


_GREP_LINE_SECONDS = 1.0      # DREAM-583: the most one line may take to match
_GREP_SLOW_LINES = 5          # after this many such lines the search stops and says it is incomplete


def _timed_pattern(pattern: str):
    """`pattern` compiled by the `regex` library, which takes a time limit per search and lets other threads
    run while it matches (DREAM-583); None when the library is absent or reads the pattern differently, and
    the standard engine (with the runaway refusal) is used instead."""
    try:
        import regex
        return regex.compile(pattern, regex.IGNORECASE)
    except Exception:
        return None


def _has_quantifier(text: str) -> bool:
    """Whether `text` (a pattern fragment) holds a repeat -- `*`, `+`, `?` or `{n,m}` -- outside a class and not
    escaped. The `?` that opens `(?:`, `(?=`, `(?P<...>` and the flag groups is a group marker, not a repeat."""
    text = re.sub(r"^\?(?:P<[^>]*>|P=[^)]*|<[=!]|[:=!]|[aiLmsux-]+:?)", "", text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "[":
            j = i + 1
            if j < n and text[j] == "^":
                j += 1
            if j < n and text[j] == "]":
                j += 1
            while j < n and text[j] != "]":
                j += 2 if text[j] == "\\" else 1
            i = j + 1
            continue
        if c in "*+?" or (c == "{" and re.match(r"\{\s*\d+\s*(?:,\s*\d*\s*)?\}", text[i:])):
            return True
        i += 1
    return False


def _runaway_pattern(pattern: str) -> str | None:
    """Why `pattern` is refused, or None: a repeated group (`(...)+`, `(...)*`, `(...){2,}`) that itself holds a
    repeat -- `(a+)+`, `(\\w*\\s?)*`, `(.*b)+`, `(a|b+)+` -- the shape whose time doubles with each character of a
    near-match. A pattern this does not catch is still bounded per line by _GREP_SEARCH_LINE_CHARS."""
    starts: list[int] = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if c == "[":                               # a class: its contents are not groups
            j = i + 1
            if j < n and pattern[j] == "^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 2 if pattern[j] == "\\" else 1
            i = j + 1
            continue
        if c == "(":
            starts.append(i)
        elif c == ")" and starts:
            inner = pattern[starts.pop() + 1:i]
            if _NESTED_QUANTIFIER.match(pattern, i) and _has_quantifier(inner):
                return f"the group ending at position {i + 1} repeats, and so does something inside it."
        i += 1
    return None


def _grep_open_nofollow(path: Path, *, directory: bool = False) -> int:
    """Pin each parent directory, refusing links even if a parent is replaced.

    The leaf is opened nonblocking before fstat: an lstat/is_file check alone
    races with a replacement FIFO and can leave the worker waiting for a writer.
    """
    if not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_DIRECTORY")):
        raise OSError(errno.ENOTSUP, "Safe no-follow search is unavailable on this platform")
    path = Path(os.path.abspath(path))
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
    parent = os.open(path.anchor, dir_flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, dir_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        flags = dir_flags if directory else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        return os.open(path.name or ".", flags, dir_fd=parent)
    finally:
        os.close(parent)


def _iter_files(root: Path, errors: list[OSError] | None = None):
    # A non-directory root is still a candidate, so explicit FIFOs/links are
    # refused and counted rather than silently reported as an empty directory.
    if not stat.S_ISDIR(root.lstat().st_mode):
        yield root
        return
    fd = _grep_open_nofollow(root, directory=True)
    try:
        # fwalk pins traversal to directories and never follows directory links.
        # Reopening leaf paths below also refuses substituted ancestor links.
        for dirpath, dirnames, filenames, dirfd in os.fwalk(
                ".", dir_fd=fd, follow_symlinks=False,
                onerror=errors.append if errors is not None else None):
            dirnames[:] = sorted(
                d for d in dirnames if d not in _GREP_SKIP_DIRS and not d.startswith(".")
            )
            for dirname in dirnames[:]:
                try:
                    if stat.S_ISLNK(os.stat(dirname, dir_fd=dirfd, follow_symlinks=False).st_mode):
                        dirnames.remove(dirname)
                        if errors is not None:
                            errors.append(OSError(errno.ELOOP, "Symlink directory skipped"))
                except OSError as exc:
                    dirnames.remove(dirname)
                    if errors is not None:
                        errors.append(exc)
            for fn in sorted(filenames):
                yield root / dirpath / fn
    finally:
        os.close(fd)


def _grep_read(path: Path) -> tuple[bytes | None, str | None]:
    fd = None
    try:
        fd = _grep_open_nofollow(path)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "special files or symlinks"
        if info.st_size > _GREP_MAX_BYTES:
            return None, "files over 2 MiB"
        # st_size is advisory: a regular file may grow after fstat (or report 0).
        # Read at most limit+1 so neither case becomes an unbounded allocation.
        chunks: list[bytes] = []
        remaining = _GREP_MAX_BYTES + 1
        while remaining:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining == 0:
            return None, "files over 2 MiB"
        data = b"".join(chunks)
        if b"\0" in data[:8000]:
            return None, "binary files"
        return data, None
    except OSError as exc:
        reason = "special files or symlinks" if exc.errno in (errno.ELOOP, errno.ENOTDIR) else "unreadable files"
        return None, reason
    finally:
        if fd is not None:
            os.close(fd)


def _grep(rx: re.Pattern[str], root: Path, workspace: Path,
          glob: str | None = None, head_limit: int = _GREP_MAX_HITS) -> str:
    hits: list[str] = []
    seen_files = long_lines = slow_lines = 0
    hit_capped = file_capped = gave_up = False
    # DREAM-583: the `regex` library's compiled pattern (its type lives in `_regex`) takes a time limit.
    limited = type(rx).__module__.lstrip("_").split(".")[0] == "regex"
    skipped: dict[str, int] = {}
    walk_errors: list[OSError] = []
    try:
        bot = getattr(ctx(), "bot", None)
    except RuntimeError:
        bot = None
    candidates = _iter_files(root, walk_errors)
    try:
        for f in candidates:
            if bot is not None:
                from ..bots.policy import classify_paths
                classified = classify_paths(bot, [f])
                if classified["denied"] or classified["other_bot"] or classified["outside"]:
                    skipped["files excluded by bot policy"] = skipped.get("files excluded by bot policy", 0) + 1
                    continue
            seen_files += 1
            if seen_files > _GREP_MAX_FILES:
                file_capped = True
                break
            if glob:
                relative = f.relative_to(root).as_posix() if f != root else f.name
                if not fnmatch.fnmatchcase(relative if "/" in glob else f.name, glob):
                    continue
            data, reason = _grep_read(f)
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            assert data is not None
            lines = data.decode("utf-8", "replace").splitlines()
            try:
                shown = f.relative_to(workspace)
            except ValueError:
                shown = f
            for i, line in enumerate(lines):
                if len(line) > _GREP_SEARCH_LINE_CHARS:
                    long_lines += 1              # DREAM-578: one minified line is searched on its head
                try:
                    found = (rx.search(line[:_GREP_SEARCH_LINE_CHARS], timeout=_GREP_LINE_SECONDS) if limited
                             else rx.search(line[:_GREP_SEARCH_LINE_CHARS]))
                except TimeoutError:
                    slow_lines += 1              # DREAM-583: this line would not finish; skipped and said
                    if slow_lines >= _GREP_SLOW_LINES:
                        gave_up = True
                        break
                    continue
                if not found:
                    continue
                lo, hi = max(0, i - _GREP_CONTEXT), min(len(lines), i + _GREP_CONTEXT + 1)
                block = "\n".join(
                    f"{'>' if j == i else ' '} {j + 1}: {lines[j][:_GREP_LINE_CHARS]}"
                    for j in range(lo, hi)
                )
                hits.append(f"{shown}:{i + 1}\n{block}")
                if len(hits) >= head_limit:
                    hit_capped = True
                    break
            if hit_capped or gave_up:
                break
    except OSError as exc:
        walk_errors.append(exc)
    finally:
        candidates.close()
    notes: list[str] = []
    if hit_capped:
        notes.append(f"[capped at {head_limit} matches — narrow the pattern or "
                     f"scope it with `path`]")
    if file_capped:
        notes.append(f"[stopped after {_GREP_MAX_FILES} file candidates — scope the search with `path`]")
    if slow_lines:
        notes.append(f"[{slow_lines} line(s) took over {_GREP_LINE_SECONDS:g} s to match and were skipped"
                     + ("; the search stopped there and is incomplete" if gave_up else "")
                     + " — the pattern backtracks heavily; use a simpler one]")
    if long_lines:
        notes.append(f"[{long_lines} line(s) longer than {_GREP_SEARCH_LINE_CHARS:,} characters were searched on "
                     f"their first {_GREP_SEARCH_LINE_CHARS:,} only]")
    if walk_errors:
        skipped["unreadable directories or unsafe paths"] = len(walk_errors)
    if skipped:
        notes.append("[skipped " + "; ".join(f"{count} {reason}" for reason, count in sorted(skipped.items())) + "]")
    if not hits:
        coverage = " in searched text (search incomplete)" if notes else " in searched text"
        return "\n".join([f"No matches for /{rx.pattern}/{coverage} under {root}", *notes])
    return "\n\n".join([*hits, *notes])


# --- copy_files -------------------------------------------------------------------------


@tool(
    "copy_files",
    "Copy or move files and folders. Folders copy recursively (an existing destination "
    "folder is merged into); move=true deletes the source after copying. Every source "
    "is checked before anything is copied, so a bad entry means nothing happens. "
    "Destinations inside the workspace are allowed in accept-edits and auto modes; a "
    "path outside the workspace asks.",
    {
        "type": "object",
        "properties": {
            "files": {
                "type": "array",
                "description": "List of copy operations.",
                "items": {
                    "type": "object",
                    "properties": {
                        "src": {"type": "string", "description": "Source file or folder."},
                        "dest": {"type": "string", "description": "Destination path."},
                        "move": {"type": "boolean",
                                 "description": "Delete the source after copying. "
                                                "Default: false."},
                    },
                    "required": ["src", "dest"],
                },
            },
        },
        "required": ["files"],
    },
)
async def copy_files(args: dict[str, Any]) -> dict[str, Any]:
    files = args.get("files")
    if not isinstance(files, list) or not files:
        return err("copy_files needs a non-empty 'files' list of {src, dest, move?}.")
    plan: list[tuple[Path, Path, bool]] = []
    from ..core.worker_checkpoints import protected_write, protected_copy
    for i, f in enumerate(files):
        if not isinstance(f, dict) or not f.get("src") or not f.get("dest"):
            return err(f"files[{i}] needs src and dest. Nothing was copied.")
        if (protected_write(ctx().workspace, str(f['src']), recursive=True)
                or protected_write(ctx().workspace, str(f['dest']))):
            return err("Dream checkpoint authority and saved originals cannot be copied or moved by file tools. Nothing was copied.")
        src, dest = _resolve(str(f["src"])), _resolve(str(f["dest"]))
        if protected_copy(ctx().workspace, src, dest, move=bool(f.get('move'))):
            return err("Dream checkpoint authority or bounded copy validation refused the operation. Nothing was copied.")
        if not src.exists():
            return err(f"files[{i}]: no such source: {src}. Nothing was copied.")
        if src.is_dir() and (dest == src or dest.is_relative_to(src)):
            return err(f"files[{i}]: cannot copy a folder into itself ({src}). "
                       f"Nothing was copied.")
        if _bot_copy_refused(src, write=bool(f.get("move"))) or _bot_copy_refused(dest, write=True):
            return err("That copy includes a protected bot file or an unsafe link. Nothing was copied.")
        plan.append((src, dest, bool(f.get("move"))))
    result = await in_thread(_copy, plan, ctx().workspace)
    if not result.get("is_error"):
        for _, dest, _ in plan:   # a copied image shows in the owner's pane (DREAM-104)
            if dest.is_file():
                mirror.file_written(dest)
    return result


def _copy(plan: list[tuple[Path, Path, bool]], workspace=None) -> dict[str, Any]:
    from ..core.worker_checkpoints import protected_write, protected_copy
    done: list[str] = []
    for src, dest, move in plan:
        try:
            if _bot_copy_refused(src, write=move) or _bot_copy_refused(dest, write=True):
                return err("The copy now includes a protected bot file or unsafe link. Copy refused.")
            # Retain whole-batch preflight, then recheck effective paths after
            # earlier operations. This is a file-tool guard, not an OS sandbox
            # against unrelated same-user processes racing the filesystem.
            if workspace is not None and (protected_write(workspace, src, recursive=True)
                    or protected_copy(workspace, src, dest, move=move)):
                before = ('\nCompleted before refusal:\n' + '\n'.join(done)) if done else ''
                return err('Checkpoint authority or bounded copy validation refused the operation.' + before)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if move:
                shutil.move(str(src), str(dest))
            elif src.is_dir():
                shutil.copytree(src, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dest)
        except Exception as e:
            before = ("\nCompleted before the failure:\n" + "\n".join(done)) if done else ""
            return err(f"Failed at {src} → {dest}: {type(e).__name__}: {e}{before}")
        done.append(f"{'moved' if move else 'copied'} {src} → {dest}")
    return ok("\n".join(done))


def _bot_copy_refused(src: Path, *, write: bool = False) -> bool:
    try:
        bot = getattr(ctx(), "bot", None)
    except RuntimeError:
        bot = None
    if bot is None:
        return False
    from ..bots.policy import classify_paths
    def refused(path):
        classes = classify_paths(bot, [path])
        return bool(classes["denied"] or classes["other_bot"] or classes["outside"] or write and classes["self"])
    if refused(src) or src.is_symlink() and src.is_dir():
        return True
    if src.is_dir():
        for directory, dirs, files in os.walk(src):
            # copytree follows directory symlinks; os.walk does not. Refuse them
            # rather than certify only the unexpanded side of a nested link.
            if any((Path(directory) / name).is_symlink() for name in dirs):
                return True
            if any(refused(Path(directory) / name) for name in dirs + files):
                return True
    return False


# --- delete_file ------------------------------------------------------------------------


@tool(
    "delete_file",
    "Delete one or more files or folders inside the workspace. Folders are deleted "
    "recursively; a symlink is unlinked, never followed. This asks the user first in "
    "every mode, and the result lists exactly what was removed. Every path is checked "
    "before anything is deleted, so a missing or outside path means nothing happens.",
    {
        "type": "object",
        "properties": {
            "paths": {"type": "array", "description": "Paths to delete.",
                      "items": {"type": "string"}},
        },
        "required": ["paths"],
    },
)
async def delete_file(args: dict[str, Any]) -> dict[str, Any]:
    paths = args.get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        return err("delete_file needs a non-empty 'paths' list of strings.")
    targets = [_resolve_nofollow(p) for p in paths]
    missing = [str(t) for t in targets if not t.exists() and not t.is_symlink()]
    if missing:
        return err("No such path: " + ", ".join(missing) + ". Nothing was deleted.")
    root = ctx().workspace.resolve()
    for t in targets:
        # A link is judged by where the LINK sits; anything else by what it is.
        where = t if t.is_symlink() else t.resolve()
        if where == root:
            return err(f"Refusing to delete the workspace itself ({root}). Nothing was deleted.")
        if not where.is_relative_to(root):
            # Defense in depth. The policy asks for outside paths, but a recursive
            # delete is the one tool where "the tool acts, the policy asks" is not
            # enough — this tool never deletes outside the workspace at all.
            return err(f"Refusing to delete outside the workspace: {where}. Nothing was "
                       f"deleted. If you really mean it, use run_bash, which will ask.")
    from ..core.worker_checkpoints import protected_write
    if any(protected_write(ctx().workspace, p, recursive=True) for p in paths):
        return err("Dream checkpoint authority or bounded path validation refused deletion. Nothing was deleted.")
    result = await in_thread(_delete, targets)
    for t in targets:   # the pane drops a file the owner was looking at (DREAM-104)
        if not t.exists() and not t.is_symlink():
            mirror.file_removed(t)
    return result


def _delete(targets: list[Path]) -> dict[str, Any]:
    removed: list[str] = []
    for t in targets:
        try:
            if t.is_symlink():
                # The link goes; whatever it points at is untouched.
                t.unlink()
                removed.append(f"{t} (symlink; target left in place)")
            elif t.is_dir():
                shutil.rmtree(t)
                removed.append(f"{t}/ (folder, recursive)")
            else:
                t.unlink()
                removed.append(str(t))
        except Exception as e:
            before = ("\nRemoved before the failure:\n" + "\n".join(removed)) if removed else ""
            return err(f"Failed to delete {t}: {type(e).__name__}: {e}{before}")
    return ok("Deleted:\n" + "\n".join(removed))


# --- image_metadata ---------------------------------------------------------------------


_SVG_ROOT = re.compile(r"<svg\b[^>]*>", re.IGNORECASE | re.DOTALL)
_SVG_ATTR = re.compile(r"""\b(width|height|viewBox)\s*=\s*["']([^"']*)["']""", re.IGNORECASE)


@tool(
    "image_metadata",
    "Read an image's size, format, transparency, and frame count without seeing it. "
    "Reports dimensions (width×height), format, whether the format supports "
    "transparency, whether any pixel is actually transparent (decodes and scans the "
    "alpha channel), and whether it is animated (with frame count for GIF/APNG/WebP). "
    "Supports PNG, GIF, JPEG, WebP, BMP, SVG. This is not visual evidence. Use `view_image` "
    "to inspect pixels if listed, or load it once when tool_schema lists it as deferred. "
    "Otherwise visual inspection is unavailable.",
    {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
)
async def image_metadata(args: dict[str, Any]) -> dict[str, Any]:
    raw = args.get("path")
    if not raw:
        return err("image_metadata needs a 'path' argument.")
    p = _resolve(raw)
    if not p.is_file():
        return err(f"No file at {p}")
    try:
        return ok(await in_thread(_image_metadata, p))
    except Exception as e:
        return err(f"Could not read {p} as an image: {type(e).__name__}: {e}")


def _svg_metadata(text: str) -> str:
    m = _SVG_ROOT.search(text)
    attrs = {k.lower(): v.strip() for k, v in _SVG_ATTR.findall(m.group(0))} if m else {}
    w, h, source = attrs.get("width"), attrs.get("height"), "width/height attributes"
    if (not w or not h) and attrs.get("viewbox"):
        parts = attrs["viewbox"].replace(",", " ").split()
        if len(parts) == 4:
            w, h, source = parts[2], parts[3], "viewBox"
    size = f"{w}×{h} (from {source})" if w and h else "unspecified (no width/height or viewBox)"
    return "\n".join([
        "format: SVG",
        f"size: {size}",
        "transparency supported: yes (vector; the canvas is transparent by default)",
        "has transparent pixels: n/a (vector)",
        "animated: unknown (SVG animation is not detected)",
    ])


def _image_metadata(p: Path) -> str:
    head = p.read_bytes()[:512]
    if p.suffix.lower() == ".svg" or b"<svg" in head.lower():
        text = p.read_text(encoding="utf-8", errors="replace")
        if not _SVG_ROOT.search(text):
            raise ValueError("no <svg> root element")
        return _svg_metadata(text)
    from PIL import Image

    with Image.open(p) as im:
        fmt, (w, h), mode = im.format or "unknown", im.size, im.mode
        n_frames = int(getattr(im, "n_frames", 1) or 1)
        animated = bool(getattr(im, "is_animated", False)) or n_frames > 1
        has_alpha_channel = mode in ("RGBA", "LA", "PA") or "transparency" in im.info
        supports = has_alpha_channel or fmt in ("PNG", "GIF", "WEBP")
        transparent = False
        if has_alpha_channel:
            lo, _hi = im.convert("RGBA").getchannel("A").getextrema()
            transparent = lo < 255
    yn = lambda b: "yes" if b else "no"  # noqa: E731
    return "\n".join([
        f"format: {fmt}",
        f"size: {w}×{h}",
        f"mode: {mode}",
        f"transparency supported: {yn(supports)}",
        f"has transparent pixels: {yn(transparent)}"
        + (" (first frame scanned)" if animated else ""),
        f"animated: {'yes (' + str(n_frames) + ' frames)' if animated else 'no'}",
    ])


# --- sleep ------------------------------------------------------------------------------


@tool(
    "sleep",
    "Wait for a specified duration in seconds (max 60). Useful for letting animations, "
    "transitions, or async rendering settle before a screenshot or a DOM read. DO NOT "
    "sleep proactively or defensively — most tools already wait as needed; sleep only "
    "when something will not work without it. 1–5 seconds is enough for most cases.",
    {
        "type": "object",
        "properties": {"seconds": {"type": "number", "description": "How long to wait (max 60)."}},
        "required": ["seconds"],
    },
)
async def sleep(args: dict[str, Any]) -> dict[str, Any]:
    raw = args.get("seconds")
    if isinstance(raw, bool):
        return err("sleep needs a numeric 'seconds' argument.")
    try:
        s = float(raw)
    except (TypeError, ValueError):
        return err("sleep needs a numeric 'seconds' argument.")
    if not s > 0:
        return err("seconds must be greater than 0.")
    if s > _SLEEP_MAX:
        return err(f"seconds must be at most {_SLEEP_MAX:g}.")
    await asyncio.sleep(s)
    return ok(f"Slept {s:g}s.")


FILE_TOOLS = [str_replace_edit, grep, copy_files, delete_file, image_metadata, sleep]
# The one that is the loop's hand: its schema is never deferred, because a deferred
# tool's description is invisible until looked up, and "old_string must match
# exactly once" is the instruction that stops a small model rewriting whole files.
# The other five may defer — the lookup catalogue shows each one's first sentence,
# which is why every first sentence above is the one-line summary. Pinning grep too
# put the pinned set plus the catalogue over the 10% budget at a 16K window.
HANDS = [str_replace_edit]
